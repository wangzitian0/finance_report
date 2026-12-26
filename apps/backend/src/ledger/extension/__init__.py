"""``ledger.extension`` — impure edges: commands + private SQL persistence.

Depends on ``src.database``-backed ORM models and an ``AsyncSession``. This is
where the package reaches I/O and persistence. ``post_entry`` is the typed posting
verb.
"""

from __future__ import annotations

from src.ledger.extension import account_service
from src.ledger.extension.account_service import AccountNotFoundError
from src.ledger.extension.accounting import (
    initialize_opening_positions,
)
from src.ledger.extension.posting import submit_manual_journal_entry, submit_system_journal_entry
from src.ledger.extension.contribution import list_journal_contributions
from src.ledger.extension.currencies import used_currencies
from src.ledger.extension.fx_revaluation import RevaluationError, calculate_unrealized_fx_gains
from src.ledger.extension.nature_suggestion import NatureSuggestionOutcome, suggest_natures_with_model
from src.ledger.extension.derived_entries import (
    DerivedEntry,
    DerivedLine,
    HandLine,
    lines_by_hand,
    replace_derived_entries,
)
from src.ledger.extension.opening_positions import has_opening_position_journal, list_opening_positions
from src.ledger.extension.post import post_entry
from src.ledger.extension.read_ports import (
    account_name_scalar_subquery,
    active_asset_account_ids_subquery,
    cash_custody_account_ids_subquery,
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
    list_active_gap_plug_lines_for_account,
    CHAIN_RETIRED_VOID_REASON,
    CHAIN_SUPERSEDED_VOID_REASON,
    OPENING_SUPERSEDED_VOID_REASON,
    list_gap_plug_lines_voided_by_a_person,
    opening_balance_voided_by_a_person,
    list_active_statement_journal_entry_ids,
    list_custody_accounts,
    list_dividend_income_lines,
    list_journal_entries_by_source_id,
    rows_to_confirm,
    list_non_void_source_ids,
    owned_account_ids_subquery,
)
from src.ledger.base.vocabulary import NAMED_BY_TAG, TO_CONFIRM_TAG
from src.ledger.extension.processing import get_or_create_processing_account
from src.ledger.extension.reporting_reads import (
    aggregate_account_balances_sql,
    aggregate_category_breakdown_buckets,
    aggregate_net_income_buckets,
    aggregate_net_worth_ledger_buckets,
    build_cash_event_rows_statement,
    count_distinct_account_currencies,
    count_posted_journal_entries,
    distinct_active_ledger_currencies,
    has_unbacked_asset_cash_lines,
    latest_active_journal_entry_date,
    list_account_lineage_lines,
    list_account_source_types,
    list_active_ledger_lines_with_accounts,
    list_active_ledger_lines_with_accounts_and_entries,
    list_cash_eligible_asset_account_ids,
    list_cash_event_rows,
    list_foreign_currency_translation_lines,
    list_unclassified_accounts_that_move_money,
    list_unclassified_accounts_with_activity,
    list_user_accounts,
)
from src.ledger.extension.repository import (
    active_journal_entry_filter,
    delete_draft_journal_entry,
    get_owned_journal_entry,
    list_journal_entries_page,
    post_journal_entry,
    validate_line_account_ownership,
    void_journal_entries,
    void_journal_entry,
)

__all__ = [
    "DerivedEntry",
    "DerivedLine",
    "HandLine",
    "lines_by_hand",
    "replace_derived_entries",
    "NatureSuggestionOutcome",
    "suggest_natures_with_model",
    "aggregate_account_balances_sql",
    "aggregate_category_breakdown_buckets",
    "aggregate_net_income_buckets",
    "aggregate_net_worth_ledger_buckets",
    "active_journal_entry_filter",
    "build_cash_event_rows_statement",
    "count_distinct_account_currencies",
    "count_posted_journal_entries",
    "delete_draft_journal_entry",
    "distinct_active_ledger_currencies",
    "get_owned_journal_entry",
    "has_opening_position_journal",
    "has_unbacked_asset_cash_lines",
    "latest_active_journal_entry_date",
    "list_account_lineage_lines",
    "list_account_source_types",
    "list_active_ledger_lines_with_accounts",
    "list_active_ledger_lines_with_accounts_and_entries",
    "list_cash_eligible_asset_account_ids",
    "list_cash_event_rows",
    "list_foreign_currency_translation_lines",
    "list_opening_positions",
    "list_unclassified_accounts_that_move_money",
    "list_unclassified_accounts_with_activity",
    "list_user_accounts",
    "AccountNotFoundError",
    "list_journal_contributions",
    "list_journal_entries_page",
    "RevaluationError",
    "account_name_scalar_subquery",
    "account_service",
    "active_asset_account_ids_subquery",
    "calculate_unrealized_fx_gains",
    "cash_custody_account_ids_subquery",
    "get_account_by_id",
    "get_journal_entry_by_id",
    "get_journal_line_and_entry_by_line_id",
    "get_or_create_processing_account",
    "get_owned_account_or_none",
    "get_owned_journal_entry_view",
    "has_posted_entries_for_source_ids_query",
    "latest_income_expense_entry_date_before",
    "list_account_names_by_ids",
    "list_accounts_by_ids",
    "list_active_account_movement_lines_between",
    "list_active_gap_plug_lines_for_account",
    "CHAIN_RETIRED_VOID_REASON",
    "CHAIN_SUPERSEDED_VOID_REASON",
    "OPENING_SUPERSEDED_VOID_REASON",
    "list_gap_plug_lines_voided_by_a_person",
    "opening_balance_voided_by_a_person",
    "list_active_statement_journal_entry_ids",
    "list_custody_accounts",
    "list_dividend_income_lines",
    "list_journal_entries_by_source_id",
    "rows_to_confirm",
    "list_non_void_source_ids",
    "owned_account_ids_subquery",
    "NAMED_BY_TAG",
    "TO_CONFIRM_TAG",
    "post_entry",
    "submit_manual_journal_entry",
    "submit_system_journal_entry",
    "post_journal_entry",
    "initialize_opening_positions",
    "used_currencies",
    "validate_line_account_ownership",
    "void_journal_entries",
    "void_journal_entry",
]
