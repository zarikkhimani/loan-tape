"""Command-line access to the whole-loan CSV snapshot."""

import argparse
import sys
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

from loan_tape.pool_snapshot import POSITION_FIELDS, PoolSource, build_pool_snapshot
from loan_tape.pool_stratification import HEADERS as STRATIFICATION_HEADERS
from loan_tape.pool_weighted_averages import HEADERS as WEIGHTED_HEADERS
from loan_tape.rate_parser import RATE_UNITS


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="loan-tape pool-snapshot",
        description="Build a source-linked Pool A snapshot using the whole-loan CSV profile.",
    )
    parser.add_argument(
        "--source",
        action="append",
        nargs=4,
        required=True,
        metavar=("SERVICER", "PORTFOLIO", "BLOCK", "CSV"),
        help="Supply one delivery. Repeat to check deliveries together for overlapping positions.",
    )
    parser.add_argument(
        "--currency",
        action="append",
        metavar="CODE",
        help="Confirm a currency in the input. Repeat for mixed currencies. Default: USD.",
    )
    parser.add_argument(
        "--missing-token",
        action="append",
        nargs=2,
        metavar=("FIELD", "LITERAL"),
        help=(
            f"Declare a missing token for one field. Fields: {', '.join(POSITION_FIELDS)}. "
            f"With --stratify: {', '.join(STRATIFICATION_HEADERS)}. "
            f"With --weighted-averages: {', '.join(WEIGHTED_HEADERS)}."
        ),
    )
    parser.add_argument(
        "--control",
        action="append",
        type=Path,
        metavar="CSV",
        help="Reconcile against this independent full-source control. Repeat for more files.",
    )
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help="Report reconciliation even when no control file is available.",
    )
    parser.add_argument(
        "--stratify",
        action="store_true",
        help="Reconcile the population and stratify included principal by servicing status and days past due.",
    )
    parser.add_argument(
        "--status-code",
        action="append",
        metavar="LITERAL",
        help="With --stratify, list an accepted literal servicing status. Repeat for each code.",
    )
    parser.add_argument(
        "--weighted-averages",
        action="store_true",
        help="Reconcile and calculate principal-weighted annual cash coupon and days to maturity.",
    )
    parser.add_argument(
        "--coupon-unit",
        choices=RATE_UNITS,
        help="With --weighted-averages, confirm the unit for bare cash coupons across all deliveries.",
    )
    parser.add_argument("--output", type=Path, help="Save to a new JSON file. Default: print JSON.")
    args = parser.parse_args(argv)
    tokens: defaultdict[str, list[str]] = defaultdict(list)
    for field, literal in args.missing_token or []:
        tokens[field].append(literal)
    controls = args.control or ([] if args.reconcile else None)
    try:
        sources = [
            PoolSource(Path(path), servicer, portfolio, block)
            for servicer, portfolio, block, path in args.source
        ]
        result = build_pool_snapshot(
            sources,
            currencies=args.currency or ("USD",),
            missing_tokens=tokens,
            control_files=controls,
            stratify=args.stratify,
            status_codes=args.status_code,
            weighted_averages=args.weighted_averages,
            coupon_unit=args.coupon_unit,
            output=args.output,
        )
    except (ValueError, OSError) as error:
        print(f"Pool snapshot failed: {error}", file=sys.stderr)
        return 1
    status = (
        result.to_dict()["reconciliation"]["status"]
        if controls is not None or args.stratify or args.weighted_averages
        else None
    )
    if args.output is None:
        print(result.document_json)
    else:
        detail = f" ({status})" if status else ""
        print(f"Saved pool snapshot {result.id} to {args.output}{detail}")
    return 3 if status == "provisional" else 0
