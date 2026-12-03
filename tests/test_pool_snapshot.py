"""Exercise complete CSV deliveries, population decisions, and source-linked evidence."""

import csv
import hashlib
import json
from dataclasses import replace
from decimal import localcontext
from pathlib import Path
from threading import Event

import pytest

from loan_tape import pool_snapshot
from loan_tape.cli import main
from loan_tape.pool_snapshot import PoolSource, build_pool_snapshot
from loan_tape.source_records import read_csv_records
from loan_tape.workbook_index import ScanCancelled

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "pool_snapshot" / "whole_loans.csv"
HEADERS = (
    "Loan ID",
    "Facility ID",
    "Reporting Date",
    "Currency",
    "Facility Commitment",
    "Outstanding Principal",
    "Pool A Member",
)


def loan(identifier, amount="10.00", member="Y", date="2026-09-30", currency="USD"):
    return [identifier, "F-17", date, currency, "150.00", amount, member]


def delivery(path, rows, headers=HEADERS, *, block="Whole loans"):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(headers)
        writer.writerows(rows)
    return PoolSource(path, "SYN-SERVICER", "SYN-BOOK", block)


def test_phase_one_fixture_through_cli_and_reproducible_snapshot(capsys):
    source = PoolSource(FIXTURE, "SYN-SERVICER", "SYN-BOOK", "Whole loans")
    original = FIXTURE.read_bytes()
    assert (
        main(
            [
                "pool-snapshot",
                "--source",
                source.servicer,
                source.portfolio,
                source.block,
                str(FIXTURE),
            ]
        )
        == 0
    )
    document = json.loads(capsys.readouterr().out)
    snapshot = build_pool_snapshot([source])
    assert document == snapshot.to_dict()
    assert snapshot.id == build_pool_snapshot([source]).id
    assert document["counts"] == {"included": 2, "excluded": 1, "unresolved": 0}
    assert document["position_conflicts"] == document["repeated_files"] == []
    (manifest,) = document["sources"]
    assert manifest["source_sha256"] == hashlib.sha256(original).hexdigest()
    assert (manifest["servicer"], manifest["portfolio"], manifest["block"]) == (
        source.servicer,
        source.portfolio,
        source.block,
    )
    principal = manifest["columns"]["outstanding_principal"] - 1
    commitment = manifest["columns"]["facility_commitment"] - 1
    assert manifest["headers"][principal] == "Outstanding Principal"
    assert [
        (
            r["source"],
            r["record"],
            r["loan_id"],
            r["outstanding_principal"],
            r["disposition"],
            r["reasons"],
        )
        for r in document["rows"]
    ] == [
        (1, 2, "0001", "60.00", "included", []),
        (1, 3, "0002", "40.00", "included", []),
        (1, 4, "0003", "10.00", "excluded", ["outside_pool"]),
    ]
    assert [r["raw"][principal] for r in document["rows"]] == ["60.00", "40.00", "10.00"]
    assert [r["raw"][commitment] for r in document["rows"][:2]] == ["150.00", "150.00"]
    assert FIXTURE.read_bytes() == original


def test_principal_is_exact_and_missing_values_and_exclusions_keep_their_evidence(tmp_path):
    large = "9876543210123456789098765432109876543210.01"
    cases = [
        ("zero", "0.00", "Y", "included", "0.00", []),
        ("large", large, "Y", "included", large, []),
        ("plus", "+0012.30", "Y", "included", "12.30", []),
        ("blank", "", "Y", "unresolved", None, ["outstanding_principal.blank"]),
        ("space", " ", "Y", "unresolved", None, ["outstanding_principal.whitespace"]),
        ("token", "N/A", "Y", "unresolved", None, ["outstanding_principal.missing_token"]),
        (
            "sign",
            "-1.50",
            "N",
            "unresolved",
            "-1.50",
            ["outstanding_principal.negative", "outside_pool"],
        ),
        ("formula", "=2+4", "Y", "unresolved", None, ["outstanding_principal.invalid_decimal"]),
        ("scale", "2.345", "Y", "unresolved", None, ["outstanding_principal.invalid_decimal"]),
        ("exponent", "2e1", "Y", "unresolved", None, ["outstanding_principal.invalid_decimal"]),
        ("unknown", "0.00", "?", "unresolved", "0.00", ["pool_membership.unrecognized"]),
    ]
    source = delivery(
        tmp_path / "loans.csv", [loan(key, amount, member) for key, amount, member, *_ in cases]
    )
    with localcontext() as context:
        context.prec = 2
        result = build_pool_snapshot(
            [source], missing_tokens={"outstanding_principal": ["N/A"]}
        ).to_dict()
    assert [
        (
            r["loan_id"],
            r["raw"][5],
            r["raw"][6],
            r["disposition"],
            r["outstanding_principal"],
            r["reasons"],
        )
        for r in result["rows"]
    ] == cases
    assert sum(result["counts"].values()) == len(cases)


