"""Stratify the included records of a reconciled whole-loan population."""

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Context, Decimal, localcontext
from threading import Event
from typing import Any, NamedTuple

from loan_tape._date_json import canonical, text
from loan_tape._pool_csv import field_value, optional_bindings
from loan_tape._pool_population import ZERO, included_scopes, rounded_ratio
from loan_tape.workbook_index import check_cancelled

HEADERS = {"servicing_status": "Servicing Status", "days_past_due": "Days Past Due"}
DPD_BANDS = ((0, "0"), (29, "1-29"), (59, "30-59"), (89, "60-89"), (None, "90+"))


class _Category(NamedTuple):
    kind: str
    label: str
    servicer: str | None = None


MISSING = _Category("missing", "Missing")
UNCLASSIFIED = _Category("unclassified", "Unclassified")


@dataclass
class _Bucket:
    principal: Decimal = ZERO
    records: list[dict[str, Any]] = field(default_factory=list)


def _category(
    dimension: str, value: str, servicer: str, codes: set[str] | None
) -> tuple[_Category, str | None]:
    if dimension == "servicing_status":
        if codes is not None and value not in codes:
            return UNCLASSIFIED, "unrecognized_status"
        return _Category("reported", value, servicer), None
    if not re.fullmatch(r"[0-9]+", value):
        return UNCLASSIFIED, "invalid_day_count"
    days = Decimal(value)
    label = next(label for limit, label in DPD_BANDS if limit is None or days <= limit)
    return _Category("band", label), None


def _table(
    dimension: str,
    rows: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    bindings: list[dict[str, int | None]],
    missing: set[str],
    codes: set[str] | None,
    expected_count: int,
    expected_principal: Decimal,
    byte_limit: int,
    cancelled: Event | None,
) -> tuple[dict[str, Any], int]:
    buckets: defaultdict[_Category, _Bucket] = defaultdict(_Bucket)
    for row in rows:
        check_cancelled(cancelled)
        source = row["source"]
        value, reason = field_value(row, dimension, bindings[source - 1][dimension], missing)
        category = (
            MISSING
            if reason
            in {
                None,
                "missing_column",
                "absent",
                "blank",
                "whitespace",
                "missing_token",
                "empty_element",
                "explicit_nil",
            }
            else UNCLASSIFIED
        )
        if value is not None:
            category, reason = _category(dimension, value, sources[source - 1]["servicer"], codes)
        ref = {"source": source, "record": row["record"]}
        if reason is not None:
            ref["reason"] = reason
        bucket = buckets[category]
        bucket.records.append(ref)
        bucket.principal += Decimal(row["outstanding_principal"])

    if dimension == "servicing_status":
        order = sorted(
            (key for key in buckets if key.kind == "reported"),
            key=lambda key: (key.servicer or "", key.label),
        )
    else:
        order = [_Category("band", label) for _, label in DPD_BANDS]
    results = []
    total_count = size = 0
    total_principal = ZERO
    for key in [*order, MISSING, UNCLASSIFIED]:
        check_cancelled(cancelled)
        bucket = buckets[key]
        count = len(bucket.records)
        item = {
            "kind": key.kind,
            "label": key.label,
            "loan_count": count,
            "outstanding_principal": format(bucket.principal, "f"),
            "percent_of_included_principal": rounded_ratio(
                bucket.principal * 100, expected_principal
            ),
            "records": bucket.records,
        }
        if key.servicer is not None:
            item["servicer"] = key.servicer
        size += len(canonical(item))
        if size > byte_limit:
            raise ValueError("Pool stratifications exceed the combined snapshot size limit.")
        results.append(item)
        total_count += count
        total_principal += bucket.principal
    if total_count != expected_count or total_principal != expected_principal:
        raise ValueError(f"{dimension} buckets do not tie to the included count and principal.")
    return {
        "loan_count": total_count,
        "outstanding_principal": format(total_principal, "f"),
        "buckets": results,
    }, size


def stratify_population(
    sources: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    reconciliation: dict[str, Any],
    missing_tokens: Mapping[str, list[str]],
    status_codes: Sequence[str] | None,
    byte_limit: int,
    cancelled: Event | None,
) -> dict[str, Any]:
    """Use the included record references and balances from each source reconciliation."""
    if isinstance(status_codes, str):
        raise ValueError("Supply servicing status codes as a sequence of literals.")
    codes = (
        {text(code, "Servicing status code") for code in status_codes}
        if status_codes is not None
        else None
    )
    missing = {dim: set(missing_tokens.get(dim, [])) for dim in HEADERS}
    if codes and codes.intersection(missing["servicing_status"]):
        raise ValueError("A confirmed servicing status cannot also be a missing token.")

    bindings = optional_bindings(sources, HEADERS)
    results = []
    for scope in included_scopes(sources, rows, reconciliation, cancelled):
        with localcontext(Context(prec=len(format(scope.principal, "f")) + 6)):
            result = scope.summary()
            byte_limit -= len(canonical(result))
            for dimension in HEADERS:
                table, size = _table(
                    dimension,
                    scope.rows,
                    sources,
                    bindings,
                    missing[dimension],
                    codes,
                    len(scope.rows),
                    scope.principal,
                    byte_limit,
                    cancelled,
                )
                result[dimension] = table
                byte_limit -= size
        results.append(result)
    return {
        "format_version": 1,
        "reconciliation_status": reconciliation["status"],
        "fields": {dim: f"loan.servicing:{dim}" for dim in HEADERS},
        "source_columns": [
            {"source": source["source"], **columns}
            for source, columns in zip(sources, bindings, strict=True)
        ],
        "status_codes": sorted(codes) if codes is not None else None,
        "missing_tokens": {dim: sorted(values) for dim, values in missing.items() if values},
        "days_past_due_bands": [label for _, label in DPD_BANDS],
        "groups": results,
    }
