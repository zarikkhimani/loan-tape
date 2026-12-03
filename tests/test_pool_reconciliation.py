"""Exercise the whole-loan count and principal bridge against independent control records."""

import csv
import hashlib
import json
from dataclasses import replace
from decimal import Inexact, localcontext
from pathlib import Path

import pytest

from loan_tape import pool_reconciliation, pool_snapshot
from loan_tape.cli import main
from loan_tape.pool_snapshot import PoolSource, build_pool_snapshot

FIXTURES = Path(__file__).parent / "fixtures" / "pool_snapshot"
SAMPLE = PoolSource(FIXTURES / "whole_loans.csv", "SYN-SERVICER", "SYN-BOOK", "Whole loans")
CONTROL = FIXTURES / "source_control.csv"
DATE = "2026-09-30"
LATER = "2026-10-31"
LOAN_HEADERS = [
    "Loan ID",
    "Facility ID",
    "Reporting Date",
    "Currency",
    "Facility Commitment",
    "Outstanding Principal",
    "Pool A Member",
]
CONTROL_HEADERS = [
    "Servicer",
    "Source File",
    "Portfolio",
    "Block",
    "Reporting Date",
    "Currency",
    "Loan Count",
    "Outstanding Principal",
]


def write_csv(path, header, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)
    return path


def loan(identifier, amount, member="Y", *, date=DATE, currency="USD"):
    return [identifier, "F", date, currency, "999.00", amount, member]


def delivery(path, rows, **scope):
    return replace(SAMPLE, path=write_csv(path, LOAN_HEADERS, rows), **scope)


def control(source, count, amount, *, date=DATE, currency="USD"):
    return [
        source.servicer,
        source.path.name,
        source.portfolio,
        source.block,
        date,
        currency,
        count,
        amount,
    ]


def report(sources, controls, **options):
    return build_pool_snapshot(sources, control_files=controls, **options).to_dict()[
        "reconciliation"
    ]


def test_independent_fixture_reconciles_and_links_every_record_and_control():
    plain = build_pool_snapshot([SAMPLE])
    result = build_pool_snapshot([SAMPLE], control_files=[CONTROL])
    document = result.to_dict()
    reconciliation = document.pop("reconciliation")
    assert document == plain.to_dict()
    assert reconciliation["snapshot_id"] == plain.id
    assert result.id == build_pool_snapshot([SAMPLE], control_files=[CONTROL]).id
    assert reconciliation["status"] == "reconciled"
    (group,) = reconciliation["groups"]
    assert group == {
        "source": 1,
        "reporting_date": DATE,
        "currency": "USD",
        "status": "reconciled",
        "reasons": [],
        "controls": [{"control_file": 1, "record": 2}],
        "reported_count": 3,
        "reported_principal": "110.00",
        "observed_count": 3,
        "observed_count_residual": 0,
        "accounted_count": 3,
        "accounted_principal": "110.00",
        "count_residual": 0,
        "principal_residual": "0.00",
        "unknown_principal_records": [],
        "dispositions": {
            "included": {"count": 2, "known_principal": "100.00", "records": [2, 3]},
            "excluded": {"count": 1, "known_principal": "10.00", "records": [4]},
            "unresolved": {"count": 0, "known_principal": "0.00", "records": []},
        },
    }
    (manifest,) = reconciliation["control_files"]
    assert manifest["source_sha256"] == hashlib.sha256(CONTROL.read_bytes()).hexdigest()
    (row,) = manifest["rows"]
    assert (row["record"], row["first_line"], row["last_line"]) == (2, 2, 2)
    assert row["raw"][manifest["columns"]["outstanding_principal"] - 1] == "110.00"
    assert document["rows"][2]["reasons"] == ["outside_pool"]


