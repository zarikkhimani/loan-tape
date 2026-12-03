"""Included loan records and control totals common to whole-loan pool analytics."""

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Context, Decimal, localcontext
from threading import Event
from typing import Any

from loan_tape.workbook_index import check_cancelled

ZERO = Decimal("0.00")


@dataclass(frozen=True)
class IncludedScope:
    portfolio: str
    reporting_date: str
    currency: str
    source_groups: list[dict[str, Any]]
    rows: list[dict[str, Any]]
    principal: Decimal

    def summary(self) -> dict[str, Any]:
        return {
            "portfolio": self.portfolio,
            "reporting_date": self.reporting_date,
            "currency": self.currency,
            "source_groups": self.source_groups,
            "included_count": len(self.rows),
            "included_principal": format(self.principal, "f"),
        }


def included_scopes(
    sources: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    reconciliation: dict[str, Any],
    cancelled: Event | None,
) -> Iterator[IncludedScope]:
    included = {
        (row["source"], row["record"]): row for row in rows if row["disposition"] == "included"
    }
    scopes: defaultdict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for group in reconciliation["groups"]:
        source = sources[group["source"] - 1]
        scopes[source["portfolio"], group["reporting_date"], group["currency"]].append(group)

    for (portfolio, as_of, currency), groups in sorted(scopes.items()):
        check_cancelled(cancelled)
        scope_rows: list[dict[str, Any]] = []
        principal = ZERO
        # All included balances are nonnegative, have two decimal places and sum by source.
        precision = max(len(g["dispositions"]["included"]["known_principal"]) for g in groups)
        with localcontext(Context(prec=precision + len(str(len(groups))) + 2)):
            for group in groups:
                population = group["dispositions"]["included"]
                subtotal = ZERO
                for record in population["records"]:
                    check_cancelled(cancelled)
                    key = group["source"], record
                    row = included.pop(key, None)
                    if row is None:
                        raise ValueError(f"Unmatched or repeated included source record {key}.")
                    amount = Decimal(row["outstanding_principal"])
                    if (row["reporting_date"], row["currency"]) != (as_of, currency) or amount < 0:
                        raise ValueError(f"Invalid scope or principal for included record {key}.")
                    subtotal += amount
                    scope_rows.append(row)
                if len(population["records"]) != population["count"] or subtotal != Decimal(
                    population["known_principal"]
                ):
                    raise ValueError(
                        "Included records do not tie to the source count and principal."
                    )
                principal += subtotal
        yield IncludedScope(
            portfolio,
            as_of,
            currency,
            [{"source": g["source"], "status": g["status"]} for g in groups],
            scope_rows,
            principal,
        )
    if included:
        raise ValueError("Included loan records are missing from the source reconciliation.")


def rounded_ratio(numerator: Decimal, denominator: Decimal) -> str | None:
    """Round an exact ratio to hundredths, half up, under the caller's working precision."""
    if not denominator:
        return None
    hundredths, remainder = divmod(numerator.copy_abs() * 100, denominator)
    if remainder * 2 >= denominator:
        hundredths += 1
    if numerator < 0 and hundredths:
        hundredths = hundredths.copy_negate()
    return format(hundredths.scaleb(-2), ".2f")
