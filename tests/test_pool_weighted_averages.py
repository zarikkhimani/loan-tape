"""Verify principal weights, calendar days, metric coverage and source evidence."""

import csv
import json
from dataclasses import replace
from decimal import Inexact, localcontext
from pathlib import Path
from threading import Event

import pytest

from loan_tape import pool_snapshot
from loan_tape.cli import main
from loan_tape.pool_snapshot import PoolSource, build_pool_snapshot
from loan_tape.workbook_index import ScanCancelled

FIXTURES = Path(__file__).parent / "fixtures" / "pool_snapshot"
SAMPLE = PoolSource(
    FIXTURES / "weighted" / "whole_loans.csv", "SYN-SERVICER", "SYN-BOOK", "Whole loans"
)
CONTROL = FIXTURES / "source_control.csv"
AS_OF = "2026-09-30"
IN_100_DAYS = "2027-01-08"
HEADER = [
    "Loan ID",
    "Facility ID",
    "Reporting Date",
    "Currency",
    "Facility Commitment",
    "Outstanding Principal",
    "Pool A Member",
    "Current Cash Coupon",
    "Current Maturity Date",
]


def loan(
    key,
    principal="1.00",
    coupon="5%",
    maturity=IN_100_DAYS,
    *,
    member="Y",
    date=AS_OF,
    currency="USD",
):
    return [key, "F", date, currency, "150.00", principal, member, coupon, maturity]


def delivery(path, rows, header=HEADER, **scope):
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)
    return replace(SAMPLE, path=path, **scope)


def averages(sources, **options):
    return build_pool_snapshot(sources, weighted_averages=True, **options).to_dict()[
        "weighted_averages"
    ]


def coverage(metric):
    return (
        metric["value"],
        metric["used_count"],
        metric["used_principal"],
        metric["omitted_count"],
        metric["omitted_principal"],
        metric["coverage_percent"],
    )


def test_controlled_sample_matches_hand_calculation_and_preserves_prior_sections():
    options = {"control_files": [CONTROL]}
    prior = build_pool_snapshot([SAMPLE], stratify=True, **options).to_dict()
    combined = build_pool_snapshot(
        [SAMPLE], weighted_averages=True, stratify=True, **options
    ).to_dict()
    weighted = combined.pop("weighted_averages")
    assert combined == prior
    assert averages([SAMPLE], **options) == weighted
    assert weighted["reconciliation_status"] == "reconciled"
    assert weighted["source_columns"] == [
        {"source": 1, "cash_coupon_rate": 10, "current_maturity_date": 11}
    ]
    assert (weighted["coupon_basis"], weighted["maturity_basis"]) == (
        "current_annual_cash_coupon",
        "actual_calendar_days_to_current_contractual_maturity",
    )
    with SAMPLE.path.open(newline="") as stream:
        sample = list(csv.reader(stream))
    with (FIXTURES / "servicing" / SAMPLE.path.name).open(newline="") as stream:
        assert [row[:9] for row in sample] == list(csv.reader(stream))
    (group,) = weighted["groups"]
    assert (group["included_count"], group["included_principal"]) == (2, "100.00")
    assert group["source_groups"] == [{"source": 1, "status": "reconciled"}]
    wac, wam = group["wac"], group["wam"]
    assert (wac["unit"], wac["weighted_sum"], coverage(wac)) == (
        "percent",
        "620.00",
        ("6.20", 2, "100.00", 0, "0.00", "100.00"),
    )
    assert (wam["unit"], wam["weighted_sum"], coverage(wam)) == (
        "days",
        "22000.00",
        ("220.00", 2, "100.00", 0, "0.00", "100.00"),
    )
    for metric in [wac, wam]:
        assert metric["unavailable_reason"] is None
        assert [
            (r["source"], r["record"], r["principal"], r["used"], r["reasons"])
            for r in metric["records"]
        ] == [(1, 2, "60.00", True, []), (1, 3, "40.00", True, [])]
    assert [r["coupon_percent"] for r in wac["records"]] == ["5", "8"]
    assert [r["days_remaining"] for r in wam["records"]] == [100, 400]
    assert [sample[r["record"] - 1][9] for r in wac["records"]] == ["5%", "8%"]
    assert [sample[r["record"] - 1][10] for r in wam["records"]] == [
        r["current_maturity_date"] for r in wam["records"]
    ]