def test_offsetting_residuals_stay_separate_by_source_portfolio_block_date_and_currency(tmp_path):
    base = delivery(
        tmp_path / "a.csv",
        [
            loan("001", "50.00"),
            loan("001", "12.00", date=LATER),
            loan("001", "4.00", currency="EUR"),
        ],
    )
    sub = tmp_path / "other"
    sub.mkdir()
    other = delivery(sub / "a.csv", [loan("002", "30.00")], portfolio="Other", block="Transfers")
    outsider = delivery(tmp_path / "b.csv", [loan("003", "5.00")])
    ctrl = write_csv(
        tmp_path / "control.csv",
        CONTROL_HEADERS,
        [
            control(base, 1, "40.00"),
            control(base, 1, "22.00", date=LATER),
            control(base, 1, "4.00", currency="EUR"),
            control(other, 1, "30.00"),
            control(outsider, 2, "5.00"),
        ],
    )
    result = report([base, other, outsider], [ctrl], currencies=["USD", "EUR"])
    assert result["status"] == "provisional"
    groups = {(g["source"], g["reporting_date"], g["currency"]): g for g in result["groups"]}
    assert {
        k: (g["status"], g["count_residual"], g["principal_residual"]) for k, g in groups.items()
    } == {
        (1, DATE, "USD"): ("provisional", 0, "-10.00"),
        (1, LATER, "USD"): ("provisional", 0, "10.00"),
        (1, DATE, "EUR"): ("reconciled", 0, "0.00"),
        (2, DATE, "USD"): ("reconciled", 0, "0.00"),
        (3, DATE, "USD"): ("provisional", 1, "0.00"),
    }


@pytest.mark.parametrize("scope_field", ["servicer", "portfolio", "block"])
def test_same_filename_can_reconcile_separate_declared_scopes(tmp_path, scope_field):
    other = tmp_path / "other"
    other.mkdir()
    first = delivery(tmp_path / "loans.csv", [loan("001", "15.00")])
    second = delivery(other / "loans.csv", [loan("002", "85.00")], **{scope_field: "Other"})
    ctrl = write_csv(
        tmp_path / "ctrl.csv",
        CONTROL_HEADERS,
        [control(second, 1, "85.00"), control(first, 1, "15.00")],
    )
    result = report([first, second], [ctrl])
    assert result["status"] == "reconciled"
    assert [
        (g["source"], g["reported_principal"], g["controls"][0]["record"]) for g in result["groups"]
    ] == [(1, "15.00", 3), (2, "85.00", 2)]


def test_unknown_principal_and_known_unresolved_amounts_stay_out_of_the_bridge(tmp_path):
    source = delivery(
        tmp_path / "detail.csv",
        [
            loan("0", "0.00"),
            loan("1", ""),
            loan("2", "NA", "N"),
            loan("3", "12.25", "?"),
            loan("4", "-1.25"),
            loan("5", "10.00", "N"),
        ],
    )
    ctrl = write_csv(tmp_path / "ctrl.csv", CONTROL_HEADERS, [control(source, 6, "21.00")])
    result = report([source], [ctrl], missing_tokens={"outstanding_principal": ["NA"]})
    (group,) = result["groups"]
    assert group["status"] == "provisional"
    assert group["observed_count_residual"] == 0 and group["count_residual"] == 4
    assert group["accounted_principal"] == "10.00" and group["principal_residual"] == "11.00"
    assert group["unknown_principal_records"] == [3, 4]
    assert group["dispositions"]["unresolved"] == {
        "count": 4,
        "known_principal": "11.00",
        "records": [3, 4, 5, 6],
    }


def test_zero_residual_cannot_clear_duplicate_or_overlapping_positions(tmp_path):
    a = delivery(tmp_path / "a.csv", [loan("01", "0.00"), loan("02", "0.00"), loan("02", "0.00")])
    b = delivery(tmp_path / "b.csv", [loan("01", "0.00")], block="Transfers")
    ctrl = write_csv(
        tmp_path / "ctrl.csv", CONTROL_HEADERS, [control(a, 0, "0.00"), control(b, 0, "0.00")]
    )
    result = report([a, b], [ctrl])
    for group in result["groups"]:
        assert group["count_residual"] == 0 and group["principal_residual"] == "0.00"
        assert group["observed_count_residual"] == -group["observed_count"]
        assert group["status"] == "provisional" and "unresolved_rows" in group["reasons"]
    assert result["groups"][0]["dispositions"]["unresolved"]["records"] == [2, 3, 4]


