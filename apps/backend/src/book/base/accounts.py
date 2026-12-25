"""Which own account each file is of. All files of one bank are read together.

A file that prints the number of its account, or whose account a person chose, says it itself. For the others the
history says it: a file that opens with what another one closes with goes on with that account, and one that shows
another balance on the same days is of another account. One more file can change what is known of the earlier ones,
so the answer is worked out again from all of them.
"""

from __future__ import annotations

from collections.abc import Hashable, Iterable, Sequence
from dataclasses import dataclass, field
from uuid import UUID

from src.extraction import Listing, is_another, listing_goes_on


@dataclass(frozen=True, slots=True)
class File:
    """One statement. Only files of one kind (bank, currency, card or not) can be of one account."""

    id: UUID
    kind: Hashable
    # Known for sure: the file prints its number, or a person chose it.
    account: UUID | None
    # None: the file prints no balances.
    listing: Listing | None


@dataclass(slots=True)
class OwnAccount:
    """The files of one own account. Without ``account`` nothing says yet which one it is."""

    files: list[File]
    account: UUID | None = None


@dataclass(slots=True)
class Allotment:
    accounts: list[OwnAccount] = field(default_factory=list)
    # Files that may be of more than one account. A person has to say it.
    unknown: list[File] = field(default_factory=list)


def _any(test, some: Iterable[File], others: Iterable[File]) -> bool:
    return any(test(one.listing, other.listing) for one in some for other in others if one.listing and other.listing)


def _joined(files: Sequence[File]) -> list[list[File]]:
    """The files that certainly are of one account, however many files lie between them."""
    groups: list[list[File]] = []
    for file in files:
        near = [group for group in groups if _any(listing_goes_on, [file], group)]
        groups = [group for group in groups if group not in near] + [[file, *(of for group in near for of in group)]]
    return groups


def _place_in_time(file: File) -> tuple:
    listing = file.listing
    if listing is None:
        return (1, str(file.id))
    return (0, listing.start, listing.end, listing.opening, listing.closing, str(file.id))


def own_accounts(files: Iterable[File]) -> Allotment:
    """Sort the files by account. The order in which they came does not matter."""
    found = Allotment()
    kinds: dict[Hashable, list[File]] = {}
    for file in sorted(files, key=_place_in_time):
        kinds.setdefault(file.kind, []).append(file)
    for of_kind in kinds.values():
        accounts: dict[UUID, OwnAccount] = {}
        for file in of_kind:
            if file.account is not None:
                accounts.setdefault(file.account, OwnAccount([], file.account)).files.append(file)
        known = list(accounts.values())
        groups = _joined([file for file in of_kind if file.account is None])
        left = []
        for group in groups:
            going_on = [account for account in known if _any(listing_goes_on, group, account.files)]
            if len(going_on) == 1:
                going_on[0].files += group
            elif going_on:
                found.unknown += group
            else:
                left.append(group)
        for group in sorted(left, key=lambda group: min(map(_place_in_time, group))):
            possible = [account for account in known if not _any(is_another, group, account.files)]
            if not possible:
                known.append(OwnAccount(group))
            elif len(possible) == 1:
                possible[0].files += group
            else:
                found.unknown += group
        found.accounts += known
    return found