def test_reordered_columns_ragged_rows_multiline_and_large_values_remain_traceable(tmp_path):
    headers = (
        "Pool A Member",
        "Currency",
        "Loan ID",
        "Reporting Date",
        "Facility ID",
        "Facility Commitment",
        "Extra",
        "Extra",
        "Outstanding Principal",
    )
    long_text = "literal:" + "x" * 18_000
    good = [
        "Y",
        "USD",
        " 001 ",
        "2026-09-30",
        "F-17",
        "900.00",
        "line one\nline two",
        long_text,
        "5.00",
    ]
    short = ["Y", "USD", "001", "2026-09-30", "F-17", "900.00", "", ""]
    source = delivery(tmp_path / "shifted.csv", [good, short, []], headers)
    result = build_pool_snapshot([source]).to_dict()
    first, second, empty = result["rows"]
    assert (first["record"], first["first_line"], first["last_line"], first["raw"]) == (
        2,
        2,
        3,
        good,
    )
    assert (first["loan_id"], first["outstanding_principal"], first["disposition"]) == (
        " 001 ",
        "5.00",
        "included",
    )
    assert (second["record"], second["first_line"], second["raw"]) == (3, 4, short)
    assert second["reasons"] == ["outstanding_principal.absent"]
    assert (empty["record"], empty["raw"], empty["disposition"]) == (4, [], "unresolved")
    assert result["sources"][0]["columns"]["outstanding_principal"] == 9
    # The existing text-review reader still uses its bounded token reference.
    retained = read_csv_records(source.path, "utf-8-sig", ",", True)
    assert retained.rows[1][7]["evidence"]["raw"]["retained"] is False


def test_all_duplicate_and_overlapping_rows_go_to_review_including_known_exclusions(tmp_path):
    first = delivery(
        tmp_path / "first.csv", [loan("01"), loan("01", "12.00"), loan("02"), loan("03")]
    )
    second = delivery(
        tmp_path / "second.csv", [loan("02", "7.00", "N"), loan("04")], block="Transfer"
    )
    result = build_pool_snapshot([first, second]).to_dict()
    assert result["counts"] == {"included": 2, "excluded": 0, "unresolved": 4}
    assert result["position_conflicts"] == [
        {
            "reason": "duplicate_position",
            "locations": [{"source": 1, "record": 2}, {"source": 1, "record": 3}],
        },
        {
            "reason": "overlapping_position",
            "locations": [{"source": 1, "record": 4}, {"source": 2, "record": 2}],
        },
    ]
    assert result["rows"][4]["reasons"] == ["overlapping_position", "outside_pool"]
    assert result["rows"][4]["outstanding_principal"] == "7.00"
    reversed_result = build_pool_snapshot([second, first]).to_dict()
    assert reversed_result["counts"] == result["counts"]


def test_identical_deliveries_flag_even_rows_with_incomplete_keys(tmp_path):
    source = delivery(tmp_path / "loans.csv", [loan(""), loan("001")])
    copy = tmp_path / "renamed.csv"
    copy.write_bytes(source.path.read_bytes())
    result = build_pool_snapshot([source, replace(source, path=copy)]).to_dict()
    assert result["repeated_files"] == [[1, 2]]
    assert result["counts"] == {"included": 0, "excluded": 0, "unresolved": 4}
    assert all("repeated_source_file" in row["reasons"] for row in result["rows"])
    assert result["rows"][0]["reasons"] == ["loan_id.blank", "repeated_source_file"]


def test_header_only_delivery_keeps_source_identity_and_zero_rows(tmp_path, monkeypatch):
    source = delivery(tmp_path / "no-loans.csv", [])
    result = build_pool_snapshot([source]).to_dict()
    assert result["rows"] == []
    assert result["counts"] == {"included": 0, "excluded": 0, "unresolved": 0}
    assert (
        result["sources"][0]["source_sha256"]
        == hashlib.sha256(source.path.read_bytes()).hexdigest()
    )
    with pytest.raises(ValueError, match="data records"):
        read_csv_records(source.path, "utf-8-sig", ",", True)
    monkeypatch.setattr(pool_snapshot, "MAX_RESULT_BYTES", 100)
    with pytest.raises(ValueError, match="snapshot size limit"):
        build_pool_snapshot([source])


