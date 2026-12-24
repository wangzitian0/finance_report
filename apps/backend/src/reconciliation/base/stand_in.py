"""The accounts that stand for "the other side is not known yet".

A row can be posted before anything says where its money came from or went to: the default-category fill books it on
General Income or General Expense, and a named transfer waits in Processing. An entry whose other side is one of these
is a stand-in. When the other account's own row later says where the money went, the stand-in gives way to it.
"""

from __future__ import annotations

from src.ledger import PROCESSING_ACCOUNT_CODE, AccountLike

_FALLBACK_NAMES = ("general expense", "general income")
_FALLBACK_CODES = frozenset({"GENERAL-EXPENSE", "GENERAL-INCOME", "UNCLASSIFIED"})


def is_fallback_account(account: AccountLike | None) -> bool:
    """Say whether ``account`` takes rows that no one has placed."""
    if account is None:
        return False
    normalized = account.name.strip().casefold()
    return (
        any(normalized == name or normalized.startswith(f"{name} (") for name in _FALLBACK_NAMES)
        or account.code in _FALLBACK_CODES
    )


def is_stand_in_account(account: AccountLike | None) -> bool:
    """Say whether money booked against ``account`` still waits for its real other side."""
    if account is None:
        return False
    return is_fallback_account(account) or (account.is_system and account.code == PROCESSING_ACCOUNT_CODE)


__all__ = ["is_fallback_account", "is_stand_in_account"]
