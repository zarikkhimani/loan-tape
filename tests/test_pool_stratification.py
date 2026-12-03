"""Trace both pool stratifications back to the included loans and independent controls."""

import csv
import json
from dataclasses import replace
from decimal import Inexact, localcontext
from pathlib import Path

import pytest

from loan_tape import pool_snapshot
from loan_tape.cli import main
from loan_tape.pool_snapshot import PoolSource, build_pool_snapshot

FIXTURES = Path(__file__).parent / "fixtures" / "pool_snapshot"
SAMPLE = PoolSource(
    FIXTURES / "servicing" / "whole_loans.csv", "SYN-SERVICER", "SYN-BOOK", "Whole loans"
)
CONTROL = FIXTURES / "source_control.csv"
DATE = "2026-09-30"
LATER = "2026-10-31"
HEADER = [
    "Loan ID",
    "Facility ID",
    "Reporting Date",
    "Currency",
    "Facility Commitment",
    "Outstanding Principal",
    "Pool A Member",
    "Servicing Status",
    "Days Past Due",
]
DIMENSIONS = ("servicing_status", "days_past_due")


def loan(
    key, principal="1.00", status="CURRENT", days="0", *, member="Y", date=DATE, currency="USD"
):
    return [key, "F", date, currency, "150.00", principal, member, status, days]


def delivery(path, rows, header=HEADER, **scope):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)
    return replace(SAMPLE, path=path, **scope)


def tables(sources, **settings):
    return build_pool_snapshot(sources, stratify=True, **settings).to_dict()["stratifications"]


def by_label(table):
    return {b["label"]: b for b in table["buckets"]}


def test_servicing_sample_ties_to_included_records_and_preserves_previous_snapshot():
    plain = build_pool_snapshot([SAMPLE], control_files=[CONTROL])
    document = build_pool_snapshot([SAMPLE], control_files=[CONTROL], stratify=True).to_dict()
    result = document.pop("stratifications")
    assert document == plain.to_dict()
    assert result["reconciliation_status"] == "reconciled"
    assert result["source_columns"] == [{"source": 1, "servicing_status": 8, "days_past_due": 9}]
    with SAMPLE.path.open(newline="") as stream:
        _, *all_rows = csv.reader(stream)
    with (FIXTURES / "whole_loans.csv").open(newline="") as stream:
        _, *basic = csv.reader(stream)
    assert [row[:7] for row in all_rows] == basic
    (group,) = result["groups"]
    assert (group["portfolio"], group["reporting_date"], group["currency"]) == (
        "SYN-BOOK",
        DATE,
        "USD",
    )
    assert group["source_groups"] == [{"source": 1, "status": "reconciled"}]
    assert (group["included_count"], group["included_principal"]) == (2, "100.00")
    for dim, labels, raw in [
        ("servicing_status", ["CURRENT", "DELINQUENT"], ["CURRENT", "DELINQUENT"]),
        ("days_past_due", ["0", "30-59"], ["0", "45"]),
    ]:
        table = group[dim]
        assert (table["loan_count"], table["outstanding_principal"]) == (2, "100.00")
        populated = [b for b in table["buckets"] if b["loan_count"]]
        assert [
            (
                b["label"],
                b["loan_count"],
                b["outstanding_principal"],
                b["percent_of_included_principal"],
            )
            for b in populated
        ] == [(labels[0], 1, "60.00", "60.00"), (labels[1], 1, "40.00", "40.00")]
        refs = [ref for b in populated for ref in b["records"]]
        assert refs == [{"source": 1, "record": 2}, {"source": 1, "record": 3}]
        column = result["source_columns"][0][dim] - 1
        assert [all_rows[ref["record"] - 2][column] for ref in refs] == raw


