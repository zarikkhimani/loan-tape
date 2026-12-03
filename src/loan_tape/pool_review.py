"""Rows of a desktop pool review and the source records behind each displayed figure."""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any


@dataclass
class ReviewLine:
    label: str
    count: int | None = None
    principal: str | None = None
    result: str = ""
    records: tuple[tuple[int, int], ...] = ()
    field: str = "outstanding_principal"


def _refs(records: list[dict[str, Any]]) -> tuple[tuple[int, int], ...]:
    return tuple((r["source"], r["record"]) for r in records)


def review_lines(document: dict[str, Any]) -> Iterator[tuple[str, list[ReviewLine]]]:
    sources = document["sources"]
    report = document["reconciliation"]
    for group in report["groups"]:
        number = group["source"]
        source = sources[number - 1]
        heading = f"{source['portfolio']} / {source['block']} / {group['reporting_date']} / {group['currency']}"
        lines = [
            ReviewLine(
                "Independent control",
                group["reported_count"],
                group["reported_principal"],
                ", ".join(
                    f"{report['control_files'][ref['control_file'] - 1]['name']} record {ref['record']}"
                    for ref in group["controls"]
                ),
            )
        ]
        for name, outcome in group["dispositions"].items():
            lines.append(
                ReviewLine(
                    name.capitalize(),
                    outcome["count"],
                    outcome["known_principal"],
                    records=tuple((number, r) for r in outcome["records"]),
                )
            )
        if group["unknown_principal_records"]:
            unknown = tuple((number, record) for record in group["unknown_principal_records"])
            lines.append(
                ReviewLine("Unknown principal", len(unknown), result="Unavailable", records=unknown)
            )
        lines.append(
            ReviewLine(
                "Residual",
                group["count_residual"],
                group["principal_residual"],
                ", ".join(group["reasons"]),
            )
        )
        yield f"{heading} ({group['status']})", lines
    for number in report["sources_without_groups"]:
        yield (
            sources[number - 1]["name"],
            [ReviewLine("No identifiable reporting date and currency", result="Provisional")],
        )
    if report["unassigned_rows"]:
        yield (
            "Unassigned loan records",
            [
                ReviewLine(
                    "Missing reporting date or currency",
                    len(report["unassigned_rows"]),
                    records=_refs(report["unassigned_rows"]),
                )
            ],
        )
    if report["unassigned_controls"]:
        yield (
            "Unassigned controls",
            [
                ReviewLine(
                    f"{report['control_files'][r['control_file'] - 1]['name']} record {r['record']}",
                    result=r["reason"],
                )
                for r in report["unassigned_controls"]
            ],
        )
    for scope in document["stratifications"]["groups"]:
        heading = f"{scope['portfolio']} / {scope['reporting_date']} / {scope['currency']}"
        for field, name in (
            ("servicing_status", "Servicing status"),
            ("days_past_due", "Days past due"),
        ):
            lines = []
            for b in scope[field]["buckets"]:
                share = b["percent_of_included_principal"]
                label = f"{b['servicer']} / {b['label']}" if "servicer" in b else b["label"]
                lines.append(
                    ReviewLine(
                        label,
                        b["loan_count"],
                        b["outstanding_principal"],
                        f"{share}%" if share is not None else "Unavailable",
                        _refs(b["records"]),
                        field,
                    )
                )
            yield f"{heading} / {name}", lines
    for scope in document["weighted_averages"]["groups"]:
        lines = []
        for name, title, field in (
            ("wac", "Cash WAC", "cash_coupon_rate"),
            ("wam", "WAM", "current_maturity_date"),
        ):
            metric = scope[name]
            result = (
                "Unavailable"
                if metric["value"] is None
                else (f"{metric['value']}%" if name == "wac" else f"{metric['value']} days")
            )
            coverage = metric["coverage_percent"]
            if coverage is not None:
                result += f" ({coverage}% coverage)"
            for used, prefix in ((True, "used"), (False, "omitted")):
                refs = [r for r in metric["records"] if r["used"] == used]
                lines.append(
                    ReviewLine(
                        f"{title} {prefix}",
                        metric[f"{prefix}_count"],
                        metric[f"{prefix}_principal"],
                        result if used else "",
                        _refs(refs),
                        field,
                    )
                )
        yield (
            f"{scope['portfolio']} / {scope['reporting_date']} / {scope['currency']} / Weighted averages",
            lines,
        )


def row_location(row: dict[str, Any], source: dict[str, Any]) -> str:
    native = row.get("location", {})
    if native.get("format") == "excel":
        return f"{source['name']} / {native['sheet']} / row {row['record']}"
    if native.get("format") == "xml":
        return f"{source['name']} / {native['record_path']}"
    return (
        f"{source['name']} / record {row['record']} / lines {row['first_line']}-{row['last_line']}"
    )
