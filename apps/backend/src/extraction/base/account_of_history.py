"""Which account a statement belongs to when the file does not print the number of its account.

The history says it. A statement that opens with what another one closes with, or that lists the same rows on the days
that both cover, goes on with that account. One that shows another balance at the same moment, and other rows, is of
another account. Everything else is not known.
"""

from __future__ import annotations

from collections import defaultdict, Counter
from collections.abc import Hashable, Iterable, Mapping, Sequence
from datetime import date
from decimal import Decimal
from enum import Enum

from src.extraction.base.shared_days import Listing, agree, is_whole, rows_on_days_of_both, shared_events


class AnotherAccount(Enum):
    """What the history says when it names none of the accounts."""

    NEW = "new"
    NOT_KNOWN = "not_known"


def only_owes(listing: Listing) -> bool:
    """Whether it is the first bill of a card: nothing before, a debt after, and money on the account on no day.

    A new bank account shows money before it can pay any.
    """
    held, moved = listing.opening, defaultdict[date, Decimal](Decimal)
    for row in listing.rows:
        moved[row.on] += row.amount
    if held != 0 or listing.closing >= 0:
        return False
    return all((held := held + moved[on]) <= 0 for on in sorted(moved))


def listing_goes_on(one: Listing, other: Listing) -> bool:
    """Whether both are certainly of one account. Two empty accounts prove nothing by both holding 0.00."""
    early, late = sorted((one, other), key=lambda listing: (listing.start, listing.end))
    if late.start > early.end:
        return is_whole(early) and is_whole(late) and agree(early.closing, late.opening) and not agree(late.opening, 0)
    shared = shared_events(early, late)
    return shared is not None and (bool(shared) or not agree(late.opening, 0))


def is_another(one: Listing, other: Listing) -> bool:
    """Whether they cannot be of one account: they cover the same days, and most of what they show there differs."""
    if one.start > other.end or other.start > one.end or not (is_whole(one) and is_whole(other)):
        return False
    if shared_events(one, other) is not None:
        return False
    # One account whose files differ in a row, or in which date they print, still has most amounts on both. A second
    # account for it would show its balance twice, so a person has to look.
    of_one, of_other = (Counter(amount for _, amount in rows.elements()) for rows in rows_on_days_of_both(one, other))
    return (of_one & of_other).total() * 2 < max(1, min(of_one.total(), of_other.total()))


def accounts_that_go_on[AccountKey: Hashable](
    listing: Listing, held: Mapping[AccountKey, Sequence[Listing]]
) -> list[AccountKey]:
    """The accounts with a statement that is certainly of the same account as this one."""
    return [account for account, listings in held.items() if any(listing_goes_on(listing, other) for other in listings)]


def account_of_history[AccountKey: Hashable](
    listing: Listing, held: Mapping[AccountKey, Sequence[Listing]], waiting: Iterable[Listing] = ()
) -> AccountKey | AnotherAccount:
    """The account whose history the statement goes on with.

    ``held`` are the statements that each account has. ``waiting`` are statements without an account yet: a file in the
    middle of the pile can join two others, so the order in which a person takes them does not matter.
    """
    of_one_account = [listing]
    left = [other for other in waiting if other.statement_id != listing.statement_id]
    found = True
    while found:
        found = [other for other in left if any(listing_goes_on(member, other) for member in of_one_account)]
        of_one_account += found
        left = [other for other in left if other not in found]

    going_on = [
        account
        for account, listings in held.items()
        if any(listing_goes_on(member, other) for member in of_one_account for other in listings)
    ]
    if going_on:
        return going_on[0] if len(going_on) == 1 else AnotherAccount.NOT_KNOWN
    possible = [
        account
        for account, listings in held.items()
        if not any(is_another(member, other) for member in of_one_account for other in listings)
    ]
    if not possible:
        return AnotherAccount.NEW
    return possible[0] if len(possible) == 1 else AnotherAccount.NOT_KNOWN