def test_dpd_edges_missingness_and_unclassified_values_do_not_change_membership(tmp_path):
    values = [
        "00",
        "1",
        "29",
        "030",
        "59",
        "60",
        "89",
        "90",
        "9" * 5000,
        "",
        " ",
        "999",
        "-1",
        "30.0",
        "30-59",
        " 5",
        "５",
        "=1+2",
    ]
    rows = [loan(str(i), days=days) for i, days in enumerate(values)]
    rows.append(loan("absent")[:-1])
    source = delivery(tmp_path / "days.csv", rows)
    (group,) = tables([source], missing_tokens={"days_past_due": ["999"]})["groups"]
    assert group["included_count"] == len(rows)
    buckets = by_label(group["days_past_due"])
    assert {
        label: [r["record"] for r in buckets[label]["records"]]
        for label in ["0", "1-29", "30-59", "60-89", "90+"]
    } == {"0": [2], "1-29": [3, 4], "30-59": [5, 6], "60-89": [7, 8], "90+": [9, 10]}
    assert [r["reason"] for r in buckets["Missing"]["records"]] == [
        "blank",
        "whitespace",
        "missing_token",
        "absent",
    ]
    assert [r["reason"] for r in buckets["Unclassified"]["records"]] == ["invalid_day_count"] * 6
    assert by_label(group["servicing_status"])["CURRENT"]["loan_count"] == len(rows)


def test_servicer_labels_are_literal_and_analytical_missing_tokens_leave_reconciliation_intact(
    tmp_path,
):
    literals = ["01", "1", "current", "CURRENT", " CURRENT ", "Missing", "Unclassified", "NA", " "]
    source = delivery(
        tmp_path / "labels.csv", [loan(str(i), status=s, days="30") for i, s in enumerate(literals)]
    )
    settings = {"missing_tokens": {"servicing_status": ["NA"]}}
    document = build_pool_snapshot([source], stratify=True, **settings).to_dict()
    result = document.pop("stratifications")
    assert document == build_pool_snapshot([source], control_files=[]).to_dict()
    (group,) = result["groups"]
    buckets = group["servicing_status"]["buckets"]
    assert {b["label"] for b in buckets if b["kind"] == "reported"} == set(literals[:7])
    assert [r["reason"] for r in next(b for b in buckets if b["kind"] == "missing")["records"]] == [
        "missing_token",
        "whitespace",
    ]
    (limited,) = tables([source], status_codes=["01", "CURRENT", "Missing"], **settings)["groups"]
    buckets = limited["servicing_status"]["buckets"]
    unknown = next(b for b in buckets if b["kind"] == "unclassified")
    assert [(r["record"], r["reason"]) for r in unknown["records"]] == [
        (3, "unrecognized_status"),
        (4, "unrecognized_status"),
        (6, "unrecognized_status"),
        (8, "unrecognized_status"),
    ]
    assert by_label(limited["days_past_due"])["30-59"]["loan_count"] == len(literals)


def test_seven_column_and_reordered_deliveries_keep_available_dimensions(tmp_path):
    (legacy,) = tables(
        [replace(SAMPLE, path=FIXTURES / "whole_loans.csv")], control_files=[CONTROL]
    )["groups"]
    for dim in DIMENSIONS:
        bucket = by_label(legacy[dim])["Missing"]
        assert bucket["outstanding_principal"] == "100.00"
        assert [r["reason"] for r in bucket["records"]] == ["missing_column", "missing_column"]
    raw = loan("1", status="01")[:-1]
    renamed = delivery(tmp_path / "shifted.csv", [list(reversed(raw))], list(reversed(HEADER[:-1])))
    result = tables([renamed])
    assert result["source_columns"] == [{"source": 1, "servicing_status": 1, "days_past_due": None}]
    (group,) = result["groups"]
    assert by_label(group["servicing_status"])["01"]["loan_count"] == 1
    assert by_label(group["days_past_due"])["Missing"]["loan_count"] == 1


