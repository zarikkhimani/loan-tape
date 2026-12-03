"""Shared input conventions for whole-loan deliveries and independent control CSVs."""

import re
from collections.abc import Container, Mapping
from pathlib import Path
from threading import Event
from typing import Any

from loan_tape.intake import local_source_path
from loan_tape.source_records import SourceRecords, read_csv_records

MONEY = re.compile(r"[+-]?[0-9]+\.[0-9]{2}")


def read_pool_csv(path: Path, cancelled: Event | None) -> SourceRecords:
    return read_csv_records(
        local_source_path(path),
        "utf-8-sig",
        ",",
        True,
        cancelled=cancelled,
        retain_full_values=True,
        allow_header_only=True,
    )


def column_bindings(headers: list[str], path: Path, fields: Mapping[str, str]) -> dict[str, int]:
    bindings = {}
    for field, label in fields.items():
        if headers.count(label) != 1:
            raise ValueError(f"{path.name} must have exactly one {label!r} header.")
        bindings[field] = headers.index(label) + 1
    return bindings


def optional_bindings(
    sources: list[dict[str, Any]], fields: Mapping[str, str]
) -> list[dict[str, int | None]]:
    """Bind each available analytical header once and retain absent columns."""
    result = []
    for source in sources:
        if "field_columns" in source:
            result.append({field: source["field_columns"].get(field) for field in fields})
            continue
        headers = source["headers"]
        present = {field: label for field, label in fields.items() if label in headers}
        mapped = column_bindings(headers, Path(source["name"]), present)
        result.append({field: mapped.get(field) for field in fields})
    return result


def record_evidence(cells: tuple[dict[str, Any], ...]) -> dict[str, Any]:
    location = cells[0]["evidence"]["source"]
    return {
        "record": location["record"],
        "first_line": location["first_line"],
        "last_line": location["last_line"],
        "raw": [cell["evidence"]["raw"] for cell in cells[: location["record_field_count"]]],
    }


def source_value(
    raw: list[str | None], column: int | None, missing_tokens: Container[str]
) -> tuple[str | None, str | None]:
    """Read a literal from a one-based column, retaining the reason for missingness."""
    if column is None:
        return None, "missing_column"
    if column > len(raw):
        return None, "absent"
    value = raw[column - 1]
    if value is None:
        return None, "absent"
    if value == "":
        return None, "blank"
    if value.isspace():
        return None, "whitespace"
    if value in missing_tokens:
        return None, "missing_token"
    return value, None


def field_value(
    row: dict[str, Any], field: str, column: int | None, missing_tokens: Container[str]
) -> tuple[str | None, str | None]:
    """Use the original literal or an explicitly interpreted native workbook/XML cell."""
    native = row.get("interpretations", {}).get(field)
    if native is None:
        return source_value(row["raw"], column, missing_tokens)
    if native["reason"] in {
        "formula_not_evaluated",
        "stored_source_error",
        "unsupported_cell_type",
        "absent",
        "blank",
        "empty_element",
        "explicit_nil",
    }:
        return None, native["reason"]
    if column is not None and row["raw"][column - 1] in missing_tokens:
        return None, "missing_token"
    return native["value"], native["reason"]