def test_missing_duplicate_and_competing_control_evidence(tmp_path):
    absent = report([SAMPLE], [])
    (g,) = absent["groups"]
    assert g["reasons"] == ["missing_control"] and g["controls"] == []
    assert g["reported_count"] is g["count_residual"] is g["principal_residual"] is None
    competing = write_csv(tmp_path / "revised.csv", CONTROL_HEADERS, [control(SAMPLE, 3, "111.00")])
    duplicate = report([SAMPLE], [CONTROL, competing])
    (g,) = duplicate["groups"]
    assert g["reasons"] == ["duplicate_controls"]
    assert g["controls"] == [{"control_file": 1, "record": 2}, {"control_file": 2, "record": 2}]
    assert g["reported_count"] is g["reported_principal"] is g["principal_residual"] is None
    assert [f["rows"][0]["outstanding_principal"] for f in duplicate["control_files"]] == [
        "110.00",
        "111.00",
    ]


@pytest.mark.parametrize(
    ("count", "amount", "expected"),
    [
        ("3", "", (3, None, 0, None)),
        ("2.0", "0.00", (None, "0.00", None, "-110.00")),
        ("-1", "1e2", (None, None, None, None)),
    ],
)
def test_invalid_control_preserves_usable_measure_and_original_columns(
    tmp_path, count, amount, expected
):
    headers = ["Note", *reversed(CONTROL_HEADERS)]
    row = ["two\nlines", *reversed(control(SAMPLE, count, amount))]
    ctrl = write_csv(tmp_path / "invalid.csv", headers, [row])
    result = report([SAMPLE], [ctrl])
    (group,) = result["groups"]
    assert "invalid_control" in group["reasons"] and result["status"] == "provisional"
    assert (
        tuple(
            group[k]
            for k in (
                "reported_count",
                "reported_principal",
                "count_residual",
                "principal_residual",
            )
        )
        == expected
    )
    original = result["control_files"][0]["rows"][0]
    assert (original["first_line"], original["last_line"], original["raw"]) == (2, 3, row)


def test_unknown_dimensions_only_block_compatible_groups_and_unassigned_controls_are_visible(
    tmp_path,
):
    source = delivery(
        tmp_path / "detail.csv",
        [loan("1", "3.00"), loan("2", "", currency="?"), loan("3", "2.00", date=LATER)],
    )
    ctrl = write_csv(
        tmp_path / "ctrl.csv",
        CONTROL_HEADERS,
        [
            control(source, 1, "3.00"),
            control(source, 1, "2.00", date=LATER),
            control(source, 0, "0.00", currency=""),
            control(replace(source, path=Path("absent.csv")), 5, "99.00"),
        ],
    )
    result = report([source], [ctrl])
    sept, oct_ = result["groups"]
    assert sept["reasons"] == ["unassigned_source_rows", "unassigned_control_rows"]
    assert oct_["status"] == "reconciled" and result["status"] == "provisional"
    assert result["unassigned_rows"] == [
        {
            "source": 1,
            "record": 3,
            "reporting_date": DATE,
            "currency": None,
            "outstanding_principal": None,
        }
    ]
    assert result["unassigned_controls"] == [
        {"control_file": 1, "record": 4, "reason": "incomplete_control_scope"},
        {"control_file": 1, "record": 5, "reason": "unmatched_source"},
    ]


def test_empty_delivered_scope_and_absent_source_are_distinguished(tmp_path):
    empty = delivery(tmp_path / "empty.csv", [])
    ctrl = write_csv(
        tmp_path / "empty-control.csv",
        CONTROL_HEADERS,
        [
            control(empty, 0, "0.00"),
            control(empty, 1, "5.00", date=LATER),
            control(replace(empty, path=Path("not-delivered.csv")), 0, "0.00"),
        ],
    )
    result = report([empty], [ctrl])
    zero, missing = result["groups"]
    assert zero["status"] == "reconciled" and zero["observed_count"] == 0
    assert missing["count_residual"] == 1 and missing["principal_residual"] == "5.00"
    assert result["unassigned_controls"] == [
        {"control_file": 1, "record": 4, "reason": "unmatched_source"}
    ]
    no_scope = report([empty], [])
    assert no_scope["status"] == "provisional" and no_scope["sources_without_groups"] == [1]