def test_different_source_blocks_combine_only_within_portfolio_date_and_currency(tmp_path):
    a = delivery(
        tmp_path / "a.csv",
        [
            loan("1", "5.00", status="01"),
            loan("1", "45.00", currency="EUR"),
            loan("1", "30.00", date=LATER),
        ],
    )
    b = delivery(tmp_path / "b.csv", [loan("2", "10.00", status="01", days="2")], block="Transfers")
    c = delivery(tmp_path / "c.csv", [loan("1", "5.00", status="01", days="29")], servicer="Other")
    d = delivery(tmp_path / "d.csv", [loan("1", "70.00")], portfolio="Other Book")
    result = tables([a, b, c, d], currencies=["EUR", "USD"])
    assert result["reconciliation_status"] == "provisional"
    scopes = {(g["portfolio"], g["reporting_date"], g["currency"]): g for g in result["groups"]}
    assert {key: g["included_principal"] for key, g in scopes.items()} == {
        ("SYN-BOOK", DATE, "USD"): "20.00",
        ("SYN-BOOK", DATE, "EUR"): "45.00",
        ("SYN-BOOK", LATER, "USD"): "30.00",
        ("Other Book", DATE, "USD"): "70.00",
    }
    scope = scopes["SYN-BOOK", DATE, "USD"]
    assert [g["source"] for g in scope["source_groups"]] == [1, 2, 3]
    observed = {
        b["servicer"]: b for b in scope["servicing_status"]["buckets"] if b["kind"] == "reported"
    }
    assert {
        k: (v["label"], v["outstanding_principal"], v["percent_of_included_principal"])
        for k, v in observed.items()
    } == {"SYN-SERVICER": ("01", "15.00", "75.00"), "Other": ("01", "5.00", "25.00")}
    assert by_label(scope["days_past_due"])["1-29"]["records"] == [
        {"source": 2, "record": 2},
        {"source": 3, "record": 2},
    ]


def test_provisional_pool_excludes_every_conflicted_unresolved_or_outside_row(tmp_path):
    a = delivery(
        tmp_path / "a.csv",
        [
            loan("1", "75.00"),
            loan("2", "5.00", member="N"),
            loan("3", "100.00"),
            loan("4", ""),
            loan("5", "3.00", date=""),
        ],
    )
    b = delivery(
        tmp_path / "b.csv", [loan("1", "75.00"), loan("6", "0.00", status="PAID", days="95")]
    )
    result = tables([a, b])
    (group,) = result["groups"]
    assert result["reconciliation_status"] == "provisional"
    assert (group["included_count"], group["included_principal"]) == (2, "100.00")
    for dim in DIMENSIONS:
        refs = [r for bucket in group[dim]["buckets"] for r in bucket["records"]]
        assert sorted((r["source"], r["record"]) for r in refs) == [(1, 4), (2, 3)]
    zero = by_label(group["days_past_due"])["90+"]
    assert (
        zero["loan_count"],
        zero["outstanding_principal"],
        zero["percent_of_included_principal"],
    ) == (1, "0.00", "0.00")


@pytest.mark.parametrize(
    ("rows", "count"), [([loan("0", "0.00")], 1), ([loan("1", "5.00", member="N")], 0), ([], 0)]
)
def test_zero_denominator_and_empty_controlled_population_show_unavailable_shares(
    tmp_path, rows, count
):
    source = delivery(tmp_path / SAMPLE.path.name, rows)
    (group,) = tables([source], control_files=[CONTROL])["groups"]
    assert (group["included_count"], group["included_principal"]) == (count, "0.00")
    for dim in DIMENSIONS:
        assert group[dim]["loan_count"] == count
        assert all(b["percent_of_included_principal"] is None for b in group[dim]["buckets"])


def test_percentage_rounding_and_exact_balances_ignore_caller_decimal_context(tmp_path):
    unit = "1" + "0" * 69 + ".00"
    multiple = "31" + "0" * 69 + ".00"
    source = delivery(
        tmp_path / "large.csv", [loan("1", unit, "A"), loan("2", multiple, "B", days="60")]
    )
    with localcontext() as ctx:
        ctx.prec = 2
        ctx.traps[Inexact] = True
        (group,) = tables([source])["groups"]
    assert group["included_principal"] == "32" + "0" * 69 + ".00"
    status = by_label(group["servicing_status"])
    assert (status["A"]["outstanding_principal"], status["A"]["percent_of_included_principal"]) == (
        unit,
        "3.13",
    )
    assert status["B"]["percent_of_included_principal"] == "96.88"


