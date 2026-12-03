"""Read a complete saved data set with its native coordinates and stored representations."""

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from decimal import Context, Decimal, Inexact, InvalidOperation
from pathlib import Path
from threading import Event
from typing import Any

from openpyxl.styles.numbers import is_datetime  # type: ignore[import-untyped]

from loan_tape._pool_csv import record_evidence
from loan_tape.date_parser import DateEvidence, DateProfile, DateSource, parse_date
from loan_tape.date_reader import read_excel_date_columns
from loan_tape.intake import local_source_path
from loan_tape.ranges import CellRange
from loan_tape.selection import SavedTable, load_tables
from loan_tape.source_adapters import AdapterScope, load_scopes
from loan_tape.source_records import (
    check_xml_table,
    read_csv_records,
    read_xml_records,
    xml_record_layout,
)
from loan_tape.transformations import MAX_CELLS
from loan_tape.workbook_index import check_cancelled
from loan_tape.xml_selection import SavedXmlTable

type PoolDataSet = AdapterScope | SavedTable | SavedXmlTable
DATE_PROFILE = DateProfile(id="pool-workbook-dates", numeric_dates="excel_serial")


def check_saved(table: PoolDataSet) -> None:
    if isinstance(table, SavedXmlTable):
        check_xml_table(table)
    elif isinstance(table, SavedTable):
        if table not in load_tables(table.selection.workbook_sha256).tables:
            raise ValueError("Saved worksheet range changed or was removed. Reopen the data set.")
    elif table.metadata["format"] != "csv" or table not in load_scopes(table.source_sha256):
        raise ValueError("Saved CSV scope changed or was removed. Reopen the data set.")


@dataclass
class PoolRecords:
    layout: dict[str, Any]
    rows: Iterator[dict[str, Any]]


def _excel_records(
    path: Path, table: SavedTable, cancelled: Event | None, headers_only: bool
) -> PoolRecords:
    selection = table.selection
    area = selection.area
    first = selection.header_row or area.min_row
    count = area.max_row - first + 1
    if count * area.column_count > MAX_CELLS:
        raise ValueError("The saved worksheet range exceeds the complete-cell limit.")
    has_header = selection.header_row is not None
    scan = CellRange(
        first, area.min_column, first if headers_only else area.max_row, area.max_column
    )
    columns = read_excel_date_columns(
        path,
        replace(selection, area=scan, header_row=None),
        tuple(range(area.min_column, area.max_column + 1)),
        cancelled=cancelled,
        max_rows=MAX_CELLS,
    )
    headers = [
        col.cells[0].raw if has_header and col.cells[0].kind == "text" else "" for col in columns
    ]

    def evidence_rows() -> Iterator[dict[str, Any]]:
        for index in range(int(has_header), len(columns[0].cells)):
            check_cancelled(cancelled)
            cells = [col.cells[index] for col in columns]
            yield {
                "record": first + index,
                "location": {
                    "format": "excel",
                    "sheet": selection.sheet,
                    "first_column": area.min_column,
                },
                "raw": [cell.raw for cell in cells],
                "cells": [
                    {
                        "kind": c.kind,
                        "present": c.present,
                        "raw_token": c.raw_token,
                        "storage_type": c.storage_type,
                        "number_format": c.number_format,
                        **(
                            {"formula": c.formula, "formula_attributes": dict(c.formula_attributes)}
                            if c.kind == "formula"
                            else {}
                        ),
                    }
                    for c in cells
                ],
            }

    return PoolRecords(
        {
            "format": "excel",
            "source_sha256": selection.workbook_sha256,
            "headers": headers,
            "field_count": area.column_count,
            "record_count": count,
            "first_data_record": first + int(has_header),
            "options": {
                "sheet": selection.sheet,
                "range": area.address,
                "header_row": selection.header_row,
                "first_column": area.min_column,
                "date_system": columns[0].date_system,
            },
        },
        evidence_rows(),
    )


def read_saved_pool(path: Path, table: PoolDataSet, cancelled: Event | None) -> PoolRecords:
    path = local_source_path(path)
    check_saved(table)
    if isinstance(table, SavedTable):
        return _excel_records(path, table, cancelled, False)
    if isinstance(table, SavedXmlTable):
        records = read_xml_records(path, table, cancelled=cancelled, retain_full_values=True)
    else:
        data = table.metadata
        options = data["options"]
        records = read_csv_records(
            path,
            options["encoding"],
            options["delimiter"],
            options["header"],
            cancelled=cancelled,
            retain_full_values=True,
        )
    layout = json.loads(records.metadata_json)
    if isinstance(table, AdapterScope) and any(
        layout[key] != data[key]
        for key in (
            "source_sha256",
            "headers",
            "first_data_record",
            "record_count",
            "field_count",
            "options",
        )
    ):
        raise ValueError("Source layout or identity differs from the saved CSV scope.")

    def evidence_rows() -> Iterator[dict[str, Any]]:
        for cells in records.rows[layout["first_data_record"] - 1 :]:
            check_cancelled(cancelled)
            if layout["format"] == "csv":
                yield record_evidence(cells)
            else:
                evidence = [cell["evidence"] for cell in cells]
                origin = evidence[0]["source"]
                yield {
                    "record": origin["record"],
                    "location": {"format": "xml", "record_path": origin["record_path"]},
                    "raw": [cell["raw"] for cell in evidence],
                    "cells": [
                        {"presence": cell["presence"], "node_path": cell["source"]["node_path"]}
                        for cell in evidence
                    ],
                }

    return PoolRecords(layout, evidence_rows())