def test_each_measure_has_its_own_coverage_and_omission_reasons(tmp_path):
    source = delivery(
        tmp_path / "partial.csv",
        [
            loan("a", "60.00", "5%", AS_OF),
            loan("b", "30.00", "", IN_100_DAYS),
            loan("c", "10.00", "0%", "2026-09-29"),
            loan("d", "0.00", "N/A", "2026-09-29"),
            loan("e", "8.00", "800%", AS_OF, member="N"),
            loan("f", "", "800%", AS_OF),
        ],
    )
    (group,) = averages([source], missing_tokens={"cash_coupon_rate": ["N/A"]})["groups"]
    wac, wam = group["wac"], group["wam"]
    assert coverage(wac) == ("4.29", 2, "70.00", 2, "30.00", "70.00")
    assert coverage(wam) == ("33.33", 2, "90.00", 2, "10.00", "90.00")
    assert [r["reasons"] for r in wac["records"]] == [
        [],
        ["blank"],
        [],
        ["missing_token", "zero_principal"],
    ]
    assert [r["days_remaining"] for r in wam["records"]] == [0, 100, -1, -1]
    assert [r["reasons"] for r in wam["records"]] == [
        [],
        [],
        ["past_maturity"],
        ["past_maturity", "zero_principal"],
    ]
    assert [r["record"] for r in wam["records"]] == [2, 3, 4, 5]


def test_unitless_and_composite_coupons_exact_units_and_single_basis(tmp_path):
    coupons = [
        "0.0625",
        "625 bps",
        "6.25%",
        "0.0625 decimal",
        "-1%",
        "0%",
        "SOFR + 625 bps",
        " 5%",
        "=1+2",
    ]
    source = delivery(
        tmp_path / "rates.csv",
        [loan(str(i), coupon=rate) + ["40%", "50%", "400 bps"] for i, rate in enumerate(coupons)],
        HEADER + ["PIK Coupon", "Total Coupon", "Spread"],
    )
    (group,) = averages([source])["groups"]
    rows = group["wac"]["records"]
    assert rows[0]["parse_status"] == "ambiguous" and rows[0]["reasons"] == ["unit_required"]
    assert [r["source_unit"] for r in rows[1:6]] == [
        "basis_points",
        "percent",
        "decimal_rate",
        "percent",
        "percent",
    ]
    assert rows[6]["reasons"] == ["composite_rate_not_enabled"]
    assert rows[7]["reasons"] == ["surrounding_whitespace"] and not rows[8]["used"]
    assert coverage(group["wac"]) == ("3.55", 5, "5.00", 4, "4.00", "55.56")
    assert group["wam"]["used_count"] == 9
    confirmed = averages([source], coupon_unit="decimal_rate")
    assert confirmed["rate_profile"]["unitless_text_unit"] == "decimal_rate"
    (group,) = confirmed["groups"]
    assert group["wac"]["records"][0]["coupon_percent"] == "6.25"
    assert coverage(group["wac"]) == ("4.00", 6, "6.00", 3, "3.00", "66.67")