def test_ambiguous_headers_and_conflicting_field_settings_fail_before_publication(tmp_path):
    source = delivery(
        tmp_path / "conflict.csv", [loan("1") + ["second"]], HEADER + ["Days Past Due"]
    )
    target = tmp_path / "out.json"
    assert build_pool_snapshot([source]).to_dict()["counts"]["included"] == 1
    with pytest.raises(ValueError, match="exactly one 'Days Past Due'"):
        build_pool_snapshot([source], stratify=True, output=target)
    for options, message in [
        ({"stratify": True, "missing_tokens": {"days_past_due": ["000"]}}, "zero days"),
        (
            {
                "stratify": True,
                "status_codes": ["A"],
                "missing_tokens": {"servicing_status": ["A"]},
            },
            "missing token",
        ),
        ({"status_codes": ["A"]}, "require stratification"),
        ({"stratify": True, "status_codes": "ABC"}, "sequence of literals"),
    ]:
        with pytest.raises(ValueError, match=message):
            build_pool_snapshot([SAMPLE], output=target, **options)
    assert not target.exists()


def test_inconsistent_reconciliation_and_size_limit_cannot_publish(tmp_path, monkeypatch):
    target = tmp_path / "out.json"
    plain = build_pool_snapshot([SAMPLE], control_files=[CONTROL])
    with monkeypatch.context() as patch:
        patch.setattr(pool_snapshot, "MAX_RESULT_BYTES", len(plain.document_json) + 100)
        with pytest.raises(ValueError, match="size limit"):
            build_pool_snapshot([SAMPLE], control_files=[CONTROL], stratify=True, output=target)
    original = pool_snapshot.reconcile_population

    def wrong_balance(*args, **kwargs):
        result = original(*args, **kwargs)
        result["groups"][0]["dispositions"]["included"]["known_principal"] = "99.99"
        return result

    monkeypatch.setattr(pool_snapshot, "reconcile_population", wrong_balance)
    with pytest.raises(ValueError, match="do not tie"):
        build_pool_snapshot([SAMPLE], control_files=[CONTROL], stratify=True, output=target)
    assert not target.exists()


def test_cli_saves_provisional_tables_and_rejects_changed_inputs(tmp_path, capsys, monkeypatch):
    source = delivery(tmp_path / SAMPLE.path.name, [loan("1", "15.00", status="X")])
    args = [
        "pool-snapshot",
        "--source",
        source.servicer,
        source.portfolio,
        source.block,
        str(source.path),
        "--stratify",
        "--status-code",
        "CURRENT",
    ]
    assert main(args) == 3
    printed = json.loads(capsys.readouterr().out)
    (group,) = printed["stratifications"]["groups"]
    assert by_label(group["servicing_status"])["Unclassified"]["outstanding_principal"] == "15.00"
    target = tmp_path / "pool.json"
    assert main([*args, "--output", str(target)]) == 3
    assert json.loads(target.read_bytes()) == printed
    assert main([*args, "--output", str(target)]) == 1
    capsys.readouterr()
    original = pool_snapshot.stratify_population

    def change_after_stratifying(*args, **kwargs):
        result = original(*args, **kwargs)
        source.path.write_bytes(source.path.read_bytes() + b"changed")
        return result

    monkeypatch.setattr(pool_snapshot, "stratify_population", change_after_stratifying)
    second = tmp_path / "stale.json"
    assert main([*args, "--output", str(second)]) == 1
    assert "changed during the pool snapshot" in capsys.readouterr().err
    assert not second.exists() and not list(tmp_path.glob("*.tmp"))
