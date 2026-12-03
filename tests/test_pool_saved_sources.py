"""Exercise native saved selections, accounting boundaries and drill-down references."""

import csv
import hashlib
import shutil
from dataclasses import replace
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from openpyxl import load_workbook

from loan_tape.pool_review import review_lines, row_location
from loan_tape.pool_saved_sources import saved_headers
from loan_tape.pool_snapshot import POOL_FIELDS, PoolSource, build_pool_snapshot
from loan_tape.ranges import parse_range
from loan_tape.selection import SavedTable, SourceSelection, TableSelections, save_tables
from loan_tape.source_adapters import create_csv_scope
from loan_tape.xml_preview import read_xml_preview
from loan_tape.xml_selection import SavedXmlTable, XmlDataSet, XmlSelections, save_xml_selections

FIXTURES = Path(__file__).resolve().parent / "fixtures/pool_snapshot"
CONTROL_HEADER = (FIXTURES / "source_control.csv").read_text().splitlines()[0]


def saved_source(path, *, area="C3:M6", header=3, delimiter=","):
    identity = hashlib.sha256(path.read_bytes()).hexdigest()
    if path.suffix == ".xlsx":
        table = SavedTable(
            "a" * 32, "Loans", SourceSelection(identity, "Whole loans", parse_range(area), header)
        )
        save_tables(TableSelections(identity, (table,), table.id))
    elif path.suffix == ".xml":
        group = ("Tape", "Loan")
        preview = read_xml_preview(path, group_path=group)
        data_set = XmlDataSet("b" * 32, "Loans", group)
        save_xml_selections(XmlSelections(identity, (data_set,), data_set.id))
        table = SavedXmlTable(
            data_set.id,
            data_set.name,
            identity,
            group,
            preview.selected_record_group,
            preview.record_count,
            preview.field_count,
        )
    else:
        table = create_csv_scope(path, "Loans", "utf-8-sig", delimiter, True)
    labels = saved_headers(path, table, None)
    columns = {}
    for field, label in POOL_FIELDS.items():
        candidate = label.replace(" ", "") if path.suffix == ".xml" else label
        if candidate in labels:
            columns[field] = labels.index(candidate) + 1
    return PoolSource(path, "SYN-SERVICER", "SYN-BOOK", "Whole loans", table, columns)


def analyze(source, controls=(), **options):
    return build_pool_snapshot(
        [source], stratify=True, weighted_averages=True, control_files=controls, **options
    )