def test_same_scoped_filename_is_ambiguous_and_repeated_deliveries_stay_separate(tmp_path):
    folder = tmp_path / "copy"
    folder.mkdir()
    a = delivery(tmp_path / "a.csv", [loan("1", "1.00")])
    b = delivery(folder / "a.csv", [loan("1", "1.00")])
    ctrl = write_csv(tmp_path / "ctrl.csv", CONTROL_HEADERS, [control(a, 1, "1.00")])
    result = report([a, b], [ctrl])
    assert result["unassigned_controls"] == [
        {"control_file": 1, "record": 2, "reason": "ambiguous_source"}
    ]
    assert [g["source"] for g in result["groups"]] == [1, 2]
    for g in result["groups"]:
        assert {"repeated_source_file", "ambiguous_source", "missing_control"} <= set(g["reasons"])
        assert g["reported_principal"] is None


def test_exact_principal_and_signed_cent_residual_ignore_process_decimal_context(tmp_path):
    amount = "9" * 65 + ".99"
    expected = "1" + "0" * 65 + ".00"
    source = delivery(tmp_path / "large.csv", [loan("01", amount), loan("02", "0.01", "N")])
    ctrl = write_csv(tmp_path / "control.csv", CONTROL_HEADERS, [control(source, 2, amount)])
    with localcontext() as ctx:
        ctx.prec = 2
        ctx.traps[Inexact] = True
        (group,) = report([source], [ctrl])["groups"]
    assert group["accounted_principal"] == expected and group["principal_residual"] == "-0.01"


def test_bad_layout_self_control_and_changed_control_cannot_publish(tmp_path, monkeypatch):
    output = tmp_path / "out.json"
    bad = write_csv(tmp_path / "bad.csv", CONTROL_HEADERS[:-1], [])
    with pytest.raises(ValueError, match="exactly one"):
        build_pool_snapshot([SAMPLE], control_files=[bad], output=output)
    with pytest.raises(ValueError, match="independent control"):
        build_pool_snapshot([SAMPLE], control_files=[SAMPLE.path], output=output)
    ctrl = write_csv(tmp_path / "ctrl.csv", CONTROL_HEADERS, [control(SAMPLE, 3, "110.00")])
    publisher = pool_snapshot.publish_new_bytes

    def change_before_publication(target, temp, content, guard):
        ctrl.write_bytes(ctrl.read_bytes() + b"changed")
        return publisher(target, temp, content, guard)

    monkeypatch.setattr(pool_snapshot, "publish_new_bytes", change_before_publication)
    with pytest.raises(ValueError, match="ctrl.csv changed"):
        build_pool_snapshot([SAMPLE], control_files=[ctrl], output=output)
    assert not output.exists() and not list(tmp_path.glob("*.tmp"))


def test_combined_bounds_include_control_files(tmp_path, monkeypatch):
    monkeypatch.setattr(pool_reconciliation, "MAX_CELLS", 43)
    with pytest.raises(ValueError, match="combined cell limit"):
        build_pool_snapshot([SAMPLE], control_files=[CONTROL])
    monkeypatch.setattr(pool_reconciliation, "MAX_CELLS", 44)
    monkeypatch.setattr(pool_reconciliation, "MAX_RESULT_BYTES", 1024)
    with pytest.raises(ValueError, match="evidence size limit"):
        build_pool_snapshot([SAMPLE], control_files=[CONTROL])


def test_cli_prints_or_saves_a_completed_provisional_report(tmp_path, capsys):
    args = [
        "pool-snapshot",
        "--source",
        SAMPLE.servicer,
        SAMPLE.portfolio,
        SAMPLE.block,
        str(SAMPLE.path),
    ]
    assert main([*args, "--control", str(CONTROL)]) == 0
    assert json.loads(capsys.readouterr().out)["reconciliation"]["status"] == "reconciled"
    assert main([*args, "--reconcile"]) == 3
    printed = json.loads(capsys.readouterr().out)
    assert printed["reconciliation"]["groups"][0]["reasons"] == ["missing_control"]
    target = tmp_path / "provisional.json"
    assert main([*args, "--reconcile", "--output", str(target)]) == 3
    assert "provisional" in capsys.readouterr().out and json.loads(target.read_bytes()) == printed
    before = target.read_bytes()
    assert main([*args, "--control", str(CONTROL), "--output", str(target)]) == 1
    assert "new .json" in capsys.readouterr().err and target.read_bytes() == before
