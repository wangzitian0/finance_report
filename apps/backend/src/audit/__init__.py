"""``src.audit`` — the number-governor's published package surface.

Re-exports the Shared-Kernel value objects documented in
``common/audit/readme.md``. Domain-specific errors and
wire helpers mostly stay under their submodules because names collide; only the
collision-free cross-package interface is published here (#1421, #1610).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.audit.digest import canonical_json_digest, text_digest
from src.audit.money import (
    Currency,
    CurrencyBalance,
    CurrencyBalances,
    ExchangeRate,
    Money,
)
from src.audit.money.adopt import balance_check
from src.audit.money.convert import convert
from src.audit.money.currency import normalize_currency_code
from src.audit.money.errors import InvalidCurrencyError, MoneyError
from src.audit.money.rounding import to_money
from src.audit.base.promotion import (
    STATEMENT_BALANCE_TOLERANCE,
    InvariantResult,
    PromotionDecision,
    PromotionVerdict,
)
from src.audit.extension.promotion import evaluate_promotion, tier_rank
from src.audit.quantity import Quantity, Unit
from src.audit.ratio import Ratio
from src.audit.unit_price import UNIT_PRICE_QUANTUM, UnitPrice

if TYPE_CHECKING:
    from src.audit.source_type_priority import (
        STATEMENT_SOURCE_TYPES,
        DataProvenance,
        JournalEntrySourceType,
        normalize_source_type,
    )

__all__ = [
    "CurrencyBalance",
    "CurrencyBalances",
    "Currency",
    "InvalidCurrencyError",
    "MoneyError",
    "balance_check",
    "convert",
    "normalize_currency_code",
    "to_money",
    "canonical_json_digest",
    "text_digest",
    "ExchangeRate",
    "Money",
    "STATEMENT_BALANCE_TOLERANCE",
    "STATEMENT_SOURCE_TYPES",
    "DataProvenance",
    "JournalEntrySourceType",
    "InvariantResult",
    "PromotionDecision",
    "PromotionVerdict",
    "evaluate_promotion",
    "tier_rank",
    "Quantity",
    "Ratio",
    "Unit",
    "UNIT_PRICE_QUANTUM",
    "UnitPrice",
    "normalize_source_type",
]


_SOURCE_TYPE_NAMES = {
    "STATEMENT_SOURCE_TYPES",
    "DataProvenance",
    "JournalEntrySourceType",
    "normalize_source_type",
}


def __getattr__(name: str):
    if name in _SOURCE_TYPE_NAMES:
        from src.audit import source_type_priority as _mod

        value = getattr(_mod, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module 'src.audit' has no attribute {name!r}")