def test_key_uses_literal_id_servicer_portfolio_date_and_currency(tmp_path):
    first = delivery(
        tmp_path / "a.csv",
        [
            loan("001"),
            loan("1"),
            loan("001", date="2026-10-31"),
            loan("001", currency="EUR"),
            loan("B", date="2026-02-30"),
            loan("C", date="01/02/2026"),
            loan("D", currency="???"),
            loan("N/A"),
            loan("E", currency="usd"),
        ],
    )
    second = replace(delivery(tmp_path / "b.csv", [loan("001", "20.00")]), portfolio="OTHER")
    third = replace(delivery(tmp_path / "c.csv", [loan("001", "30.00")]), servicer="OTHER")
    result = build_pool_snapshot(
        [first, second, third], currencies=("USD", "EUR"), missing_tokens={"loan_id": ["N/A"]}
    ).to_dict()
    assert not result["position_conflicts"]
    assert result["counts"] == {"included": 6, "excluded": 0, "unresolved": 5}
    assert [r["reasons"] for r in result["rows"][4:9]] == [
        ["reporting_date.invalid_date"],
        ["reporting_date.invalid_date"],
        ["currency.unconfirmed"],
        ["loan_id.missing_token"],
        ["currency.unconfirmed"],
    ]
    assert build_pool_snapshot([first]).to_dict()["rows"][3]["reasons"] == ["currency.unconfirmed"]


@pytest.mark.parametrize("headers", [HEADERS[:-1], (*HEADERS, "Outstanding Principal")])
def test_ambiguous_or_incomplete_layout_produces_no_snapshot(tmp_path, headers):
    source = delivery(tmp_path / "bad.csv", [["x"] * len(headers)], headers)
    target = tmp_path / "snapshot.json"
    with pytest.raises(ValueError, match="exactly one"):
        build_pool_snapshot([source], output=target)
    assert not target.exists()


def test_multi_delivery_fails_if_an_earlier_source_changes(tmp_path, monkeypatch):
    first = delivery(tmp_path / "a.csv", [loan("1")])
    second = delivery(tmp_path / "b.csv", [loan("2")])
    original_read = pool_snapshot.read_pool_csv

    def read(path, *args, **kwargs):
        records = original_read(path, *args, **kwargs)
        if path == second.path:
            first.path.write_bytes(first.path.read_bytes() + b"changed")
        return records

    monkeypatch.setattr(pool_snapshot, "read_pool_csv", read)
    target = tmp_path / "snapshot.json"
    with pytest.raises(ValueError, match="a.csv changed"):
        build_pool_snapshot([first, second], output=target)
    assert not target.exists() and not list(tmp_path.glob("*.tmp"))


def test_invalid_input_cancellation_and_combined_limits_cannot_publish(tmp_path, monkeypatch):
    first = delivery(tmp_path / "a.csv", [loan("1")])
    second = delivery(tmp_path / "b.csv", [loan("2")])
    target = tmp_path / "snapshot.json"
    monkeypatch.setattr(pool_snapshot, "MAX_CELLS", 27)
    with pytest.raises(ValueError, match="combined cell limit"):
        build_pool_snapshot([first, second], output=target)
    cancelled = Event()
    cancelled.set()
    with pytest.raises(ScanCancelled, match="cancelled"):
        build_pool_snapshot([first], output=target, cancelled=cancelled)
    second.path.write_bytes(b"\xff\xff")
    with pytest.raises(ValueError, match="encoding or structure"):
        build_pool_snapshot([first, second], output=target)
    for tokens in (
        {"outstanding_principal": ["0.00"]},
        {"pool_membership": ["N"]},
        {"typo": ["NA"]},
    ):
        with pytest.raises(ValueError):
            build_pool_snapshot([first], missing_tokens=tokens, output=target)
    assert not target.exists()


def test_cli_saves_complete_json_and_refuses_replacement(tmp_path, capsys):
    source = delivery(tmp_path / "a.csv", [loan("007", "NA")])
    original = source.path.read_bytes()
    target = tmp_path / "snapshot.json"
    args = [
        "pool-snapshot",
        "--source",
        source.servicer,
        source.portfolio,
        source.block,
        str(source.path),
        "--missing-token",
        "outstanding_principal",
        "NA",
        "--output",
        str(target),
    ]
    assert main(args) == 0
    assert "Saved pool snapshot" in capsys.readouterr().out
    saved = target.read_bytes()
    assert json.loads(saved)["rows"][0]["reasons"] == ["outstanding_principal.missing_token"]
    assert main(args) == 1
    assert "new .json" in capsys.readouterr().err
    assert target.read_bytes() == saved and source.path.read_bytes() == original
    assert not list(tmp_path.glob("*.tmp"))
