from pathlib import Path

from openpyxl import Workbook

from loan_tape.column_definitions import (
    ColumnDefinition,
    load_column_definitions,
    save_column_definition,
    snapshot_field,
)
from loan_tape.intake import IntakeStore
from loan_tape.pack_format import Reference, load_pack
from loan_tape.packs import PackStore
from loan_tape.ranges import parse_range
from loan_tape.selection import (
    SavedTable,
    SourceSelection,
    TableSelections,
    load_tables,
    save_tables,
)
from loan_tape.transformation_excel import read_transformation_snapshot

ROOT = Path(__file__).resolve().parents[1]


def test_servicing_dictionary_field_types_units_and_references():
    pack = load_pack(ROOT / "packs" / "loan-servicing")
    assert pack.id == "loan.servicing"
    fields = {field.id: field for field in pack.fields}
    assert {key: (field.data_type, field.unit) for key, field in fields.items()} == {
        "commitment_amount": ("decimal", "currency units"),
        "outstanding_principal": ("decimal", "currency units"),
        "days_past_due": ("integer", "days"),
        "servicing_status": ("text", None),
        "charge_off_amount": ("decimal", "currency units"),
        "charge_off_date": ("date", None),
    }
    assert fields["servicing_status"].code_list is None
    source = next(source for source in pack.sources if source.id == "project.servicing.fields")
    assert source.uri == "project:docs/SERVICING_FIELDS.md"
    guide = (ROOT / source.uri.removeprefix("project:")).read_text(encoding="utf-8")
    assert source.version in guide
    for field in pack.fields:
        assert field.required is None and field.blank_allowed is None
        locator = f"{pack.id}:{field.id}"
        assert Reference(source.id, locator) in field.references
        assert f"`{locator}`" in guide


def test_saved_servicing_mappings_preserve_source_evidence(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = PackStore(ROOT / "packs", tmp_path / "pack-state")
    assert store.catalog().fields == ()
    store.activate("loan.servicing")
    store.activate("loan.dates")
    catalog = store.catalog()
    reporting_date = catalog.get_field("loan.dates:reporting_date").field
    assert (reporting_date.entity, reporting_date.data_type) == ("report", "date")

    money = {"currency": "USD", "source_unit": "thousands of dollars"}
    date_format = {"date_formats": ("YYYY-MM-DD",)}
    columns = (
        ("Facility commitment", "loan.servicing:commitment_amount", money),
        ("Loan principal outstanding", "loan.servicing:outstanding_principal", money),
        ("As-of date", "loan.dates:reporting_date", date_format),
        ("DPD", "loan.servicing:days_past_due", {"source_unit": "days"}),
        ("Servicer status", "loan.servicing:servicing_status", {}),
        (
            "Gross principal charged off in a partial event",
            "loan.servicing:charge_off_amount",
            money,
        ),
        ("Effective charge-off date", "loan.servicing:charge_off_date", date_format),
    )
    source = tmp_path / "synthetic-servicing.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "Loans"
    sheet.append([header for header, _, _ in columns] + ["Cumulative charge-offs"])
    sheet.append([5000, 1200, "2026-09-30", 0, "CURRENT", None, None, 0])
    sheet.append([5000, 800, "2026-09-30", None, "07", 40.25, "2026-09-14", 150])
    sheet["D3"].number_format = "0"  # Store an explicit blank beside the numeric zero in D2.
    book.save(source)
    book.close()
    original = source.read_bytes()

    intake = IntakeStore(tmp_path / "inputs")
    record = intake.save_path(source)
    working_copy = Path(intake.describe(record)["saved_path"])
    selection = SourceSelection(record["sha256"], "Loans", parse_range("A1:H3"), 1)
    table = SavedTable("1" * 32, "Synthetic servicing", selection)
    save_tables(TableSelections(record["sha256"], (table,), table.id))
    for index, (header, field_id, settings) in enumerate(columns, 1):
        field = snapshot_field(catalog, catalog.get_field(field_id))
        save_column_definition(table, ColumnDefinition(index, header, field, **settings))

    reopened = load_tables(record["sha256"]).active
    assert reopened == table
    scope = load_column_definitions(record["sha256"]).for_table(reopened)
    assert scope is not None
    for index, (mapping, (header, field_id, settings)) in enumerate(
        zip(scope.definitions, columns, strict=True), 1
    ):
        assert (mapping.column, mapping.source_header, mapping.field.id) == (
            index,
            header,
            field_id,
        )
        assert mapping.currency == settings.get("currency")
        assert mapping.source_unit == settings.get("source_unit")
        assert mapping.date_formats == settings.get("date_formats", ())

    snapshot = read_transformation_snapshot(
        working_copy, reopened, scope, store.catalog()
    ).to_dict()
    field_ids = {mapping.column: mapping.field.id for mapping in scope.definitions}
    values = {
        (cell["row"], field_ids[cell["column"]]): (cell["state"], cell["evidence"]["raw"])
        for cell in snapshot["cells"]
    }
    assert values[3, "loan.servicing:commitment_amount"] == ("number", "5000")
    assert values[2, "loan.servicing:days_past_due"] == ("number", "0")
    assert values[3, "loan.servicing:days_past_due"] == ("blank", None)
    assert values[3, "loan.servicing:servicing_status"] == ("text", "07")
    assert values[3, "loan.servicing:outstanding_principal"] == ("number", "800")
    assert values[3, "loan.servicing:charge_off_amount"] == ("number", "40.25")
    assert values[3, "loan.servicing:charge_off_date"] == ("text", "2026-09-14")
    assert values[3, "loan.dates:reporting_date"] == ("text", "2026-09-30")
    assert snapshot["population"]["unmapped_column_count"] == 1
    assert working_copy.read_bytes() == source.read_bytes() == original
