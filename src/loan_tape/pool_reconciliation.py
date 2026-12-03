"""Compare the full source population with independently supplied whole-loan controls."""

import json
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Context, Decimal, localcontext
from pathlib import Path
from threading import Event
from typing import Any

from loan_tape._date_json import canonical, iso_date
from loan_tape._pool_csv import MONEY, column_bindings, read_pool_csv, record_evidence
from loan_tape.transformations import MAX_CELLS, MAX_RESULT_BYTES
from loan_tape.workbook_index import check_cancelled

CONTROL_HEADERS = {
    "servicer": "Servicer",
    "source_file": "Source File",
    "portfolio": "Portfolio",
    "block": "Block",
    "reporting_date": "Reporting Date",
    "currency": "Currency",
    "loan_count": "Loan Count",
    "outstanding_principal": "Outstanding Principal",
}
type GroupKey = tuple[int, str, str]
type PartialKey = tuple[int, str | None, str | None]


@dataclass
class _Group:
    rows: list[dict[str, Any]] = field(default_factory=list)
    controls: list[dict[str, Any]] = field(default_factory=list)


def _control_row(
    evidence: dict[str, Any], columns: dict[str, int], number: int, currencies: set[str]
) -> dict[str, Any]:
    raw = evidence["raw"]
    values = {
        name: raw[column - 1] if column <= len(raw) else "" for name, column in columns.items()
    }
    reasons = []
    for name in ("servicer", "source_file", "portfolio", "block"):
        if not values[name].strip():
            reasons.append(f"{name}.missing")
    try:
        as_of = iso_date(values["reporting_date"]).isoformat()
    except ValueError:
        as_of = None
        reasons.append("reporting_date.invalid_date")
    currency = values["currency"] if values["currency"] in currencies else None
    if currency is None:
        reasons.append("currency.unconfirmed")
    count = None
    if re.fullmatch(r"[0-9]+", values["loan_count"]):
        try:
            count = int(values["loan_count"])
        except ValueError:
            pass  # The literal exceeds the runtime's integer conversion limit.
    if count is None:
        reasons.append("loan_count.invalid_integer")
    amount = values["outstanding_principal"]
    principal = format(Decimal(amount), "f") if MONEY.fullmatch(amount) else None
    if principal is None:
        reasons.append("outstanding_principal.invalid_decimal")
    return {
        **values,
        **evidence,
        "control_file": number,
        "reporting_date": as_of,
        "currency": currency,
        "loan_count": count,
        "outstanding_principal": principal,
        "reasons": reasons,
    }


def _read_controls(
    paths: Sequence[Path],
    currencies: set[str],
    sources: list[dict[str, Any]],
    snapshot_bytes: int,
    cancelled: Event | None,
) -> list[dict[str, Any]]:
    source_hashes = {source["source_sha256"] for source in sources}
    cells = sum(source["record_count"] * len(source["headers"]) for source in sources)
    size = snapshot_bytes
    files = []
    for number, path in enumerate(paths, 1):
        check_cancelled(cancelled)
        records = read_pool_csv(path, cancelled)
        layout = json.loads(records.metadata_json)
        if layout["source_sha256"] in source_hashes:
            raise ValueError(f"{path.name} repeats a loan delivery. Supply an independent control.")
        cells += layout["record_count"] * layout["field_count"]
        if cells > MAX_CELLS:
            raise ValueError("Deliveries and controls exceed the combined cell limit.")
        columns = column_bindings(layout["headers"], path, CONTROL_HEADERS)
        manifest: dict[str, Any] = {
            "control_file": number,
            "name": path.name,
            "source_sha256": layout["source_sha256"],
            "headers": layout["headers"],
            "columns": columns,
            "csv_options": layout["options"],
            "rows": [],
        }
        size += len(canonical(manifest))
        for cells_in_row in records.rows[layout["first_data_record"] - 1 :]:
            check_cancelled(cancelled)
            row = _control_row(record_evidence(cells_in_row), columns, number, currencies)
            manifest["rows"].append(row)
            size += len(canonical(row))
            if size > MAX_RESULT_BYTES:
                raise ValueError("Deliveries and controls exceed the combined evidence size limit.")
        if size > MAX_RESULT_BYTES:
            raise ValueError("Deliveries and controls exceed the combined evidence size limit.")
        files.append(manifest)
    return files


def _control_ref(row: dict[str, Any]) -> dict[str, int]:
    return {"control_file": row["control_file"], "record": row["record"]}


def _source_identity(row: dict[str, Any], filename_field: str) -> tuple[str, str, str, str]:
    return (row["servicer"], row[filename_field], row["portfolio"], row["block"])


def _compatible_with_unassigned(key: GroupKey, partials: set[PartialKey]) -> bool:
    source, as_of, currency = key
    return (
        (source, as_of, None) in partials
        or (source, None, currency) in partials
        or (source, None, None) in partials
    )