def test_maturity_uses_actual_calendar_days_and_preserves_missing_kinds(tmp_path):
    dates = ["2024-03-01", "2024-02-29", "2024-02-28", "02/03/2024", "2025-02-29", "", " ", "9999"]
    rows = [loan(str(i), maturity=m, date="2024-02-28") for i, m in enumerate(dates)]
    rows.append(loan("absent", date="2024-02-28")[:-1])
    source = delivery(tmp_path / "dates.csv", rows)
    (group,) = averages([source], missing_tokens={"current_maturity_date": ["9999"]})["groups"]
    assert coverage(group["wam"]) == ("1.00", 3, "3.00", 6, "6.00", "33.33")
    assert [r.get("days_remaining") for r in group["wam"]["records"][:3]] == [2, 1, 0]
    assert [r["reasons"] for r in group["wam"]["records"][3:]] == [
        ["invalid_date"],
        ["invalid_date"],
        ["blank"],
        ["whitespace"],
        ["missing_token"],
        ["absent"],
    ]
    assert group["wac"]["coverage_percent"] == "100.00"


@pytest.mark.parametrize(
    ("rows", "count"),
    [
        ([], 0),
        ([loan("outside", member="N")], 0),
        ([loan("paid", "0.00")], 1),
    ],
)
def test_zero_balance_and_empty_controlled_pools(tmp_path, rows, count):
    source = delivery(tmp_path / SAMPLE.path.name, rows)
    (group,) = averages([source], control_files=[CONTROL])["groups"]
    assert group["included_count"] == count
    for metric in (group["wac"], group["wam"]):
        assert coverage(metric) == (None, 0, "0.00", count, "0.00", None)
        assert metric["unavailable_reason"] == "no_usable_positive_principal"
        if count:
            assert metric["records"][0]["reasons"] == ["zero_principal"]


def test_legacy_absent_or_reordered_headers_and_no_substitution(tmp_path):
    legacy = replace(SAMPLE, path=FIXTURES / "whole_loans.csv")
    (group,) = averages([legacy], control_files=[CONTROL])["groups"]
    for metric in (group["wac"], group["wam"]):
        assert coverage(metric) == (None, 0, "0.00", 2, "100.00", "0.00")
        assert all(r["reasons"] == ["missing_column"] for r in metric["records"])
    header = [*reversed(HEADER[:-2]), "Current Maturity Date", "Total Coupon"]
    source = delivery(
        tmp_path / "reordered.csv", [[*reversed(loan("a")[:-2]), AS_OF, "50%"]], header
    )
    weighted = averages([source])
    assert weighted["source_columns"] == [
        {"source": 1, "cash_coupon_rate": None, "current_maturity_date": 8}
    ]
    (group,) = weighted["groups"]
    assert coverage(group["wam"]) == ("0.00", 1, "1.00", 0, "0.00", "100.00")
    assert group["wac"]["value"] is None


def test_scopes_and_source_references_use_only_uncontested_included_positions(tmp_path):
    a = delivery(
        tmp_path / "a.csv",
        [
            loan("overlap", "90.00"),
            loan("a", coupon="10%"),
            loan("a", coupon="20%", currency="EUR"),
            loan("a", coupon="30%", date="2026-09-29"),
        ],
    )
    b = delivery(
        tmp_path / "b.csv",
        [loan("overlap", "90.00"), loan("b", "3.00", "2%", AS_OF)],
        block="Other block",
    )
    c = delivery(tmp_path / "c.csv", [loan("a", coupon="40%")], portfolio="Other book")
    result = averages([a, b, c], currencies=["USD", "EUR"])
    assert result["reconciliation_status"] == "provisional"
    scopes = {(g["portfolio"], g["reporting_date"], g["currency"]): g for g in result["groups"]}
    assert {key: (g["wac"]["value"], g["wam"]["value"]) for key, g in scopes.items()} == {
        ("SYN-BOOK", AS_OF, "USD"): ("4.00", "25.00"),
        ("SYN-BOOK", AS_OF, "EUR"): ("20.00", "100.00"),
        ("SYN-BOOK", "2026-09-29", "USD"): ("30.00", "101.00"),
        ("Other book", AS_OF, "USD"): ("40.00", "100.00"),
    }
    group = scopes["SYN-BOOK", AS_OF, "USD"]
    assert group["source_groups"] == [
        {"source": 1, "status": "provisional"},
        {"source": 2, "status": "provisional"},
    ]
    for name in ("wam", "wac"):
        assert [(r["source"], r["record"]) for r in group[name]["records"]] == [(1, 3), (2, 3)]


