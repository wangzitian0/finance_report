"""The nature that the category table gives an income or expense line (#3508).

A transaction category states what an income or expense line is. Where nobody confirmed the nature of the
account, the reports take it from here, so the missing nature moves no amount of a categorized line.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from src.ledger import ACCOUNT_TYPE_BY_NATURE, AccountNature, AccountType
from src.reconciliation import CATEGORY_TABLE

_PROFIT_AND_LOSS = frozenset({AccountType.INCOME, AccountType.EXPENSE})
_NATURE_BY_CATEGORY: Mapping[str, AccountNature] = MappingProxyType(
    {
        definition.category.value: definition.counterpart_nature
        for definition in CATEGORY_TABLE
        if definition.counterpart_nature is not None
        and ACCOUNT_TYPE_BY_NATURE[definition.counterpart_nature] in _PROFIT_AND_LOSS
    }
)


#: The categories that place a line on their own, for each account type that a category can place.
PLACING_CATEGORIES: Mapping[AccountType, frozenset[str]] = MappingProxyType(
    {
        account_type: frozenset(
            category
            for category, nature in _NATURE_BY_CATEGORY.items()
            if ACCOUNT_TYPE_BY_NATURE[nature] is account_type
        )
        for account_type in _PROFIT_AND_LOSS
    }
)


def category_nature(category: str | None, account_type: AccountType) -> AccountNature | None:
    """The nature of a line of ``category`` on an account of ``account_type``.

    ``None`` for a balance-sheet account, for a line without a category of the table, and for a category whose
    account type is another one.
    """
    nature = _NATURE_BY_CATEGORY.get(category or "")
    return nature if nature is not None and ACCOUNT_TYPE_BY_NATURE[nature] is account_type else None


__all__ = ["PLACING_CATEGORIES", "category_nature"]