def _group_result(
    key: GroupKey, group: _Group, reasons: list[str], cancelled: Event | None
) -> dict[str, Any]:
    source, as_of, currency = key
    control: dict[str, Any] = {}
    if len(group.controls) == 1:
        control = group.controls[0]
        if control["reasons"]:
            reasons.append("invalid_control")
    else:
        reasons.append("duplicate_controls" if group.controls else "missing_control")
    reported_count = control.get("loan_count")
    reported_principal = control.get("outstanding_principal")
    # One guard digit per possible carry, independent of the caller's Decimal context.
    longest = max((len(row["outstanding_principal"] or "") for row in group.rows), default=0)
    precision = max(longest, len(reported_principal or ""), 3) + len(str(len(group.rows) + 2))
    with localcontext(Context(prec=precision)):
        records: dict[str, list[int]] = {"included": [], "excluded": [], "unresolved": []}
        amounts = dict.fromkeys(records, Decimal("0.00"))
        unknown_principal = []
        for row in group.rows:
            check_cancelled(cancelled)
            outcome = row["disposition"]
            records[outcome].append(row["record"])
            if row["outstanding_principal"] is None:
                unknown_principal.append(row["record"])
            else:
                amounts[outcome] += Decimal(row["outstanding_principal"])
        accounted_count = len(records["included"]) + len(records["excluded"])
        accounted_principal = amounts["included"] + amounts["excluded"]
        residual = (
            Decimal(reported_principal) - accounted_principal
            if reported_principal is not None
            else None
        )
    observed_count = len(group.rows)
    count_residual = reported_count - accounted_count if reported_count is not None else None
    observed_residual = reported_count - observed_count if reported_count is not None else None
    if records["unresolved"]:
        reasons.append("unresolved_rows")
    if count_residual or observed_residual:
        reasons.append("count_difference")
    if residual:
        reasons.append("principal_difference")
    return {
        "source": source,
        "reporting_date": as_of,
        "currency": currency,
        "status": "provisional" if reasons else "reconciled",
        "reasons": reasons,
        "controls": [_control_ref(row) for row in group.controls],
        "reported_count": reported_count,
        "reported_principal": reported_principal,
        "dispositions": {
            outcome: {
                "count": len(refs),
                "known_principal": format(amounts[outcome], "f"),
                "records": refs,
            }
            for outcome, refs in records.items()
        },
        "unknown_principal_records": unknown_principal,
        "observed_count": observed_count,
        "observed_count_residual": observed_residual,
        "accounted_count": accounted_count,
        "accounted_principal": format(accounted_principal, "f"),
        "count_residual": count_residual,
        "principal_residual": format(residual, "f") if residual is not None else None,
    }


def reconcile_population(
    sources: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    repeated_files: list[list[int]],
    control_paths: Sequence[Path],
    currencies: set[str],
    snapshot_bytes: int,
    cancelled: Event | None,
) -> dict[str, Any]:
    """Account for all detail and control records without combining delivery scopes."""
    controls = _read_controls(control_paths, currencies, sources, snapshot_bytes, cancelled)
    groups: defaultdict[GroupKey, _Group] = defaultdict(_Group)
    partial_rows: set[PartialKey] = set()
    unassigned_rows = []
    for row in rows:
        check_cancelled(cancelled)
        source, as_of, currency = row["source"], row["reporting_date"], row["currency"]
        if as_of is None or currency is None:
            partial_rows.add((source, as_of, currency))
            unassigned_rows.append(
                {
                    "source": source,
                    "record": row["record"],
                    "reporting_date": as_of,
                    "currency": currency,
                    "outstanding_principal": row["outstanding_principal"],
                }
            )
        else:
            groups[source, as_of, currency].rows.append(row)

    identities: defaultdict[tuple[str, str, str, str], list[int]] = defaultdict(list)
    for manifest in sources:
        identities[_source_identity(manifest, "name")].append(manifest["source"])
    partial_controls: set[PartialKey] = set()
    unassigned_controls = []
    for file in controls:
        for row in file["rows"]:
            check_cancelled(cancelled)
            matches = identities.get(_source_identity(row, "source_file"), [])
            if len(matches) != 1:
                reason = "ambiguous_source" if matches else "unmatched_source"
            else:
                source, as_of, currency = matches[0], row["reporting_date"], row["currency"]
                if as_of is not None and currency is not None:
                    groups[source, as_of, currency].controls.append(row)
                    continue
                partial_controls.add((source, as_of, currency))
                reason = "incomplete_control_scope"
            unassigned_controls.append({**_control_ref(row), "reason": reason})

    repeated = {source for files in repeated_files for source in files}
    ambiguous = {
        source for matches in identities.values() if len(matches) > 1 for source in matches
    }
    results = []
    for key, group in sorted(groups.items()):
        check_cancelled(cancelled)
        reasons = []
        if key[0] in repeated:
            reasons.append("repeated_source_file")
        if key[0] in ambiguous:
            reasons.append("ambiguous_source")
        if _compatible_with_unassigned(key, partial_rows):
            reasons.append("unassigned_source_rows")
        if _compatible_with_unassigned(key, partial_controls):
            reasons.append("unassigned_control_rows")
        results.append(_group_result(key, group, reasons, cancelled))
    grouped_sources = {key[0] for key in groups}
    without_groups = [s["source"] for s in sources if s["source"] not in grouped_sources]
    provisional = (
        unassigned_rows
        or unassigned_controls
        or without_groups
        or any(group["status"] == "provisional" for group in results)
    )
    return {
        "format_version": 1,
        "status": "provisional" if provisional else "reconciled",
        "control_files": controls,
        "groups": results,
        "unassigned_rows": unassigned_rows,
        "unassigned_controls": unassigned_controls,
        "sources_without_groups": without_groups,
    }
