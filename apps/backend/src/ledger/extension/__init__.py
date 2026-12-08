"""``ledger.extension`` — impure edges: anchored commands + private SQL persistence.

Depends on ``src.database``-backed ORM models and an ``AsyncSession``. This is
where the package reaches I/O and persistence. ``post_entry`` is the typed posting
verb; all new financial facts enter through the decision-anchored command boundary.
"""

from __future__ import annotations

from src.ledger.extension import account_service
from src.ledger.extension.account_service import AccountNotFoundError
from src.ledger.extension.accounting import (
    get_opening_balance_readiness,
    initialize_opening_positions,
)
from src.ledger.extension.anchored_posting import (
    AnchoredJournalCommand,
    BalancedPostingCommand,
    JournalCommandLine,
    current_anchored_journal_entries,
    ledger_trace_policy_registry,
    submit_anchored_journal_entries,
    submit_anchored_journal_entry,
    submit_balanced_posting_command,
    submit_manual_journal_entry,
    submit_system_journal_entry,
    validate_manual_journal_entry_for_post,
)
from src.ledger.extension.contribution import list_journal_contributions
from src.ledger.extension.currencies import used_currencies
from src.ledger.extension.fx_revaluation import RevaluationError, calculate_unrealized_fx_gains
from src.ledger.extension.opening_positions import has_opening_position_journal, list_opening_positions
from src.ledger.extension.post import post_entry
from src.ledger.extension.processing import (
    create_transfer_in_entry,
    create_transfer_out_entry,
    find_processing_account,
    find_transfer_pairs,
    get_or_create_processing_account,
    get_processing_balance,
    get_unpaired_transfers,
    list_processing_transfer_legs,
    post_fx_transfer_entries,
)
from src.ledger.extension.repository import (
    active_journal_entry_filter,
    delete_draft_journal_entry,
    get_owned_journal_entry,
    list_journal_entries_page,
    mark_journal_entry_reconciled,
    post_journal_entry,
    validate_line_account_ownership,
    void_journal_entry,
)

__all__ = [
    "active_journal_entry_filter",
    "delete_draft_journal_entry",
    "get_owned_journal_entry",
    "has_opening_position_journal",
    "list_opening_positions",
    "mark_journal_entry_reconciled",
    "AccountNotFoundError",
    "AnchoredJournalCommand",
    "BalancedPostingCommand",
    "JournalCommandLine",
    "current_anchored_journal_entries",
    "ledger_trace_policy_registry",
    "list_journal_contributions",
    "list_journal_entries_page",
    "RevaluationError",
    "account_service",
    "calculate_unrealized_fx_gains",
    "create_transfer_in_entry",
    "create_transfer_out_entry",
    "find_processing_account",
    "find_transfer_pairs",
    "get_opening_balance_readiness",
    "get_or_create_processing_account",
    "get_processing_balance",
    "get_unpaired_transfers",
    "list_processing_transfer_legs",
    "post_entry",
    "post_fx_transfer_entries",
    "submit_anchored_journal_entries",
    "submit_anchored_journal_entry",
    "submit_balanced_posting_command",
    "submit_manual_journal_entry",
    "submit_system_journal_entry",
    "validate_manual_journal_entry_for_post",
    "post_journal_entry",
    "initialize_opening_positions",
    "used_currencies",
    "validate_line_account_ownership",
    "void_journal_entry",
]
