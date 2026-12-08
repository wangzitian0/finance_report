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
from src.ledger.extension.read_ports import (
    account_name_scalar_subquery,
    active_asset_account_ids_subquery,
    cash_custody_account_ids_subquery,
    find_account_id_by_name,
    get_account_by_id,
    get_journal_entry_by_id,
    get_journal_line_and_entry_by_line_id,
    get_owned_account_or_none,
    get_owned_journal_entry_view,
    has_posted_entries_for_source_ids_query,
    latest_income_expense_entry_date_before,
    list_account_names_by_ids,
    list_accounts_by_ids,
    list_active_account_movement_lines_between,
    list_active_custody_accounts,
    list_active_gap_plug_lines_for_account,
    list_active_statement_journal_entry_ids,
    list_custody_accounts,
    list_dividend_income_lines,
    list_journal_entries_by_source_id,
    list_legacy_unproven_statement_source_ids,
    list_non_void_anchored_source_ids,
    list_non_void_source_ids,
    owned_account_ids_subquery,
    posted_journal_entry_ids_subquery,
)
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
    "account_name_scalar_subquery",
    "account_service",
    "active_asset_account_ids_subquery",
    "calculate_unrealized_fx_gains",
    "cash_custody_account_ids_subquery",
    "create_transfer_in_entry",
    "create_transfer_out_entry",
    "find_account_id_by_name",
    "find_processing_account",
    "find_transfer_pairs",
    "get_account_by_id",
    "get_journal_entry_by_id",
    "get_journal_line_and_entry_by_line_id",
    "get_opening_balance_readiness",
    "get_or_create_processing_account",
    "get_owned_account_or_none",
    "get_owned_journal_entry_view",
    "get_processing_balance",
    "get_unpaired_transfers",
    "has_posted_entries_for_source_ids_query",
    "latest_income_expense_entry_date_before",
    "list_account_names_by_ids",
    "list_accounts_by_ids",
    "list_active_account_movement_lines_between",
    "list_active_custody_accounts",
    "list_active_gap_plug_lines_for_account",
    "list_active_statement_journal_entry_ids",
    "list_custody_accounts",
    "list_dividend_income_lines",
    "list_journal_entries_by_source_id",
    "list_legacy_unproven_statement_source_ids",
    "list_non_void_anchored_source_ids",
    "list_non_void_source_ids",
    "list_processing_transfer_legs",
    "owned_account_ids_subquery",
    "post_entry",
    "post_fx_transfer_entries",
    "posted_journal_entry_ids_subquery",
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
