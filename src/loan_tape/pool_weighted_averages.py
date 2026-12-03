"""Outstanding-principal-weighted cash coupon and remaining contractual maturity."""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Context, Decimal, localcontext
from threading import Event
from typing import Any

from loan_tape._date_json import canonical, iso_date
from loan_tape._pool_csv import field_value, optional_bindings
from loan_tape._pool_population import ZERO, IncludedScope, included_scopes, rounded_ratio
from loan_tape.rate_parser import (
    MAX_RATE_TEXT,
    PARSER_VERSION,
    RateEvidence,
    RateProfile,
    RateSource,
    RateUnit,
    parse_rate,
)
from loan_tape.workbook_index import check_cancelled

HEADERS = {
    "cash_coupon_rate": "Current Cash Coupon",
    "current_maturity_date": "Current Maturity Date",
}


@dataclass
class _Measure:
    weighted_sum: Decimal = ZERO
    used_principal: Decimal = ZERO
    omitted_principal: Decimal = ZERO
    used_count: int = 0
    records: list[dict[str, Any]] = field(default_factory=list)

    def add(
        self,
        row: dict[str, Any],
        principal: Decimal,
        value: Decimal | None,
        reason: str | None,
        evidence: dict[str, Any],
    ) -> int:
        reasons = [reason] if reason else []
        if principal.is_zero():
            reasons.append("zero_principal")
        if value is not None and principal > 0:
            used = True
            self.used_count += 1
            self.used_principal += principal
            self.weighted_sum += principal * value
        else:
            used = False
            self.omitted_principal += principal
        record = {
            "source": row["source"],
            "record": row["record"],
            "principal": row["outstanding_principal"],
            "used": used,
            "reasons": reasons,
            **evidence,
        }
        self.records.append(record)
        return len(canonical(record))

    def report(self, unit: str, scope: IncludedScope) -> dict[str, Any]:
        if (
            len(self.records) != len(scope.rows)
            or self.used_principal + self.omitted_principal != scope.principal
        ):
            raise ValueError("Weighted-average records do not tie to included count and principal.")
        return {
            "value": rounded_ratio(self.weighted_sum, self.used_principal),
            "unit": unit,
            "unavailable_reason": None if self.used_principal else "no_usable_positive_principal",
            "used_count": self.used_count,
            "used_principal": format(self.used_principal, "f"),
            "omitted_count": len(self.records) - self.used_count,
            "omitted_principal": format(self.omitted_principal, "f"),
            "coverage_percent": rounded_ratio(self.used_principal * 100, scope.principal),
            "weighted_sum": format(self.weighted_sum, "f"),
            "records": self.records,
        }


def _coupon(
    row: dict[str, Any],
    source_hash: str,
    column: int | None,
    missing: set[str],
    profile: RateProfile,
) -> tuple[Decimal | None, str | None, dict[str, Any]]:
    raw, reason = field_value(row, "cash_coupon_rate", column, missing)
    if raw is None:
        return None, reason, {}
    assert column is not None
    native = row.get("location", {})
    location = RateSource(
        source_hash, row["record"], native.get("first_column", 1) + column - 1, native.get("sheet")
    )
    cell = row["cells"][column - 1] if native.get("format") == "excel" else {}
    rate_evidence = RateEvidence(
        location,
        "number" if cell.get("kind") == "number" else "text",
        raw,
        number_format=cell.get("number_format"),
        numeric_unit_hint=cell.get("rate_unit_hint"),
    )
    result = parse_rate(rate_evidence, profile)
    evidence = {"parse_status": result.status, "parse_code": result.code}
    if result.normalized_value is None:
        return None, result.code, evidence
    percent = result.normalized_value.scaleb(2)
    return (
        percent,
        None,
        {**evidence, "coupon_percent": format(percent, "f"), "source_unit": result.source_unit},
    )


def _maturity(
    row: dict[str, Any], as_of: date, column: int | None, missing: set[str]
) -> tuple[Decimal | None, str | None, dict[str, Any]]:
    raw, reason = field_value(row, "current_maturity_date", column, missing)
    if raw is None:
        return None, reason, {}
    try:
        maturity = iso_date(raw)
    except ValueError:
        return None, "invalid_date", {}
    days = (maturity - as_of).days
    evidence = {"current_maturity_date": raw, "days_remaining": days}
    if days < 0:
        return None, "past_maturity", evidence
    return Decimal(days), None, evidence


def weighted_pool_averages(
    sources: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    reconciliation: dict[str, Any],
    missing_tokens: Mapping[str, list[str]],
    coupon_unit: RateUnit | None,
    byte_limit: int,
    cancelled: Event | None,
) -> dict[str, Any]:
    profile = RateProfile(
        id="pool-current-cash-coupon",
        measure="coupon",
        unitless_text_unit=coupon_unit,
        numeric_storage_unit=coupon_unit
        if any(s.get("format") == "excel" for s in sources)
        else None,
        allow_composite=False,
    )
    bindings = optional_bindings(sources, HEADERS)
    missing = {key: set(missing_tokens.get(key, [])) for key in HEADERS}
    groups = []
    for scope in included_scopes(sources, rows, reconciliation, cancelled):
        as_of = iso_date(scope.reporting_date)
        wac, wam = _Measure(), _Measure()
        group = scope.summary()
        byte_limit -= len(canonical(group))
        # A sum can combine the largest integer coupon with the smallest fractional coupon.
        # Included principal bounds the total absolute weight. Keep every product digit.
        precision = len(format(scope.principal, "f")) + 2 * MAX_RATE_TEXT + 16
        with localcontext(Context(prec=precision)):
            for row in scope.rows:
                check_cancelled(cancelled)
                index = row["source"] - 1
                columns = bindings[index]
                principal = Decimal(row["outstanding_principal"])
                coupon = _coupon(
                    row,
                    sources[index]["source_sha256"],
                    columns["cash_coupon_rate"],
                    missing["cash_coupon_rate"],
                    profile,
                )
                maturity = _maturity(
                    row, as_of, columns["current_maturity_date"], missing["current_maturity_date"]
                )
                byte_limit -= wac.add(row, principal, *coupon) + wam.add(row, principal, *maturity)
                if byte_limit < 0:
                    raise ValueError(
                        "Pool weighted averages exceed the combined snapshot size limit."
                    )
            group["wac"] = wac.report("percent", scope)
            group["wam"] = wam.report("days", scope)
        groups.append(group)
    return {
        "format_version": 1,
        "reconciliation_status": reconciliation["status"],
        "weight_field": "loan.servicing:outstanding_principal",
        "coupon_basis": "current_annual_cash_coupon",
        "maturity_basis": "actual_calendar_days_to_current_contractual_maturity",
        "fields": {
            "cash_coupon_rate": "loan.rates:cash_coupon_rate",
            "current_maturity_date": "loan.dates:current_maturity_date",
        },
        "source_columns": [
            {"source": source["source"], **columns}
            for source, columns in zip(sources, bindings, strict=True)
        ],
        "missing_tokens": {key: sorted(tokens) for key, tokens in missing.items() if tokens},
        "rate_parser_version": PARSER_VERSION,
        "rate_profile": json.loads(profile.to_json()),
        "groups": groups,
    }