@pytest.mark.parametrize(
    ("coupon", "expected"),
    [
        ("-1.005%", "-1.01"),
        ("1.005%", "1.01"),
        ("-0.001%", "0.00"),
        ("1.004" + "9" * 100 + "%", "1.00"),
    ],
)
def test_weighted_rounding_uses_exact_values_at_large_balances(tmp_path, coupon, expected):
    source = delivery(
        tmp_path / "precision.csv",
        [
            loan("a", "199" + "0" * 70 + ".00", coupon, AS_OF),
            loan("b", "1" + "0" * 70 + ".00", coupon, "2026-10-01"),
        ],
    )
    with localcontext() as ctx:
        ctx.prec = 2
        ctx.traps[Inexact] = True
        (group,) = averages([source])["groups"]
    assert group["wac"]["value"] == expected
    assert group["wam"]["value"] == "0.01"  # 1 day weighted by 1/200 gives exactly 0.005.
    assert group["wac"]["used_principal"] == "200" + "0" * 70 + ".00"


def test_api_rejects_ambiguous_mappings_conflicting_options_and_hidden_zeros(tmp_path):
    target = tmp_path / "out.json"
    for field in ("Current Cash Coupon", "Current Maturity Date"):
        source = delivery(tmp_path / "duplicate.csv", [loan("a") + [""]], [*HEADER, field])
        assert build_pool_snapshot([source]).to_dict()["counts"]["included"] == 1
        with pytest.raises(ValueError, match="exactly one"):
            averages([source], output=target)
    with pytest.raises(ValueError, match="requires weighted averages"):
        build_pool_snapshot([SAMPLE], coupon_unit="percent", output=target)
    with pytest.raises(ValueError, match="Invalid missing-token policy"):
        build_pool_snapshot([SAMPLE], stratify=True, missing_tokens={"cash_coupon_rate": ["NA"]})
    for zero in ("0", "-0.00%", "+0 bps", ".000 decimal"):
        with pytest.raises(ValueError, match="zero coupon"):
            averages([SAMPLE], missing_tokens={"cash_coupon_rate": [zero]}, output=target)
    assert not target.exists()


def test_cli_provisional_status_and_source_change_or_cancellation_prevent_publication(
    tmp_path, capsys, monkeypatch
):
    source = delivery(tmp_path / "cli.csv", [loan("a", coupon="6.25")])
    args = [
        "pool-snapshot",
        "--source",
        source.servicer,
        source.portfolio,
        source.block,
        str(source.path),
        "--weighted-averages",
        "--coupon-unit",
        "percent",
    ]
    assert main(args) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["weighted_averages"]["groups"][0]["wac"]["value"] == "6.25"
    assert result["reconciliation"]["status"] == "provisional" and "stratifications" not in result
    target = tmp_path / "stale.json"
    original = pool_snapshot.weighted_pool_averages

    def change_source(*args, **kwargs):
        result = original(*args, **kwargs)
        source.path.write_bytes(source.path.read_bytes() + b"changed")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(pool_snapshot, "weighted_pool_averages", change_source)
        assert main([*args, "--output", str(target)]) == 1
        assert "changed during the pool snapshot" in capsys.readouterr().err
    plain = build_pool_snapshot([SAMPLE], control_files=[])
    monkeypatch.setattr(pool_snapshot, "MAX_RESULT_BYTES", len(plain.document_json) + 100)
    with pytest.raises(ValueError, match="size limit"):
        averages([SAMPLE], output=target)
    stop = Event()
    stop.set()
    with pytest.raises(ScanCancelled):
        averages([SAMPLE], cancelled=stop, output=target)
    assert not target.exists()
