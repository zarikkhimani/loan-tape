"""The synthetic control covers whole loans, including the loan outside Pool A."""

import csv
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from loan_tape.column_definitions import ColumnDefinition, snapshot_field
from loan_tape.packs import PackStore
from loan_tape.source_adapters import create_csv_scope, read_snapshot, save_mapping

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/pool_snapshot"
TAPE = FIXTURES / "whole_loans.csv"


def csv_rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def test_whole_loan_identity_and_control_population():
    rows = csv_rows(TAPE)
    (control,) = csv_rows(FIXTURES / "source_control.csv")
    assert (
        control["Servicer"],
        control["Source File"],
        control["Portfolio"],
        control["Block"],
    ) == (
        "SYN-SERVICER",
        TAPE.name,
        "SYN-BOOK",
        "Whole loans",
    )
    assert (
        {(row["Reporting Date"], row["Currency"]) for row in rows}
        == {(control["Reporting Date"], control["Currency"])}
        == {("2026-09-30", "USD")}
    )
    keys = {(row["Loan ID"], row["Reporting Date"], row["Currency"]) for row in rows}
    assert len(keys) == len(rows) == int(control["Loan Count"]) == 3
    assert [(row["Loan ID"], row["Facility ID"], row["Pool A Member"]) for row in rows] == [
        ("0001", "F-17", "Y"),
        ("0002", "F-17", "Y"),
        ("0003", "F-29", "N"),
    ]
    by_membership = defaultdict(Decimal)
    for row in rows:
        by_membership[row["Pool A Member"]] += Decimal(row["Outstanding Principal"])
    assert by_membership == {"Y": Decimal("100.00"), "N": Decimal("10.00")}


def test_mapped_principal_matches_control_despite_repeated_commitment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / TAPE.name
    source.write_bytes(TAPE.read_bytes())
    scope = create_csv_scope(source, "Whole loans", "utf-8-sig", ",", True)
    store = PackStore(ROOT / "packs", tmp_path / "pack-state")
    store.activate("loan.servicing")
    catalog = store.catalog()
    for column, header, field_id in (
        (5, "Facility Commitment", "loan.servicing:commitment_amount"),
        (6, "Outstanding Principal", "loan.servicing:outstanding_principal"),
    ):
        assert scope.metadata["headers"][column - 1] == header
        field = snapshot_field(catalog, catalog.get_field(field_id))
        definition = ColumnDefinition(column, header, field, currency="USD", source_unit="dollars")
        scope = save_mapping(source, scope, definition, column, store)

    snapshot = read_snapshot(source, scope, store).to_dict()
    fields = {
        item["definition"]["column"]: item["definition"]["field"]["id"]
        for item in snapshot["fields"]
    }
    amounts = defaultdict(dict)
    for cell in snapshot["cells"]:
        evidence = cell["evidence"]
        record = evidence["source"]["record"]
        amounts[fields[cell["column"]]][record] = Decimal(evidence["raw"])

    commitments = amounts["loan.servicing:commitment_amount"]
    assert commitments[2] == commitments[3] == Decimal("150.00")
    principal = amounts["loan.servicing:outstanding_principal"]
    assert principal == {2: Decimal("60.00"), 3: Decimal("40.00"), 4: Decimal("10.00")}
    (control,) = csv_rows(FIXTURES / "source_control.csv")
    assert sum(principal.values()) == Decimal(control["Outstanding Principal"]) == Decimal("110.00")
    assert source.read_bytes() == TAPE.read_bytes()