@pytest.mark.parametrize(
    ("suffix", "excluded_record", "bucket_record"), [("csv", 4, 3), ("xlsx", 6, 5), ("xml", 3, 2)]
)
def test_cross_format_financial_results_and_native_drilldown(
    tmp_path, monkeypatch, suffix, excluded_record, bucket_record
):
    monkeypatch.chdir(tmp_path)
    path = FIXTURES / "weighted" / f"whole_loans.{suffix}"
    control = {
        "csv": FIXTURES / "source_control.csv",
        "xlsx": FIXTURES / "weighted/excel_control.csv",
        "xml": FIXTURES / "weighted/xml_control.csv",
    }[suffix]
    source = saved_source(path)
    doc = analyze(source, [control]).to_dict()
    assert doc["counts"] == {"included": 2, "excluded": 1, "unresolved": 0}
    assert doc["profile"]["id"] == "whole-loan-saved-v1"
    (manifest,) = doc["sources"]
    assert manifest["source_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert manifest["data_set"] == {"id": source.data_set.id, "name": source.data_set.name}
    (group,) = doc["reconciliation"]["groups"]
    assert (group["status"], group["reported_principal"], group["principal_residual"]) == (
        "reconciled",
        "110.00",
        "0.00",
    )
    (weighted,) = doc["weighted_averages"]["groups"]
    assert (weighted["wac"]["value"], weighted["wam"]["value"]) == ("6.20", "220.00")
    lines = {line.label: line for _, section in review_lines(doc) for line in section}
    assert (lines["Excluded"].principal, lines["Excluded"].records) == (
        "10.00",
        ((1, excluded_record),),
    )
    assert (lines["30-59"].principal, lines["30-59"].records) == ("40.00", ((1, bucket_record),))
    row = next(r for r in doc["rows"] if r["record"] == bucket_record)
    assert row["loan_id"] == "0002"
    location = row_location(row, manifest)
    if suffix == "xlsx":
        assert location.endswith("Whole loans / row 5") and row["location"]["first_column"] == 3
        assert row["raw"][5] == "40" and row["outstanding_principal"] == "40.00"
        assert row["raw"][9] == "0.08" and row["cells"][9]["number_format"] == "0.00%"
    elif suffix == "xml":
        assert location.endswith("/Tape[1]/Loan[2]")
        assert row["cells"][8]["node_path"].endswith("/Loan[2]/DaysPastDue[1]")
    else:
        assert location.endswith("record 3 / lines 3-3")


@pytest.mark.parametrize("suffix", ["csv", "xlsx", "xml"])
def test_mixed_currencies_partial_coverage_and_independent_control_difference(
    tmp_path, monkeypatch, suffix
):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / f"whole_loans.{suffix}"
    folder = FIXTURES / "weighted"
    if suffix == "xlsx":
        book = load_workbook(folder / path.name)
        sheet = book.active
        sheet["F4"] = "EUR"
        sheet["L4"] = None
        book.save(path)
        book.close()
    elif suffix == "csv":
        with (folder / path.name).open(newline="") as stream:
            rows = list(csv.reader(stream))
        rows[1][3], rows[1][9] = "EUR", ""
        with path.open("w", newline="") as stream:
            csv.writer(stream, delimiter=";").writerows(rows)
    else:
        tree = ET.parse(folder / path.name)
        first = tree.getroot()[0]
        first.find("Currency").text = "EUR"
        first.remove(first.find("CurrentCashCoupon"))
        tree.write(path, encoding="utf-8")
    control = tmp_path / "mixed-control.csv"
    control.write_text(
        CONTROL_HEADER
        + "\n"
        + "\n".join(
            f"SYN-SERVICER,{path.name},SYN-BOOK,Whole loans,2026-09-30,{c},{n},{p}"
            for c, n, p in [("USD", 2, "50.00"), ("EUR", 1, "61.00")]
        )
        + "\n"
    )
    source = saved_source(path, delimiter=";")
    doc = analyze(source, [control], currencies=["USD", "EUR"]).to_dict()
    by_currency = {g["currency"]: g for g in doc["reconciliation"]["groups"]}
    assert (by_currency["USD"]["status"], by_currency["EUR"]["principal_residual"]) == (
        "reconciled",
        "1.00",
    )
    assert by_currency["EUR"]["status"] == doc["reconciliation"]["status"] == "provisional"
    metrics = {g["currency"]: g for g in doc["weighted_averages"]["groups"]}
    assert (
        metrics["EUR"]["wac"]["value"],
        metrics["EUR"]["wac"]["omitted_principal"],
        metrics["EUR"]["wam"]["value"],
    ) == (None, "60.00", "100.00")
    assert (metrics["USD"]["wac"]["value"], metrics["USD"]["wam"]["value"]) == ("8.00", "400.00")


def test_excel_formulas_numeric_identifiers_precision_and_fictitious_leap_day(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "whole_loans.xlsx"
    book = load_workbook(FIXTURES / "weighted" / path.name)
    sheet = book.active
    sheet["H4"] = "=60"
    sheet["C5"] = 2
    sheet["C5"].number_format = "0000"
    sheet["H5"] = 40.001
    sheet["I6"] = "Y"
    sheet["M6"] = 60
    sheet["M6"].number_format = "yyyy-mm-dd"
    sheet["K6"] = "=95"
    book.save(path)
    book.close()
    doc = analyze(saved_source(path)).to_dict()
    r1, r2, r3 = doc["rows"]
    assert r1["outstanding_principal"] is None and r1["reasons"] == [
        "outstanding_principal.formula_not_evaluated"
    ]
    assert r1["cells"][5]["formula"] == "60"
    assert set(r2["reasons"]) == {
        "loan_id.identifier_requires_text",
        "outstanding_principal.invalid_decimal",
    }
    assert r3["disposition"] == "included"
    (metrics,) = doc["weighted_averages"]["groups"]
    assert metrics["wam"]["records"][0]["reasons"] == ["excel_fictitious_1900_02_29"]
    assert metrics["wac"]["value"] == "20.00"
    table = doc["stratifications"]["groups"][0]["days_past_due"]
    assert next(b for b in table["buckets"] if b["kind"] == "unclassified")["records"] == [
        {"source": 1, "record": 6, "reason": "formula_not_evaluated"}
    ]


def test_xml_namespace_absent_empty_and_nil_keep_distinct_evidence(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "whole_loans.xml"
    tree = ET.parse(FIXTURES / "weighted" / path.name)
    rows = tree.getroot()
    rows[0].find("CurrentCashCoupon").clear()
    rows[1].find("CurrentCashCoupon").clear()
    rows[1].find("CurrentCashCoupon").set("{http://www.w3.org/2001/XMLSchema-instance}nil", "true")
    rows[2].find("PoolAMember").text = "Y"
    rows[2].remove(rows[2].find("CurrentCashCoupon"))
    for row in rows:
        row.find("LoanID").tag = "{urn:synthetic}Identifier"
    tree.write(path)
    source = saved_source(path)
    labels = saved_headers(path, source.data_set, None)
    native_id = next(i for i, s in enumerate(labels, 1) if s.endswith(":Identifier"))
    source = replace(source, field_columns={**source.field_columns, "loan_id": native_id})
    doc = analyze(source).to_dict()
    records = doc["weighted_averages"]["groups"][0]["wac"]["records"]
    assert [r["reasons"] for r in records] == [["empty_element"], ["explicit_nil"], ["absent"]]
    assert "urn:synthetic" in doc["sources"][0]["source_options"]["namespaces"]
    assert doc["rows"][0]["loan_id"] == "0001"


def test_snapshot_save_rejects_changed_control_selection_or_ambiguous_mapping(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    source = saved_source(FIXTURES / "weighted/whole_loans.xlsx")
    control = tmp_path / "control.csv"
    shutil.copyfile(FIXTURES / "weighted/excel_control.csv", control)
    reviewed = analyze(source, [control])
    target = tmp_path / "not-published.json"
    control.write_bytes(control.read_bytes().replace(b"110.00", b"111.00"))
    with pytest.raises(ValueError, match="reviewed pool snapshot changed"):
        analyze(source, [control], output=target, expected_snapshot_id=reviewed.id)
    with pytest.raises(ValueError, match="own source column"):
        analyze(
            replace(source, field_columns={**source.field_columns, "cash_coupon_rate": 1}),
            output=target,
        )
    save_tables(TableSelections(source.data_set.selection.workbook_sha256))
    with pytest.raises(ValueError, match="range changed"):
        analyze(source, output=target)
    assert not target.exists()


def test_headerless_csv_uses_confirmed_positions_and_multiline_record_spans(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "headerless.csv"
    with (FIXTURES / "weighted/whole_loans.csv").open(newline="") as original:
        _, *rows = csv.reader(original)
    rows[0][1] = "facility\n17"
    with path.open("w", newline="") as out:
        csv.writer(out, delimiter="|").writerows(rows)
    scope = create_csv_scope(path, "No header", "utf-8-sig", "|", False)
    columns = {field: i for i, field in enumerate(POOL_FIELDS, 1)}
    source = PoolSource(path, "S", "P", "B", scope, columns)
    doc = analyze(source).to_dict()
    row = doc["rows"][0]
    assert (row["record"], row["first_line"], row["last_line"], row["loan_id"]) == (1, 1, 2, "0001")
    assert (
        row["raw"][1] == "facility\n17"
        and doc["weighted_averages"]["groups"][0]["wac"]["value"] == "6.20"
    )


def test_numeric_coupon_conflicts_and_incompatible_principal_formats_are_visible(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "formats.xlsx"
    book = load_workbook(FIXTURES / "weighted/whole_loans.xlsx")
    sheet = book.active
    sheet["H4"].number_format = "0.0%"
    sheet["L4"].number_format = "General"
    book.save(path)
    book.close()
    source = saved_source(path)
    doc = analyze(source, coupon_unit="percent").to_dict()
    assert doc["rows"][0]["reasons"] == ["outstanding_principal.incompatible_number_format"]
    wac = doc["weighted_averages"]["groups"][0]["wac"]
    assert wac["value"] is None and wac["records"][0]["reasons"] == ["numeric_unit_conflict"]