def saved_headers(path: Path, table: PoolDataSet, cancelled: Event | None) -> list[str]:
    check_saved(table)
    if isinstance(table, AdapterScope):
        return list(table.metadata["headers"])
    if isinstance(table, SavedXmlTable):
        return list(xml_record_layout(local_source_path(path), table, cancelled)[1])
    records = _excel_records(local_source_path(path), table, cancelled, True)
    return list(records.layout["headers"])


def validate_columns(
    headers: list[str],
    columns: Mapping[str, int],
    required: Mapping[str, str],
    allowed: Mapping[str, str],
) -> dict[str, int]:
    missing = [label for field, label in required.items() if field not in columns]
    if missing:
        raise ValueError("Select a source column for " + ", ".join(missing) + ".")
    if set(columns) - allowed.keys() or any(
        type(c) is not int or not 1 <= c <= len(headers) for c in columns.values()
    ):
        raise ValueError("Choose fields and columns inside the saved data set.")
    if len(set(columns.values())) != len(columns):
        raise ValueError("Each pool field requires its own source column.")
    return dict(columns)


def _native_value(
    field: str,
    cell: dict[str, Any],
    raw: str | None,
    record: int,
    column: int,
    layout: dict[str, Any],
) -> tuple[str | None, str | None]:
    if layout["format"] == "xml":
        return raw, {
            "Absent": "absent",
            "Empty element": "empty_element",
            "Explicit nil": "explicit_nil",
        }.get(cell["presence"])
    kind = cell["kind"]
    if kind == "text":
        return raw, None
    if kind == "blank":
        return None, "blank" if cell["present"] else "absent"
    if kind not in {"number", "iso_date"}:
        return None, {"formula": "formula_not_evaluated", "error": "stored_source_error"}.get(
            kind, "unsupported_cell_type"
        )
    assert raw is not None
    number_format = cell["number_format"] or ""
    date_format = is_datetime(number_format.lower()) if kind == "number" else None
    percent_format = re.fullmatch(r"0(?:\.0+)?%", number_format) is not None
    if field in {"reporting_date", "current_maturity_date"}:
        opts = layout["options"]
        if kind == "number" and date_format not in {
            "date",
            "datetime",
        }:
            return None, "unconfirmed_date_representation"
        evidence = DateEvidence(
            DateSource(
                layout["source_sha256"], record, opts["first_column"] + column - 1, opts["sheet"]
            ),
            kind,
            raw,
            date_system=opts["date_system"],
        )
        result = parse_date(evidence, DATE_PROFILE)
        return (result.parsed_date.isoformat(), None) if result.parsed_date else (None, result.code)
    if kind == "number" and field == "cash_coupon_rate":
        if date_format:
            return None, "incompatible_number_format"
        if percent_format:
            cell["rate_unit_hint"] = "decimal_rate"
        return raw, None
    if kind == "number" and field in {
        "outstanding_principal",
        "facility_commitment",
        "days_past_due",
    }:
        if date_format or percent_format:
            return None, "incompatible_number_format"
        if len(raw) > 512 or not re.fullmatch(
            r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?", raw
        ):
            return None, "invalid_number"
        number = Decimal(raw)
        unit = Decimal(1) if field == "days_past_due" else Decimal("0.01")
        try:
            fixed = number.quantize(
                unit, context=Context(prec=1024, traps=[Inexact, InvalidOperation])
            )
        except (Inexact, InvalidOperation):
            return None, "invalid_day_count" if field == "days_past_due" else "invalid_decimal"
        return format(fixed, "f"), None
    return None, "identifier_requires_text" if field in {
        "loan_id",
        "facility_id",
    } else "unsupported_cell_type"


def interpret_saved_row(
    row: dict[str, Any], columns: dict[str, int], layout: dict[str, Any]
) -> None:
    if "cells" not in row:
        return
    native = {}
    for field, column in columns.items():
        raw = row["raw"][column - 1]
        value, reason = _native_value(
            field, row["cells"][column - 1], raw, row["record"], column, layout
        )
        if reason or value != raw:
            native[field] = {"value": value if reason is None else None, "reason": reason}
    row["interpretations"] = native
