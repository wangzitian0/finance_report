"""``ledger.base`` — the pure double-entry core (types, vocabulary + validators).

No I/O and no concrete cross-package wiring: it never imports this package's own
``extension`` / ``data`` layers, has zero ORM or configuration dependencies, and reaches other
packages only through their published pure value interfaces (``src.audit.money``).
"""

from __future__ import annotations

from src.ledger.base.contribution import JournalLineContribution, ResolvedJournalContribution
from src.ledger.base.decision_anchor import DecisionAnchor, DecisionAnchorError, journal_command_target
from src.ledger.base.memo import fit_journal_memo
from src.ledger.base.opening import OpeningPosition
from src.ledger.base.read_models import (
    AccountLike,
    AccountView,
    AssetJournalLegView,
    DividendJournalLineView,
    JournalEntryLike,
    JournalEntryView,
    JournalLineEntryPairView,
    JournalLineLike,
    JournalLineView,
)
from src.ledger.base.processing import (
    PROCESSING_ACCOUNT_CODE,
    ProcessingAccount,
    ProcessingCurrencyConflictError,
    TransferAccountCurrencyMismatchError,
    TransferPair,
)
from src.ledger.base.types import (
    AccountBase,
    AccountCreate,
    AccountUpdate,
    CodeStr,
    DegenerateEntryError,
    DescStr,
    Entry,
    LedgerError,
    Leg,
    NameStr,
    UnbalancedEntryError,
)
from src.ledger.base.validators import (
    MAX_JOURNAL_LINE_AMOUNT,
    MAX_JOURNAL_LINE_FX_RATE,
    AccountingError,
    JournalEntryPostingProtocol,
    JournalLinePostingProtocol,
    ValidationError,
    validate_fx_rates,
    validate_journal_balance,
    validate_journal_line_amount,
    validate_journal_line_fx_rate,
    validate_journal_line_tags,
    validate_journal_posting_invariants,
)
from src.ledger.base.vocabulary import (
    DEFAULT_BALANCE_SHEET_PREFIX_CODES,
    DEFAULT_BASE_CURRENCY,
    INVESTMENTS_ACCOUNT_CODE,
    LOANS_PAYABLE_ACCOUNT_CODE,
    REALIZED_FX_GAIN_CODE,
    REALIZED_FX_LOSS_CODE,
    AccountSubtype,
    AccountType,
    Direction,
    JournalEntryAuthorityState,
    JournalEntryStatus,
    derive_account_subtype,
    general_account_name,
)

__all__ = [
    "DEFAULT_BALANCE_SHEET_PREFIX_CODES",
    "DEFAULT_BASE_CURRENCY",
    "INVESTMENTS_ACCOUNT_CODE",
    "LOANS_PAYABLE_ACCOUNT_CODE",
    "REALIZED_FX_GAIN_CODE",
    "REALIZED_FX_LOSS_CODE",
    "AccountBase",
    "AccountCreate",
    "AccountLike",
    "AccountSubtype",
    "AccountType",
    "AccountUpdate",
    "AccountView",
    "AccountingError",
    "AssetJournalLegView",
    "CodeStr",
    "DescStr",
    "DecisionAnchor",
    "DecisionAnchorError",
    "DegenerateEntryError",
    "Direction",
    "DividendJournalLineView",
    "Entry",
    "JournalEntryAuthorityState",
    "JournalEntryLike",
    "JournalEntryPostingProtocol",
    "JournalEntryStatus",
    "JournalEntryView",
    "JournalLineContribution",
    "JournalLineEntryPairView",
    "JournalLineLike",
    "JournalLinePostingProtocol",
    "JournalLineView",
    "LedgerError",
    "Leg",
    "MAX_JOURNAL_LINE_AMOUNT",
    "MAX_JOURNAL_LINE_FX_RATE",
    "NameStr",
    "OpeningPosition",
    "PROCESSING_ACCOUNT_CODE",
    "ProcessingAccount",
    "ProcessingCurrencyConflictError",
    "ResolvedJournalContribution",
    "TransferAccountCurrencyMismatchError",
    "TransferPair",
    "UnbalancedEntryError",
    "ValidationError",
    "derive_account_subtype",
    "fit_journal_memo",
    "general_account_name",
    "journal_command_target",
    "validate_fx_rates",
    "validate_journal_balance",
    "validate_journal_line_amount",
    "validate_journal_line_fx_rate",
    "validate_journal_line_tags",
    "validate_journal_posting_invariants",
]
