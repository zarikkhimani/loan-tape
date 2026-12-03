"""Freeze whole-loan evidence and assign one review outcome to every detail row."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from threading import Event
from typing import Any, cast
from uuid import uuid4

from loan_tape._date_json import canonical, iso_date, text
from loan_tape._pool_csv import MONEY, column_bindings, field_value, read_pool_csv, record_evidence
from loan_tape._publication import publish_new_bytes
from loan_tape.intake import local_source_path, reject_nonlocal_path, validate_filename
from loan_tape.pool_reconciliation import reconcile_population
from loan_tape.pool_saved_sources import (
    PoolDataSet,
    PoolRecords,
    check_saved,
    interpret_saved_row,
    read_saved_pool,
    validate_columns,
)
from loan_tape.pool_stratification import HEADERS as STRATIFICATION_HEADERS
from loan_tape.pool_stratification import stratify_population
from loan_tape.pool_weighted_averages import HEADERS as WEIGHTED_HEADERS
from loan_tape.pool_weighted_averages import weighted_pool_averages
from loan_tape.rate_parser import RateUnit, is_zero_rate_literal
from loan_tape.transformations import MAX_CELLS, MAX_RESULT_BYTES
from loan_tape.workbook_index import _digest, check_cancelled

# The caller selects the documented whole-loan layout. Its column order may vary.
HEADERS = {
    "loan_id": "Loan ID",
    "facility_id": "Facility ID",
    "reporting_date": "Reporting Date",
    "currency": "Currency",
    "facility_commitment": "Facility Commitment",
    "outstanding_principal": "Outstanding Principal",
    "pool_membership": "Pool A Member",
}
DICTIONARY_FIELDS = {
    "loan_id": "example.loans:loan_id",
    "reporting_date": "loan.dates:reporting_date",
    "facility_commitment": "loan.servicing:commitment_amount",
    "outstanding_principal": "loan.servicing:outstanding_principal",
}
POSITION_FIELDS = (
    "loan_id",
    "reporting_date",
    "currency",
    "outstanding_principal",
    "pool_membership",
)
POOL_FIELDS = {**HEADERS, **STRATIFICATION_HEADERS, **WEIGHTED_HEADERS}


@dataclass(frozen=True)
class PoolSource:
    path: Path
    servicer: str
    portfolio: str
    block: str
    data_set: PoolDataSet | None = None
    field_columns: Mapping[str, int] | None = None

    def __post_init__(self) -> None:
        reject_nonlocal_path(self.path)
        if self.data_set is None and self.path.suffix.lower() != ".csv":
            raise ValueError("The whole-loan profile requires a CSV delivery.")
        if (self.data_set is None) != (self.field_columns is None):
            raise ValueError("A saved data set requires its confirmed pool column mapping.")
        for name in ("servicer", "portfolio", "block"):
            text(getattr(self, name), name)


@dataclass(frozen=True)
class PoolSnapshot:
    """Completed evidence in canonical JSON. Monetary values are exact decimal strings."""

    document_json: str

    @property
    def id(self) -> str:
        return hashlib.sha256(self.document_json.encode("ascii")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return cast(dict[str, Any], json.loads(self.document_json))


def _missing_policy(
    tokens: Mapping[str, Sequence[str]],
    currencies: set[str],
    stratify: bool,
    weighted_averages: bool,
) -> dict[str, list[str]]:
    policy = {}
    fields = set(POSITION_FIELDS)
    if stratify:
        fields.update(STRATIFICATION_HEADERS)
    if weighted_averages:
        fields.update(WEIGHTED_HEADERS)
    for field, literals in tokens.items():
        if field not in fields or isinstance(literals, str):
            raise ValueError(f"Invalid missing-token policy for {field!r}.")
        for literal in literals:
            text(literal, "Missing token")
            if field == "outstanding_principal" and re.fullmatch(r"[+-]?0+(?:\.0+)?", literal):
                raise ValueError("Reported zero must remain distinct from missing principal.")
            if field == "days_past_due" and re.fullmatch(r"0+", literal):
                raise ValueError("Reported zero days past due must remain distinct from missing.")
            if field == "cash_coupon_rate" and is_zero_rate_literal(literal):
                raise ValueError("A reported zero coupon must remain distinct from missing.")
            if field == "pool_membership" and literal in {"Y", "N"}:
                raise ValueError("Y and N are declared membership values.")
            if field == "currency" and literal in currencies:
                raise ValueError("A confirmed currency cannot also be a missing token.")
        policy[field] = sorted(set(literals))
    return policy


def _position(
    evidence: dict[str, Any],
    source_number: int,
    columns: dict[str, int],
    currencies: set[str],
    missing: Mapping[str, list[str]],
) -> dict[str, Any]:
    reasons: list[str] = []
    values = {}
    for field in POSITION_FIELDS:
        values[field], state = field_value(evidence, field, columns[field], missing.get(field, []))
        if state is not None:
            reasons.append(f"{field}.{state}")
    if (as_of := values["reporting_date"]) is not None:
        try:
            values["reporting_date"] = iso_date(as_of).isoformat()
        except ValueError:
            reasons.append("reporting_date.invalid_date")
            values["reporting_date"] = None
    if (currency := values["currency"]) is not None and currency not in currencies:
        reasons.append("currency.unconfirmed")
        values["currency"] = None
    if (amount := values["outstanding_principal"]) is not None:
        if MONEY.fullmatch(amount):
            principal = Decimal(amount)
            values["outstanding_principal"] = format(principal, "f")
            if principal < 0:
                reasons.append("outstanding_principal.negative")
        else:
            reasons.append("outstanding_principal.invalid_decimal")
            values["outstanding_principal"] = None
    if values["pool_membership"] not in (None, "Y", "N"):
        reasons.append("pool_membership.unrecognized")
        values["pool_membership"] = None
    return {
        "source": source_number,
        **evidence,
        **values,
        "reasons": reasons,
    }


def _classify(
    sources: list[dict[str, Any]], rows: list[dict[str, Any]], cancelled: Event | None
) -> dict[str, Any]:
    deliveries: defaultdict[str, list[int]] = defaultdict(list)
    for source in sources:
        deliveries[source["source_sha256"]].append(source["source"])
    repeated_files = [group for group in deliveries.values() if len(group) > 1]
    repeated = {number for group in repeated_files for number in group}

    positions: defaultdict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        check_cancelled(cancelled)
        source = sources[row["source"] - 1]
        if row["source"] in repeated:
            row["reasons"].append("repeated_source_file")
        key = (
            source["servicer"],
            source["portfolio"],
            row["loan_id"],
            row["reporting_date"],
            row["currency"],
        )
        if None not in key:
            positions[key].append(row)
    conflicts = []
    for group in positions.values():
        if len(group) < 2:
            continue
        across_files = len({row["source"] for row in group}) > 1
        reason = "overlapping_position" if across_files else "duplicate_position"
        locations = []
        for row in group:
            row["reasons"].append(reason)
            locations.append({"source": row["source"], "record": row["record"]})
        conflicts.append({"reason": reason, "locations": locations})

    counts = {"included": 0, "excluded": 0, "unresolved": 0}
    for row in rows:
        if row["reasons"]:
            disposition = "unresolved"
        elif row["pool_membership"] == "N":
            disposition = "excluded"
        else:
            disposition = "included"
        if row["pool_membership"] == "N":
            row["reasons"].append("outside_pool")
        row["disposition"] = disposition
        counts[disposition] += 1
    return {"counts": counts, "position_conflicts": conflicts, "repeated_files": repeated_files}


def build_pool_snapshot(
    sources: Sequence[PoolSource],
    *,
    currencies: Sequence[str] = ("USD",),
    missing_tokens: Mapping[str, Sequence[str]] | None = None,
    control_files: Sequence[Path] | None = None,
    stratify: bool = False,
    status_codes: Sequence[str] | None = None,
    weighted_averages: bool = False,
    coupon_unit: RateUnit | None = None,
    output: Path | None = None,
    expected_snapshot_id: str | None = None,
    cancelled: Event | None = None,
) -> PoolSnapshot:
    """Freeze the deliveries and optionally reconcile and analyze the included whole loans."""
    inputs = tuple(sources)
    if status_codes is not None and not stratify:
        raise ValueError("Servicing status codes require stratification.")
    if coupon_unit is not None and not weighted_averages:
        raise ValueError("A coupon unit requires weighted averages.")
    reconcile = control_files is not None or stratify or weighted_averages
    controls = tuple(control_files or ()) if reconcile else None
    if not inputs:
        raise ValueError("Supply at least one whole-loan CSV delivery.")
    if (
        isinstance(currencies, str)
        or not currencies
        or any(
            not isinstance(code, str) or not re.fullmatch(r"[A-Z]{3}", code) for code in currencies
        )
    ):
        raise ValueError("Declare the reporting currencies as three-letter uppercase codes.")
    accepted = set(currencies)
    missing = _missing_policy(missing_tokens or {}, accepted, stratify, weighted_averages)
    if output is not None:
        reject_nonlocal_path(output)
        validate_filename(output.name)
        reject_nonlocal_path(output.parent.resolve())
        if output.suffix.lower() != ".json" or output.exists() or output.is_symlink():
            raise ValueError("Choose a new .json file for the pool snapshot.")

    manifests: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    bound_files: list[tuple[Path, str]] = []
    cell_count = evidence_size = 0
    for number, source in enumerate(inputs, 1):
        check_cancelled(cancelled)
        if source.data_set is None:
            csv_records = read_pool_csv(source.path, cancelled)
            layout = json.loads(csv_records.metadata_json)
            delivery = PoolRecords(
                layout,
                (
                    record_evidence(cells)
                    for cells in csv_records.rows[layout["first_data_record"] - 1 :]
                ),
            )
            columns = column_bindings(layout["headers"], source.path, HEADERS)
            native = {"csv_options": layout["options"]}
        else:
            delivery = read_saved_pool(source.path, source.data_set, cancelled)
            layout = delivery.layout
            columns = validate_columns(
                layout["headers"], source.field_columns or {}, HEADERS, POOL_FIELDS
            )
            native = {
                "format": layout["format"],
                "data_set": {"id": source.data_set.id, "name": source.data_set.name},
                "source_options": layout["options"],
                "field_columns": columns,
            }
        cell_count += layout["record_count"] * layout["field_count"]
        if cell_count > MAX_CELLS:
            raise ValueError("Pool deliveries exceed the combined cell limit.")
        manifest = {
            "source": number,
            "name": source.path.name,
            "servicer": source.servicer,
            "portfolio": source.portfolio,
            "block": source.block,
            "source_sha256": layout["source_sha256"],
            "headers": layout["headers"],
            "columns": columns,
            **native,
            "first_data_record": layout["first_data_record"],
            "record_count": layout["record_count"],
        }
        manifests.append(manifest)
        bound_files.append((source.path, layout["source_sha256"]))
        evidence_size += len(canonical(manifest))
        if evidence_size > MAX_RESULT_BYTES:
            raise ValueError("Pool evidence exceeds the combined snapshot size limit.")
        for evidence in delivery.rows:
            check_cancelled(cancelled)
            if source.data_set is not None:
                interpret_saved_row(evidence, columns, layout)
            row = _position(evidence, number, columns, accepted, missing)
            evidence_size += len(canonical(row))
            if evidence_size > MAX_RESULT_BYTES:
                raise ValueError("Pool evidence exceeds the combined snapshot size limit.")
            rows.append(row)

    population = _classify(manifests, rows, cancelled)
    payload = {
        "format_version": 1,
        "profile": {
            "id": "whole-loan-saved-v1"
            if any(s.data_set is not None for s in inputs)
            else "whole-loan-csv-v1",
            "pool": "Pool A",
            "dictionary_fields": DICTIONARY_FIELDS,
            "date_format": "YYYY-MM-DD",
            "currency_codes": sorted(accepted),
            "principal_scale": 1,
            "principal_decimal_places": 2,
            "positive_principal": "owed_by_borrower",
            "membership_values": {"Y": "member", "N": "outside_pool"},
            "missing_tokens": {
                field: missing[field] for field in POSITION_FIELDS if field in missing
            },
        },
        "sources": manifests,
        "rows": rows,
        **population,
    }
    document = canonical(payload)
    if controls is not None:
        report = reconcile_population(
            manifests,
            rows,
            population["repeated_files"],
            controls,
            accepted,
            len(document),
            cancelled,
        )
        report["snapshot_id"] = hashlib.sha256(document.encode("ascii")).hexdigest()
        payload["reconciliation"] = report
        document = canonical(payload)
        bound_files.extend(
            (path, manifest["source_sha256"])
            for path, manifest in zip(controls, report["control_files"], strict=True)
        )
        if stratify:
            payload["stratifications"] = stratify_population(
                manifests,
                rows,
                report,
                missing,
                status_codes,
                MAX_RESULT_BYTES - len(document),
                cancelled,
            )
            document = canonical(payload)
        if weighted_averages:
            payload["weighted_averages"] = weighted_pool_averages(
                manifests,
                rows,
                report,
                missing,
                coupon_unit,
                MAX_RESULT_BYTES - len(document),
                cancelled,
            )
            document = canonical(payload)
    if len(document) > MAX_RESULT_BYTES:
        raise ValueError("Pool evidence exceeds the combined snapshot size limit.")

    def guard() -> None:
        for source in inputs:
            if source.data_set is not None:
                check_saved(source.data_set)
        for path, expected_hash in bound_files:
            check_cancelled(cancelled)
            if _digest(local_source_path(path), cancelled) != expected_hash:
                raise ValueError(f"{path.name} changed during the pool snapshot.")

    snapshot = PoolSnapshot(document)
    if expected_snapshot_id is not None and snapshot.id != expected_snapshot_id:
        raise ValueError(
            "The reviewed pool snapshot changed. Run the analysis again before saving."
        )
    guard()
    if output is not None:
        temporary = output.with_name(f".pool-{uuid4().hex}.tmp")
        publish_new_bytes(output, temporary, document.encode("ascii"), guard)
    return snapshot
