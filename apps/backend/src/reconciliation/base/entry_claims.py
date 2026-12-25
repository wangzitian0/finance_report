"""Which account side of each journal entry a statement row already holds.

An entry can move money on several accounts: a transfer has two sides, and a split payment has one for each leg. A
row is the entry's money on the row's own account only, so it holds that side and leaves the others open.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID


@dataclass(slots=True)
class EntryClaims:
    """Account sides already held, keyed by entry id.

    ``matched`` holds the accounts of the rows with a live journal match, where ``None`` is a row with no known
    account. ``posted_from`` is the row that the entry was posted from and its account. It has no match of its own,
    and always keeps its side. A row that another statement of the account lists for the same money is posted too, and
    the books take one of the two entries back (``extraction/base/shared_days``): a match would leave that row with
    no entry on the day when the first statement goes.
    """

    matched: dict[str, set[UUID | None]] = field(default_factory=dict)
    posted_from: dict[str, tuple[UUID, UUID]] = field(default_factory=dict)

    def is_of_another_row(self, entry: Any, account_id: UUID | None, txn_id: UUID) -> bool:
        """Say whether another row of the account posted this entry. With no account, any other row is one."""
        source = self.posted_from.get(str(entry.id))
        return source is not None and source[0] != txn_id and account_id in (None, source[1])

    def is_free(self, entry: Any, account_id: UUID | None, txn_id: UUID) -> bool:
        """Say whether row ``txn_id`` on ``account_id`` can still be this entry's money."""
        held = self.matched.get(str(entry.id), set())
        if self.is_of_another_row(entry, account_id, txn_id):
            return False
        if account_id is None:
            # With no account there is no side to compare, so the row needs an entry that no match holds.
            return not held
        if not held:
            return True
        moved = {line.account_id for line in entry.lines}
        # A holder with no account, or on an account that the entry does not move, holds the whole entry.
        return all(holder is not None and holder != account_id and holder in moved for holder in held)

    def hold(self, entry_ids: Collection[str], account_id: UUID | None) -> None:
        """Record the match of a row on ``account_id`` to ``entry_ids``."""
        for entry_id in entry_ids:
            self.matched.setdefault(str(entry_id), set()).add(account_id)


__all__ = ["EntryClaims"]
