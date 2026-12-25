"""Which printed balances of a file that lists holdings are cash.

Such a file often prints the total of the account where a bank prints its balance. The file's own figures
decide: a balance is cash when the opening and the rows add up to the closing and the closing is not the total
of the holdings.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

from src.audit import STATEMENT_BALANCE_TOLERANCE


def is_total_of_holdings(figure: Decimal | None, holdings: Iterable[Decimal]) -> bool:
    """True when a printed figure is what the holdings add up to."""
    values = list(holdings)
    return (
        figure is not None and bool(values) and abs(figure - sum(values, Decimal("0"))) <= STATEMENT_BALANCE_TOLERANCE
    )


def printed_balance_not_cash(
    currency: str,
    opening: Decimal | None,
    closing: Decimal | None,
    *,
    moved: Decimal,
    holdings: Iterable[Decimal],
) -> str | None:
    """Why the printed balances of one currency are not booked as cash. None: they are cash, or none is printed."""
    if opening is None and closing is None:
        return None
    figure = f"closing balance {closing}" if closing is not None else f"opening balance {opening}"
    if opening is None or closing is None:
        why = "the file does not print both an opening and a closing balance"
    elif is_total_of_holdings(closing, holdings):
        why = "it is the total of the holdings"
    elif abs(opening + moved - closing) > STATEMENT_BALANCE_TOLERANCE:
        why = "the opening balance and the rows do not add up to it"
    else:
        return None
    return f"The printed {figure} {currency} was not taken as cash: {why}."
