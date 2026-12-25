"""Stage 1 statement posting guards and auto-approval helpers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from itertools import combinations, count
import re
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.audit import (
    STATEMENT_BALANCE_TOLERANCE,
    STATEMENT_SOURCE_TYPES,
    JournalEntrySourceType,
    TraceEmitter,
)
from src.audit.money.currency import normalize_currency_code
from src.extraction.base.account_of_history import AnotherAccount
from src.extraction.base.disposition import DispositionMode
from src.extraction.base.shared_days import last_listing
from src.extraction.base.source_vocabulary import BankStatementStatus, Stage1Status
from src.extraction.base.types import (
    StatementIngestionConfigurationError,
    StatementPostingOutcome,
    StatementPostingStatus,
)
from src.extraction.base.validation import HIGH_CONFIDENCE_AUTO_APPROVE_THRESHOLD, READING_PROVEN
from src.extraction.extension.custody_binding import (
    custody_account_names,
    custody_account_type_for_statement,
    custody_account_type_of,
    find_bound_bank_custody_account,
    get_or_create_custody_account,
    is_bank_custody_source,
    resolve_bank_custody_account,
    statement_balance_to_ledger_amount,
)
from src.extraction.extension.review_queue import resolve_secondary_currency_custody_account
from src.extraction.extension.reviewed_statement_envelope import get_current_statement_extraction_result
from src.extraction.extension.read_ports import release_atomic_positions_for_statement
from src.extraction.extension.source_document_links import list_atomic_txn_source_document_ids_batch
from src.extraction.extension.statement_runs import ActiveRunExists, lock_statement_for_run
from src.extraction.extension.shared_days import (
    account_ids_with_statements,
    account_it_goes_on_with,
    listings_of,
    statements_that_disagree,
)
from src.extraction.extension.statement_validation import (
    BalanceChainValidationError,
    acquire_user_statement_approval_lock,
    approve_statement_with_transactions,
    resolve_statement_transactions,
)
from src.extraction.extension.transaction_membership import effective_statement_transaction_filter
from src.extraction.extension.uploaded_document_reads import resolve_uploaded_document
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.layer2 import AtomicTransaction
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import (
    CHAIN_RETIRED_VOID_REASON,
    CHAIN_SUPERSEDED_VOID_REASON,
    NON_CASH_ASSET_CODES,
    OpeningPosition,
    AccountLike,
    AccountType,
    Direction,
    JournalLineEntryPairView,
    JournalLineLike,
    ValidationError,
    account_service,
    fit_journal_memo,
    get_account_by_id,
    get_journal_entry_by_id,
    get_owned_account_or_none,
    initialize_opening_positions,
    list_active_account_movement_lines_between,
    list_active_gap_plug_lines_for_account,
    list_gap_plug_lines_voided_by_a_person,
    opening_balance_voided_by_a_person,
    list_active_statement_journal_entry_ids,
    list_legacy_unproven_statement_source_ids,
    list_non_void_anchored_source_ids,
    list_opening_positions,
    list_user_accounts,
    submit_system_journal_entry,
    void_journal_entry,
    void_linked_fx_settlement_entries,
)
from src.observability import get_logger
from src.platform import ConflictError, ValidationFailedError, require_base_currency
from src.pricing import ExchangeRateLookup

logger = get_logger(__name__)

TransferExclusionsProvider = Callable[[AsyncSession, Sequence[UUID]], Awaitable[set[UUID]]]
TraceEmitterFactory = Callable[[AsyncSession], TraceEmitter]
NamedTransferPoster = Callable[[AsyncSession, UUID, Sequence[AtomicTransaction]], Awaitable[int]]
ReconciliationRelease = Callable[[AsyncSession, UUID, Sequence[UUID], str], Awaitable[int]]
PositionRelease = Callable[[AsyncSession, UUID, Sequence[tuple[str, str | None]]], Awaitable[int]]
BaseCurrencyResolver = Callable[[AsyncSession, UUID], Awaitable[str]]
DispositionOrchestrator = Callable[..., Awaitable[StatementPostingOutcome]]
AccountSettler = Callable[[AsyncSession, UUID, UUID | None], Awaitable[None]]
TransferSettler = Callable[[AsyncSession, UUID, str], Awaitable[set[UUID]]]

ECONOMIC_REVIEW_NOTICE = "Economic review required:"
_WHICH_ACCOUNT = (
    "The file does not state its account number, and it may be of more than one of your {} accounts. "
    "Choose the account before posting."
)


@dataclass(frozen=True, slots=True, kw_only=True)
class StatementPostingDependencies:
    """Cross-domain ports wired by composition to hand off approved statement facts."""

    transfer_exclusions: TransferExclusionsProvider
    void_released_txn_ids: TransferExclusionsProvider
    fx_rate_provider: ExchangeRateLookup
    fx_rate_error: type[Exception]
    trace_emitter_factory: TraceEmitterFactory
    disposition_mode: DispositionMode
    post_named_transfers: NamedTransferPoster | None = None
    release_reconciliation: ReconciliationRelease | None = None
    release_positions: PositionRelease | None = None
    base_currency_resolver: BaseCurrencyResolver | None = None
    disposition_orchestrator: DispositionOrchestrator | None = None
    settle_transfers: TransferSettler | None = None
    # Makes the entries follow from all rows. With it, nothing here posts, joins or settles.
    rebuild_book: Callable[[AsyncSession, UUID], Awaitable[None]] | None = None
    ask_payers: Callable[[async_sessionmaker[AsyncSession], UUID], Awaitable[tuple[bool, Mapping[str, int]]]] | None = (
        None
    )
    # Says which own account a file without an account number is of, from all files together.
    settle_accounts: AccountSettler | None = None

    def __post_init__(self) -> None:
        for name in (
            "transfer_exclusions",
            "void_released_txn_ids",
            "fx_rate_provider",
            "fx_rate_error",
            "trace_emitter_factory",
            "disposition_mode",
        ):
            if getattr(self, name) is None:
                raise StatementIngestionConfigurationError(f"Missing statement posting dependency: {name}")
        if not isinstance(self.disposition_mode, DispositionMode):
            raise StatementIngestionConfigurationError("Statement disposition mode must be explicit")


def is_high_confidence_auto_approve_candidate(statement: StatementSummary) -> bool:
    """True when parse marked the statement as an auto-approve candidate before any entry exists."""
    proven_without_account = (
        statement.status == BankStatementStatus.PARSED
        and statement.account_id is None
        and (statement.extraction_metadata or {}).get(READING_PROVEN) is True
    )
    return (
        (statement.status == BankStatementStatus.APPROVED or proven_without_account)
        and statement.balance_validated is True
        and statement.confidence_score is not None
        and statement.confidence_score >= HIGH_CONFIDENCE_AUTO_APPROVE_THRESHOLD
    )


def clear_statement_economic_review_notice(statement: StatementSummary) -> None:
    """Clear any economic-review validation notice previously written on ``statement``."""
    if statement.validation_error and statement.validation_error.startswith(ECONOMIC_REVIEW_NOTICE):
        statement.validation_error = None


def _clear_economic_review_notice(statement: StatementSummary) -> None:
    clear_statement_economic_review_notice(statement)


async def mark_statement_economic_review_required(
    db: AsyncSession,
    statement: StatementSummary,
    review_reasons: Sequence[str],
) -> tuple[str, ...]:
    """Return a statement to pending Stage 1 review with normalized economic-review reasons."""
    normalized = tuple(sorted(set(review_reasons)))
    statement.status = BankStatementStatus.PARSED
    statement.stage1_status = Stage1Status.PENDING_REVIEW
    statement.validation_error = f"{ECONOMIC_REVIEW_NOTICE} {', '.join(normalized)}"[:500]
    await db.flush()
    return normalized


async def assign_statement_account(
    db: AsyncSession, statement: StatementSummary, account_id: UUID, *, by_person: bool
) -> None:
    """Assign ``account_id`` onto ``statement`` and flush within the caller's transaction."""
    statement.account_id = account_id
    statement.account_by_person = by_person
    await db.flush()


async def create_uploading_statement(
    db: AsyncSession,
    *,
    statement_id: UUID,
    user_id: UUID,
    account_id: UUID | None,
    file_hash: str,
    institution: str | None,
) -> StatementSummary:
    """Create and flush a new uploading ``StatementSummary`` aggregate in ``PARSING`` state."""
    statement = StatementSummary(
        id=statement_id,
        user_id=user_id,
        account_id=account_id,
        account_by_person=account_id is not None,
        file_hash=file_hash,
        institution=institution or "Pending Detection",
        status=BankStatementStatus.PARSING,
    )
    db.add(statement)
    await db.flush()
    return statement


async def posted_entry_txn_ids(db: AsyncSession, user_id: UUID, txn_ids: Sequence[UUID]) -> set[UUID]:
    anchored_ids = await list_non_void_anchored_source_ids(
        db,
        user_id=user_id,
        target_kind="journal_command",
        target_ids=[f"statement-transaction:{txn_id}" for txn_id in txn_ids],
    )
    wanted = set(txn_ids)
    return {source_id for source_id in anchored_ids if source_id in wanted}


async def legacy_entry_txn_ids(db: AsyncSession, user_id: UUID, txn_ids: Sequence[UUID]) -> set[UUID]:
    """The rows of a non-void entry that has no anchor of its own (the legacy kind)."""
    return set(
        await list_legacy_unproven_statement_source_ids(
            db,
            user_id=user_id,
            source_types=STATEMENT_SOURCE_TYPES,
            source_ids=txn_ids,
        )
    )


async def ledger_covered_txn_ids(
    db: AsyncSession, user_id: UUID, txn_ids: Sequence[UUID], dependencies: StatementPostingDependencies
) -> set[UUID]:
    """The rows that the ledger covers: an anchored entry, a legacy entry, or an accepted transfer match.

    The posting skips these rows, so no run writes an answer for them (#2994).
    """
    anchored = await posted_entry_txn_ids(db, user_id, txn_ids)
    return (
        anchored
        | await legacy_entry_txn_ids(db, user_id, txn_ids)
        | await dependencies.transfer_exclusions(db, txn_ids)
    )


async def resolve_statement_base_currency(
    db: AsyncSession,
    user_id: UUID,
    *,
    base_currency: str | None = None,
    dependencies: StatementPostingDependencies | None = None,
) -> str:
    """Resolve effective base currency via explicit input or injected boundary port."""
    if base_currency is not None:
        return require_base_currency(base_currency)
    if (resolver := getattr(dependencies, "base_currency_resolver", None)) is not None:
        return require_base_currency(await resolver(db, user_id))
    raise ValueError("base_currency or StatementPostingDependencies.base_currency_resolver is required")


async def settle_transfers_after_change(
    db: AsyncSession,
    user_id: UUID,
    *,
    dependencies: StatementPostingDependencies | None,
    base_currency: str | None = None,
) -> None:
    """A statement came into the books or left them, so the other side of any transfer may have changed."""
    if dependencies is not None and dependencies.rebuild_book is not None:
        return await dependencies.rebuild_book(db, user_id)
    if dependencies is not None and dependencies.settle_transfers is not None:
        base = await resolve_statement_base_currency(
            db, user_id, base_currency=base_currency, dependencies=dependencies
        )
        for account_id in sorted(await dependencies.settle_transfers(db, user_id, base)):
            # Its statements were joined before the settlement moved money on it.
            await reconcile_account_statement_chain(
                db, user_id, account_id, dependencies=dependencies, base_currency=base
            )


async def auto_create_posted_entries_for_statement(
    db: AsyncSession,
    statement: StatementSummary,
    user_id: UUID,
    *,
    dependencies: StatementPostingDependencies,
    transactions: list[AtomicTransaction] | None = None,
    preloaded_bank_account: AccountLike | None = None,
    base_currency: str | None = None,
) -> StatementPostingOutcome:
    """Delegate the economic disposition of an approved statement to the composed orchestrator."""
    if dependencies.rebuild_book is not None:
        return StatementPostingOutcome(status=StatementPostingStatus.POSTED, created_count=0)
    if transactions is None:
        transactions = await resolve_statement_transactions(db, statement)
    if not transactions:
        _clear_economic_review_notice(statement)
        return StatementPostingOutcome(status=StatementPostingStatus.POSTED, created_count=0)

    resolved_base_currency = await resolve_statement_base_currency(
        db, user_id, base_currency=base_currency, dependencies=dependencies
    )
    if dependencies.disposition_orchestrator is None:
        raise StatementIngestionConfigurationError("Missing statement disposition_orchestrator dependency")
    return await dependencies.disposition_orchestrator(
        db,
        statement=statement,
        user_id=user_id,
        disposition_mode=dependencies.disposition_mode,
        trace_emitter=dependencies.trace_emitter_factory(db),
        transactions=transactions,
        preloaded_bank_account=preloaded_bank_account,
        base_currency=resolved_base_currency,
        transfer_exclusions=dependencies.transfer_exclusions,
        post_named_transfers=dependencies.post_named_transfers,
        fx_rate_provider=dependencies.fx_rate_provider,
        fx_rate_error=dependencies.fx_rate_error,
    )


def _is_non_cash_securities_account(account: AccountLike | None) -> bool:
    if account is None:
        return False
    code = (getattr(account, "code", None) or "").strip().upper()
    return code in NON_CASH_ASSET_CODES


async def resolve_statement_posting_account(
    db: AsyncSession, statement: StatementSummary, user_id: UUID
) -> AccountLike:
    currency = normalize_currency_code(statement.currency or "")
    if not currency:
        raise ValidationFailedError(
            "Statement currency required before posting. Confirm the source currency before posting.",
            error_id="missing_statement_currency",
        )

    existing_account = (
        await get_owned_account_or_none(db, user_id=user_id, account_id=statement.account_id)
        if statement.account_id
        else None
    )
    if statement.account_id and existing_account is None:
        raise ValidationFailedError("Statement account mapping is invalid. Confirm the target account before posting.")
    non_securities_account_id = None if _is_non_cash_securities_account(existing_account) else statement.account_id

    source = await get_current_statement_extraction_result(
        db, user_id=user_id, statement_id=statement.id, statement=statement
    )
    document = (
        await db.get(UploadedDocument, statement.uploaded_document_id) if statement.uploaded_document_id else None
    )
    if (
        is_bank_custody_source(source, document)
        and not _is_non_cash_securities_account(existing_account)
        and statement.institution
        and statement.account_last4
    ):
        resolved_account = await resolve_bank_custody_account(
            db,
            user_id=user_id,
            institution=statement.institution,
            account_last4=statement.account_last4,
            currency=currency,
            account_id=non_securities_account_id,
            create_if_missing=False,
        )
        statement.account_id = resolved_account.id
        await db.flush()
        return resolved_account

    if _is_non_cash_securities_account(existing_account) and statement.institution:
        inst = statement.institution.strip()
        last4 = (statement.account_last4 or "").strip()
        cash_account: AccountLike | None = None
        if last4:
            cash_account = await find_bound_bank_custody_account(
                db,
                user_id=user_id,
                institution=inst,
                account_last4=last4,
                currency=currency,
            )
        if cash_account is None:
            target_names = custody_account_names(inst, last4) if last4 else (f"{inst} Cash",)
            matching_accounts = [
                acct
                for acct in await list_user_accounts(db, user_id, account_types=(AccountType.ASSET,))
                if acct.name in target_names
                and acct.is_active
                and acct.currency == currency
                and not _is_non_cash_securities_account(acct)
            ]
            if len(matching_accounts) == 1:
                cash_account = matching_accounts[0]
        if (
            cash_account is not None
            and cash_account.is_active
            and cash_account.currency == currency
            and not _is_non_cash_securities_account(cash_account)
        ):
            statement.account_id = cash_account.id
            await db.flush()
            return cash_account

    if existing_account is not None and not _is_non_cash_securities_account(existing_account):
        if existing_account.type not in (AccountType.ASSET, AccountType.LIABILITY) or not existing_account.is_active:
            raise ValidationFailedError(
                "Statement account mapping must reference an active asset or liability account. "
                "Confirm the target account before posting."
            )
        if existing_account.currency != currency:
            raise ValidationFailedError(
                "Statement account mapping must match the statement currency. "
                "Confirm the target account before posting."
            )
        return existing_account

    if not (statement.institution or "").strip() or not (statement.account_last4 or "").strip():
        raise ValidationFailedError(
            "Account mapping required before posting. Confirm the statement account because institution, "
            "account_last4, or currency metadata is missing.",
            error_id="custody_account_required",
        )
    raise ValidationFailedError(
        "Account mapping required before posting. Confirm the statement custody identity.",
        error_id="custody_account_required",
    )


async def create_statement_account_from_confirmation(
    db: AsyncSession, statement: StatementSummary, user_id: UUID, *, settle_accounts: AccountSettler | None = None
) -> AccountLike:
    """Resolve or auto-create the statement custody/asset account upon user confirmation."""
    document = await resolve_uploaded_document(db, statement, user_id)
    source_filename = document.original_filename if document else statement.file_hash
    custody_account_type = await custody_account_type_of(db, statement, filename=source_filename)
    existing_account = (
        await get_owned_account_or_none(db, user_id=user_id, account_id=statement.account_id)
        if statement.account_id
        else None
    )
    if statement.account_id and existing_account is None:
        raise ValidationFailedError("Statement account mapping is invalid. Confirm the target account before posting.")
    is_securities_account = _is_non_cash_securities_account(existing_account)
    non_securities_account_id = None if is_securities_account else statement.account_id

    if statement.institution and statement.account_last4 and statement.currency:
        if is_securities_account:
            bound_cash = await find_bound_bank_custody_account(
                db,
                user_id=user_id,
                institution=statement.institution,
                account_last4=statement.account_last4,
                currency=statement.currency,
            )
            if bound_cash is not None and not _is_non_cash_securities_account(bound_cash):
                statement.account_id = bound_cash.id
                await db.flush()
                return bound_cash
        else:
            source = await get_current_statement_extraction_result(
                db, user_id=user_id, statement_id=statement.id, statement=statement
            )
            if is_bank_custody_source(source, document):
                resolved = await resolve_bank_custody_account(
                    db,
                    user_id=user_id,
                    institution=statement.institution,
                    account_last4=statement.account_last4,
                    currency=statement.currency,
                    account_id=non_securities_account_id,
                    account_type=custody_account_type,
                )
                statement.account_id = resolved.id
                await db.flush()
                return resolved
    if existing_account is not None and not is_securities_account:
        return existing_account

    currency = (statement.currency or "").strip().upper()
    if not currency:
        raise ValidationFailedError(
            "Statement currency required before creating an account. Confirm the source currency first.",
            error_id="missing_statement_currency",
        )
    institution = (statement.institution or "").strip()
    if not institution:
        # The creation of an account commits at once. No account gets an invented name (#3167).
        raise ValidationFailedError(
            "Statement institution required before creating an account. Confirm the institution of the statement first.",
            error_id="custody_account_required",
        )
    if is_securities_account and not statement.account_last4:
        institution = f"{institution} Cash"
    elif not statement.account_last4 and settle_accounts is not None:
        await settle_accounts(db, user_id, statement.id)
        settled = await get_owned_account_or_none(db, user_id=user_id, account_id=statement.account_id)
        if settled is None:
            raise ValidationFailedError(_WHICH_ACCOUNT.format(institution), error_id="custody_account_required")
        return settled
    elif not statement.account_last4:
        found, institution = await _account_without_a_number(db, statement, user_id, institution, custody_account_type)
        if found is not None:
            statement.account_id = found.id
            await db.flush()
            return found

    created = await get_or_create_custody_account(
        db,
        user_id=user_id,
        institution=institution,
        account_last4=statement.account_last4,
        currency=currency,
        account_type=custody_account_type,
        description=f"Created from confirmed statement import {source_filename}",
    )
    statement.account_id = created.id
    await db.flush()
    return created


async def _account_without_a_number(
    db: AsyncSession, statement: StatementSummary, user_id: UUID, institution: str, account_type: AccountType
) -> tuple[AccountLike | None, str]:
    """The account that the statement is of, or the name for a new account of the institution.

    Its history says which one it is. Without one, it is the account that a person made for this institution and that
    has no statement yet.
    """
    accounts = {
        account.id: account
        for account in await list_user_accounts(db, user_id, account_types=(account_type,))
        if account.is_active and not _is_non_cash_securities_account(account)
    }
    of_history = await account_it_goes_on_with(db, statement, accounts.keys())
    with_statements = await account_ids_with_statements(db, user_id, accounts)
    names_the_institution = re.compile(rf"(?<![A-Za-z0-9]){re.escape(institution)}(?![A-Za-z0-9])", re.IGNORECASE)
    ready = [
        account
        for account_id, account in accounts.items()
        if account_id not in with_statements
        and account.currency.upper() == (statement.currency or "").strip().upper()
        and names_the_institution.search(account.name)
    ]
    if of_history in (None, AnotherAccount.NEW) and len(ready) == 1:
        return ready[0], institution
    if of_history is AnotherAccount.NOT_KNOWN or (of_history in (None, AnotherAccount.NEW) and ready):
        raise ValidationFailedError(_WHICH_ACCOUNT.format(institution), error_id="custody_account_required")
    if of_history is AnotherAccount.NEW:
        taken = {accounts[account_id].name for account_id in with_statements}
        names = (institution if number == 1 else f"{institution} {number}" for number in count(1))
        return None, next(name for name in names if name not in taken)
    return (accounts[of_history] if of_history is not None else None), institution


async def validate_statement_period_unique(
    db: AsyncSession, statement: StatementSummary, user_id: UUID, account_id: UUID
) -> None:
    if statement.period_start is None or statement.period_end is None:
        raise ValidationFailedError(
            "Statement period required before posting. Confirm the source date range before posting."
        )
    if statement.period_start > statement.period_end:
        raise ValidationFailedError("Statement period is invalid. Confirm the source date range before posting.")

    currency = normalize_currency_code(statement.currency or "")
    if not currency:
        raise ValidationFailedError(
            "Statement currency required before posting. Confirm the source currency before posting.",
            error_id="missing_statement_currency",
        )

    overlapping = (
        await db.execute(
            select(StatementSummary.id)
            .where(
                StatementSummary.user_id == user_id,
                StatementSummary.id != statement.id,
                StatementSummary.account_id == account_id,
                StatementSummary.status == BankStatementStatus.APPROVED,
                func.upper(StatementSummary.currency) == currency,
                StatementSummary.period_start.is_not(None),
                StatementSummary.period_end.is_not(None),
                StatementSummary.period_start <= statement.period_end,
                StatementSummary.period_end >= statement.period_start,
            )
            .order_by(StatementSummary.period_start, StatementSummary.id)
        )
    ).scalars()
    others = overlapping.all()
    if others and await statements_that_disagree(db, user_id, statement.id, others):
        raise ValidationFailedError(
            "Statement period overlaps an approved statement for this account and currency, and the two do not "
            "show the same rows and balances for those days. Resolve the duplicate source date range before posting."
        )


def _signed_line_amount(line: JournalLineLike, *, debit_normal: bool) -> Decimal:
    return line.amount if (line.direction == Direction.DEBIT) == debit_normal else -line.amount


async def _rows_kept_by_other_statements(
    db: AsyncSession,
    statement: StatementSummary,
    user_id: UUID,
    transactions: Sequence[AtomicTransaction],
    *,
    was_approved: bool,
) -> set[UUID]:
    doc_ids_by_txn = await list_atomic_txn_source_document_ids_batch(db, transactions)
    document_ids = {doc_id for ids in doc_ids_by_txn.values() for doc_id in ids}
    if not document_ids:
        return set()
    other_statement_ids = (
        await db.execute(
            select(StatementSummary.id).where(
                StatementSummary.user_id == user_id,
                StatementSummary.id != statement.id,
                StatementSummary.uploaded_document_id.in_(document_ids),
            )
        )
    ).scalars()
    row_ids = [txn.id for txn in transactions]
    kept: set[UUID] = set()
    for other_statement_id in other_statement_ids.all():
        members = await db.execute(
            select(AtomicTransaction.id).where(
                AtomicTransaction.id.in_(row_ids),
                effective_statement_transaction_filter(
                    user_id, other_statement_id, include_pending_stage1=not was_approved
                ),
            )
        )
        kept.update(members.scalars().all())
    return kept


async def statement_owned_transaction_ids(
    db: AsyncSession,
    statement: StatementSummary,
    user_id: UUID,
    *,
    was_approved: bool,
    tolerate_unresolved_rows: bool = False,
) -> list[UUID]:
    try:
        transactions = await resolve_statement_transactions(db, statement)
    except ValueError as exc:
        if not tolerate_unresolved_rows:
            raise
        logger.warning(
            "statement.release.skipped_unresolved_rows",
            statement_id=str(statement.id),
            error_type=type(exc).__name__,
        )
        return []
    if not transactions:
        return []
    kept = await _rows_kept_by_other_statements(db, statement, user_id, transactions, was_approved=was_approved)
    return [txn.id for txn in transactions if txn.id not in kept]


async def _void_reconciled_entry(
    db: AsyncSession, entry_id: UUID, *, user_id: UUID, base_currency: str, reason: str
) -> None:
    await void_journal_entry(
        db, entry_id, reason=reason, user_id=user_id, allow_reconciled=True, base_currency=base_currency
    )


async def _void_entries_of_transactions(
    db: AsyncSession,
    user_id: UUID,
    txn_ids: Sequence[UUID],
    *,
    reason: str,
    base_currency: str | None = None,
    dependencies: StatementPostingDependencies | None = None,
) -> int:
    if not txn_ids:
        return 0
    resolved_base_currency = await resolve_statement_base_currency(
        db, user_id, base_currency=base_currency, dependencies=dependencies
    )
    active_entry_ids = await list_active_statement_journal_entry_ids(
        db,
        user_id=user_id,
        source_ids=txn_ids,
        source_types=(*STATEMENT_SOURCE_TYPES, JournalEntrySourceType.SYSTEM),
    )
    for entry_id in active_entry_ids:
        await _void_reconciled_entry(db, entry_id, user_id=user_id, base_currency=resolved_base_currency, reason=reason)
    await void_linked_fx_settlement_entries(
        db,
        user_id=user_id,
        voided_entry_ids=active_entry_ids,
        reason=reason,
        base_currency=resolved_base_currency,
    )
    return len(active_entry_ids)


async def release_statement_ledger_effects(
    db: AsyncSession,
    statement: StatementSummary,
    user_id: UUID,
    *,
    was_approved: bool,
    reason: str,
    dependencies: StatementPostingDependencies | None,
    tolerate_unresolved_rows: bool = False,
    base_currency: str | None = None,
) -> int:
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"statement-release:{user_id}"}
    )
    affected_assets = await release_atomic_positions_for_statement(
        db,
        user_id=user_id,
        statement_id=statement.id,
        uploaded_document_id=statement.uploaded_document_id,
    )
    if affected_assets and dependencies is not None and dependencies.release_positions is not None:
        await dependencies.release_positions(db, user_id, affected_assets)
    owned = await statement_owned_transaction_ids(
        db, statement, user_id, was_approved=was_approved, tolerate_unresolved_rows=tolerate_unresolved_rows
    )
    if not owned:
        return 0
    if dependencies is not None and dependencies.release_reconciliation is not None:
        await dependencies.release_reconciliation(db, user_id, owned, reason)
    resolved_base = await resolve_statement_base_currency(
        db, user_id, base_currency=base_currency, dependencies=dependencies
    )
    return await _void_entries_of_transactions(
        db, user_id, owned, reason=reason, base_currency=resolved_base, dependencies=dependencies
    )


async def _active_gap_plug_entries_for_account(
    db: AsyncSession, user_id: UUID, account_id: UUID
) -> list[JournalLineEntryPairView]:
    return await list_active_gap_plug_lines_for_account(
        db,
        user_id=user_id,
        account_id=account_id,
        event_type=account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE,
    )


async def _is_statement_import_opening(db: AsyncSession, position: OpeningPosition) -> bool:
    """The statement chain derived this opening position. One that the user set is not."""
    if position.source_decision is not None:
        return True
    if position.journal_entry_id is None:
        return False
    entry = await get_journal_entry_by_id(db, position.journal_entry_id)
    return entry is not None and entry.memo == "Opening balance (statement import)"


def _gap_boundaries(s_prev: StatementSummary, s_next: StatementSummary) -> tuple[str, str]:
    """The period boundaries that name a cross-period gap, as the plug tags store them."""
    return (
        s_prev.period_end.isoformat() if s_prev.period_end else "",
        s_next.period_start.isoformat() if s_next.period_start else "",
    )


async def _non_plug_account_movement_between(
    db: AsyncSession,
    user_id: UUID,
    account: AccountLike,
    *,
    after_date: date,
    before_date: date,
    opening_entry_ids: set[UUID],
) -> Decimal:
    if before_date <= after_date + timedelta(days=1):
        return Decimal("0")
    rows = await list_active_account_movement_lines_between(
        db,
        user_id=user_id,
        account_id=account.id,
        after_date=after_date,
        before_date=before_date,
    )
    debit_normal = account.type in (AccountType.ASSET, AccountType.EXPENSE)
    return sum(
        (
            _signed_line_amount(pair.line, debit_normal=debit_normal)
            for pair in rows
            if pair.entry.id not in opening_entry_ids
            and pair.line.event_type != account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE
        ),
        Decimal("0"),
    )


async def _lookup_fx_rate(
    db: AsyncSession,
    *,
    currency: str,
    base_currency: str,
    as_of: date,
    dependencies: StatementPostingDependencies | None,
    error_message: str,
    require_provider: bool = False,
) -> Decimal:
    if dependencies is not None:
        try:
            return await dependencies.fx_rate_provider(db, currency, base_currency, as_of, lazy_load=True)
        except dependencies.fx_rate_error as exc:
            raise ValidationFailedError(error_message) from exc
    if require_provider:
        raise ValidationFailedError("FX rate provider required for statement opening balance")
    from src.pricing import PricingError, get_exchange_rate

    try:
        return await get_exchange_rate(db, currency, base_currency, as_of, lazy_load=True)
    except PricingError as exc:
        raise ValidationFailedError(error_message) from exc


def _project_statement_for_currency_account(
    statement: StatementSummary,
    *,
    account_id: UUID,
    currency: str,
    opening_amount: Decimal,
    closing_amount: Decimal | None,
    manual_opening_balance: Decimal | None = None,
) -> StatementSummary:
    return StatementSummary(
        id=statement.id,
        user_id=statement.user_id,
        account_id=account_id,
        institution=statement.institution,
        account_last4=statement.account_last4,
        currency=currency,
        period_start=statement.period_start,
        period_end=statement.period_end,
        opening_balance=opening_amount,
        closing_balance=closing_amount,
        manual_opening_balance=manual_opening_balance,
        status=statement.status,
        current_extraction_result_id=statement.current_extraction_result_id,
    )


async def _secondary_chain_statements_for_account(
    db: AsyncSession,
    *,
    user_id: UUID,
    account: AccountLike,
    statuses: tuple[BankStatementStatus, ...],
    period_start_filter: date | None = None,
) -> list[StatementSummary]:
    target_currency = normalize_currency_code(account.currency)
    period_predicate = (
        StatementSummary.period_start == period_start_filter
        if period_start_filter is not None
        else StatementSummary.period_start.is_not(None)
    )
    rows = (
        (
            await db.execute(
                select(StatementSummary)
                .where(
                    StatementSummary.user_id == user_id,
                    StatementSummary.status.in_(statuses),
                    StatementSummary.currency_balances.is_not(None),
                    period_predicate,
                    (StatementSummary.account_id != account.id) | StatementSummary.account_id.is_(None),
                )
                .order_by(
                    StatementSummary.period_start.asc(), StatementSummary.period_end.asc(), StatementSummary.id.asc()
                )
            )
        )
        .scalars()
        .all()
    )
    projected: list[StatementSummary] = []
    for stmt in rows:
        bucket = next(
            (b for b in stmt.typed_currency_balances() if b.currency.code == target_currency),
            None,
        )
        if bucket is None:
            continue
        resolved = await resolve_secondary_currency_custody_account(
            db,
            statement=stmt,
            user_id=user_id,
            currency=target_currency,
            account_type=account.type,
            create_if_missing=False,
        )
        if resolved is None or resolved.id != account.id:
            continue
        projected.append(
            _project_statement_for_currency_account(
                stmt,
                account_id=account.id,
                currency=bucket.currency.code,
                opening_amount=bucket.opening.amount,
                closing_amount=bucket.closing.amount,
                manual_opening_balance=None,
            )
        )
    return projected


async def _statements_with_a_gap(
    db: AsyncSession, statements: Sequence[StatementSummary], currency: str
) -> list[tuple[StatementSummary, StatementSummary]]:
    """The neighbours in the chain. Statements that list one history have no gap between them."""

    def overlap(last: StatementSummary, statement: StatementSummary) -> bool:
        return last.period_end is not None and statement.period_start <= last.period_end

    code = normalize_currency_code(currency)
    listings = (
        await listings_of(db, statements[0].user_id, [statement.id for statement in statements])
        if any(overlap(one, other) for one, other in combinations(statements, 2))
        else {}
    )
    neighbours = []
    last = statements[0]
    for statement in statements[1:]:
        if overlap(last, statement):
            one, other = (listings.get(each.id, {}).get(code) for each in (last, statement))
            goes_on = last_listing(one, other) if one is not None and other is not None else None
            if goes_on is not None:
                last = statement if goes_on is other else last
                continue
        neighbours.append((last, statement))
        last = statement
    return neighbours


async def reconcile_account_statement_chain(
    db: AsyncSession,
    user_id: UUID,
    account_id: UUID,
    *,
    dependencies: StatementPostingDependencies | None = None,
    candidate_statement: StatementSummary | None = None,
    base_currency: str | None = None,
) -> bool:
    """Idempotently anchor S_0 to 3199 and calibrate inter-statement gaps to 3198."""
    from src.audit.money import to_money
    from src.extraction.extension.statement_contribution import resolve_statement_contribution

    account = await get_account_by_id(db, account_id)
    if account is None or account.user_id != user_id:
        return False

    approved_rows = list(
        (
            await db.execute(
                select(StatementSummary)
                .where(
                    StatementSummary.user_id == user_id,
                    StatementSummary.account_id == account_id,
                    StatementSummary.status == BankStatementStatus.APPROVED,
                    StatementSummary.period_start.is_not(None),
                )
                .order_by(
                    StatementSummary.period_start.asc(), StatementSummary.period_end.asc(), StatementSummary.id.asc()
                )
            )
        )
        .scalars()
        .all()
    )
    seen_ids = {row.id for row in approved_rows}
    for secondary_stmt in await _secondary_chain_statements_for_account(
        db,
        user_id=user_id,
        account=account,
        statuses=(BankStatementStatus.APPROVED,),
    ):
        if secondary_stmt.id not in seen_ids:
            approved_rows.append(secondary_stmt)
            seen_ids.add(secondary_stmt.id)
    approved_rows.sort(key=StatementSummary.chain_sort_key)

    if (
        candidate_statement is not None
        and candidate_statement.account_id == account_id
        and candidate_statement.period_start is not None
        and candidate_statement.effective_opening_balance() is not None
        and candidate_statement.status != BankStatementStatus.RETIRED
    ):
        approved_rows = [row for row in approved_rows if row.id != candidate_statement.id]
        approved_rows.append(candidate_statement)
        approved_rows.sort(key=StatementSummary.chain_sort_key)

    resolved_base_currency = await resolve_statement_base_currency(
        db, user_id, base_currency=base_currency, dependencies=dependencies
    )
    base_currency = resolved_base_currency
    existing_plugs = await _active_gap_plug_entries_for_account(db, user_id, account_id)
    positions = await list_opening_positions(db, user_id=user_id, as_of=date.max)
    existing_opening = next((p for p in positions if p.account_id == account_id), None)

    if not approved_rows:
        changed = False
        for pair in existing_plugs:
            await _void_reconciled_entry(
                db,
                pair.entry.id,
                user_id=user_id,
                base_currency=base_currency,
                reason=CHAIN_RETIRED_VOID_REASON,
            )
            changed = True
        if existing_opening is not None and existing_opening.journal_entry_id is not None:
            if await _is_statement_import_opening(db, existing_opening):
                await _void_reconciled_entry(
                    db,
                    existing_opening.journal_entry_id,
                    user_id=user_id,
                    base_currency=base_currency,
                    reason=CHAIN_RETIRED_VOID_REASON,
                )
                changed = True
        return changed

    earliest = approved_rows[0]
    raw_earliest_opening = earliest.effective_opening_balance()
    if raw_earliest_opening is None or earliest.period_start is None:
        raise ValidationFailedError("Statement opening balance, date, and account are required before posting")
    earliest_opening = statement_balance_to_ledger_amount(account.type, raw_earliest_opening)

    currency = normalize_currency_code(earliest.currency or account.currency or "")
    changed = False

    need_opening_post = True
    allow_supersede = False
    existing_is_derived = existing_opening is not None and await _is_statement_import_opening(db, existing_opening)
    if existing_opening is not None:
        if existing_opening.state != "authoritative":
            raise ValidationFailedError("Opening balance authority needs review")
        if existing_opening.effective_date < earliest.period_start:
            inactive_at_existing = await db.scalar(
                select(StatementSummary.id)
                .where(
                    StatementSummary.user_id == user_id,
                    StatementSummary.account_id == account_id,
                    StatementSummary.status.in_((BankStatementStatus.RETIRED, BankStatementStatus.REJECTED)),
                    StatementSummary.period_start == existing_opening.effective_date,
                )
                .limit(1)
            )
            if inactive_at_existing is None:
                inactive_secondary = await _secondary_chain_statements_for_account(
                    db,
                    user_id=user_id,
                    account=account,
                    statuses=(BankStatementStatus.RETIRED, BankStatementStatus.REJECTED),
                    period_start_filter=existing_opening.effective_date,
                )
                inactive_at_existing = inactive_secondary[0].id if inactive_secondary else None
            if existing_is_derived and inactive_at_existing is not None:
                allow_supersede = True
            else:
                need_opening_post = False
        elif existing_opening.effective_date == earliest.period_start:
            if abs(earliest_opening - existing_opening.amount) <= STATEMENT_BALANCE_TOLERANCE:
                need_opening_post = False
            elif earliest.manual_opening_balance is not None:
                allow_supersede = True
            else:
                raise ValidationFailedError(
                    "Opening balance conflicts with existing opening position for the same date"
                )

    # An opening balance that a person voided stays removed: approval does not post the same one again.
    if need_opening_post and await opening_balance_voided_by_a_person(
        db,
        user_id=user_id,
        account_id=account_id,
        effective_date=earliest.period_start,
        amount=to_money(earliest_opening),
        currency=currency,
    ):
        need_opening_post = False
        # An opening that the chain derived from a statement that is no longer the earliest still goes.
        # One that the user set stays.
        if (
            existing_is_derived
            and existing_opening.journal_entry_id is not None
            and existing_opening.effective_date != earliest.period_start
        ):
            await _void_reconciled_entry(
                db,
                existing_opening.journal_entry_id,
                user_id=user_id,
                base_currency=base_currency,
                reason=CHAIN_SUPERSEDED_VOID_REASON,
            )
            changed = True

    if need_opening_post:
        remaining_plugs: list[JournalLineEntryPairView] = []
        for pair in existing_plugs:
            if pair.entry.entry_date < earliest.period_start:
                await _void_reconciled_entry(
                    db,
                    pair.entry.id,
                    user_id=user_id,
                    base_currency=base_currency,
                    reason=CHAIN_SUPERSEDED_VOID_REASON,
                )
                changed = True
            else:
                remaining_plugs.append(pair)
        existing_plugs = remaining_plugs
        source_decision_id = None
        if earliest.current_extraction_result_id is not None:
            contribution = await resolve_statement_contribution(db, user_id=user_id, statement_id=earliest.id)
            if contribution.state != "authoritative" or contribution.decision is None:
                raise ValidationFailedError("Statement opening balance requires current source authority")
            source_decision_id = contribution.decision.decision_id
        fx_rates: dict[str, Decimal] = {}
        if currency != base_currency and earliest_opening != 0:
            fx_rates[currency] = await _lookup_fx_rate(
                db,
                currency=currency,
                base_currency=base_currency,
                as_of=earliest.period_start,
                dependencies=dependencies,
                error_message="FX rate required for statement opening balance",
                require_provider=candidate_statement is not None,
            )
        trace_emitter = dependencies.trace_emitter_factory(db) if dependencies is not None else None
        if trace_emitter is None and source_decision_id is not None:
            from src.audit import SqlTraceRecordRepository, TraceDecisionPolicyRegistry
            from src.extraction import extraction_trace_policy_registry
            from src.ledger import ledger_trace_policy_registry

            trace_emitter = TraceEmitter(
                SqlTraceRecordRepository(
                    db,
                    TraceDecisionPolicyRegistry(
                        (*extraction_trace_policy_registry().policies, *ledger_trace_policy_registry().policies)
                    ),
                )
            )
        try:
            await initialize_opening_positions(
                db,
                user_id,
                entry_date=earliest.period_start,
                balances={account_id: earliest_opening},
                currency=currency,
                base_currency=base_currency,
                fx_rates=fx_rates,
                source_decision_id=source_decision_id,
                trace_emitter=trace_emitter,
                memo="Opening balance (statement import)",
                allow_supersede=allow_supersede,
                preserve_account_currency_equity=True,
            )
            changed = True
        except ValidationError as exc:
            raise ValidationFailedError(str(exc)) from exc

    updated_positions = (
        await list_opening_positions(db, user_id=user_id, as_of=date.max) if need_opening_post else positions
    )
    opening_entry_ids = {p.journal_entry_id for p in updated_positions if p.journal_entry_id is not None}

    desired_plugs: dict[tuple[str, str], tuple[StatementSummary, StatementSummary, date, Decimal]] = {}
    for s_prev, s_next in await _statements_with_a_gap(db, approved_rows, currency):
        if s_prev.closing_balance is None or s_prev.period_end is None or s_next.period_start is None:
            continue
        next_open = s_next.effective_opening_balance()
        if next_open is None:
            continue
        next_open = statement_balance_to_ledger_amount(account.type, next_open)
        prev_close = statement_balance_to_ledger_amount(account.type, s_prev.closing_balance)
        non_plug_movement = await _non_plug_account_movement_between(
            db,
            user_id,
            account,
            after_date=s_prev.period_end,
            before_date=s_next.period_start,
            opening_entry_ids=opening_entry_ids,
        )
        delta = to_money(next_open - prev_close - non_plug_movement)
        if abs(delta) > account_service.CROSS_PERIOD_GAP_PLUG_TOLERANCE:
            plug_date = min(
                max(s_prev.period_end + timedelta(days=1), s_next.period_start - timedelta(days=1)),
                s_next.period_start,
            )
            desired_plugs[(str(s_prev.id), str(s_next.id))] = (s_prev, s_next, plug_date, delta)

    debit_normal = account.type in (AccountType.ASSET, AccountType.EXPENSE)
    kept_pairs: set[tuple[str, str]] = set()

    def _same_plug(pair: JournalLineEntryPairView, pair_key: tuple[str, str]) -> bool:
        """The desired plug of ``pair_key`` has the day and the amount of this entry."""
        desired = desired_plugs.get(pair_key)
        return (
            desired is not None
            and pair.entry.entry_date == desired[2]
            and abs(_signed_line_amount(pair.line, debit_normal=debit_normal) - desired[3])
            <= STATEMENT_BALANCE_TOLERANCE
        )

    for pair in existing_plugs:
        entry = pair.entry
        tags = pair.line.tags if isinstance(pair.line.tags, dict) else {}
        covered = (str(tags.get("gap_from_statement_id") or ""), str(tags.get("gap_to_statement_id") or ""))
        if _same_plug(pair, covered) and covered not in kept_pairs:
            kept_pairs.add(covered)
            continue
        await _void_reconciled_entry(
            db,
            entry.id,
            user_id=user_id,
            base_currency=base_currency,
            reason=CHAIN_SUPERSEDED_VOID_REASON,
        )
        changed = True

    # A plug that a person voided stays removed: approval does not post the same one again. The gap is
    # named by its period boundaries, so a statement that is uploaded again does not bring it back.
    voided_plugs = (
        await list_gap_plug_lines_voided_by_a_person(
            db,
            user_id=user_id,
            account_id=account_id,
            event_type=account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE,
        )
        if desired_plugs.keys() - kept_pairs
        else []
    )
    for pair in voided_plugs:
        tags = pair.line.tags if isinstance(pair.line.tags, dict) else {}
        boundaries = (tags.get("gap_start"), tags.get("gap_end"))
        for pair_key, (s_prev, s_next, _plug_date, _delta) in desired_plugs.items():
            if boundaries == _gap_boundaries(s_prev, s_next) and _same_plug(pair, pair_key):
                kept_pairs.add(pair_key)

    for pair_key, (s_prev, s_next, plug_date, delta) in desired_plugs.items():
        if pair_key in kept_pairs:
            continue
        acct_currency = normalize_currency_code(account.currency or currency)
        fx_rate = (
            await _lookup_fx_rate(
                db,
                currency=acct_currency,
                base_currency=base_currency,
                as_of=plug_date,
                dependencies=dependencies,
                error_message=f"FX rate required for cross-period gap plug in {acct_currency}",
            )
            if acct_currency != base_currency
            else None
        )
        gap_equity = await account_service.get_or_create_unexplained_gap_equity_account(db, user_id, acct_currency)
        debit_custody = debit_normal if delta > 0 else not debit_normal
        custody_direction = Direction.DEBIT if debit_custody else Direction.CREDIT
        equity_direction = Direction.CREDIT if debit_custody else Direction.DEBIT
        gap_start, gap_end = _gap_boundaries(s_prev, s_next)
        plug_tags = {
            "gap_from_statement_id": str(s_prev.id),
            "gap_to_statement_id": str(s_next.id),
            "gap_start": gap_start,
            "gap_end": gap_end,
        }
        line_common = {
            "amount": abs(delta),
            "currency": acct_currency,
            "fx_rate": fx_rate,
            "event_type": account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE,
            "tags": plug_tags,
        }
        await submit_system_journal_entry(
            db,
            user_id=user_id,
            entry_date=plug_date,
            memo=fit_journal_memo(
                f"Unexplained statement gap adjustment ({s_prev.period_end} to {s_next.period_start})"
            ),
            lines_data=[
                {"account_id": account.id, "direction": custody_direction, **line_common},
                {"account_id": gap_equity.id, "direction": equity_direction, **line_common},
            ],
            base_currency=base_currency,
            operation="cross-period-gap",
        )
        changed = True

    return changed


def _secondary_custody_account_type(statement: StatementSummary, primary_account: AccountLike | None) -> AccountType:
    if primary_account is not None:
        return primary_account.type
    return custody_account_type_for_statement(
        institution=statement.institution,
        opening_balance=statement.opening_balance,
        closing_balance=statement.closing_balance,
    )


async def _reconcile_secondary_currency_opening_balance(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    user_id: UUID,
    currency: str,
    opening_amount: Decimal,
    closing_amount: Decimal | None = None,
    secondary_account_type: AccountType | None = None,
    dependencies: StatementPostingDependencies | None = None,
    base_currency: str | None = None,
) -> bool:
    resolved_account_type = secondary_account_type or _secondary_custody_account_type(statement, None)
    secondary_account = await resolve_secondary_currency_custody_account(
        db, statement=statement, user_id=user_id, currency=currency, account_type=resolved_account_type
    )
    secondary_candidate = _project_statement_for_currency_account(
        statement,
        account_id=secondary_account.id,
        currency=currency,
        opening_amount=opening_amount,
        closing_amount=closing_amount,
        manual_opening_balance=None,
    )
    return await reconcile_account_statement_chain(
        db,
        user_id=user_id,
        account_id=secondary_account.id,
        dependencies=dependencies,
        candidate_statement=secondary_candidate,
        base_currency=base_currency,
    )


async def reconcile_statement_custody_chains(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    user_id: UUID,
    dependencies: StatementPostingDependencies | None = None,
    base_currency: str | None = None,
) -> bool:
    """Reconcile the primary custody account plus all existing secondary currency custody chains."""
    resolved_base = await resolve_statement_base_currency(
        db, user_id, base_currency=base_currency, dependencies=dependencies
    )
    changed = False
    reconciled_ids: set[UUID] = set()
    primary_account = await get_account_by_id(db, statement.account_id) if statement.account_id is not None else None
    if statement.account_id is not None:
        changed = await reconcile_account_statement_chain(
            db,
            user_id=user_id,
            account_id=statement.account_id,
            dependencies=dependencies,
            base_currency=resolved_base,
        )
        reconciled_ids.add(statement.account_id)

    typed_balances = statement.typed_currency_balances()
    if len(typed_balances) > 1:
        primary_currency = normalize_currency_code(
            (primary_account.currency if primary_account is not None else None) or statement.currency or ""
        )
        secondary_type = _secondary_custody_account_type(statement, primary_account)
        for balance in typed_balances:
            bucket_currency = balance.currency.code
            if bucket_currency == primary_currency:
                continue
            secondary_account = await resolve_secondary_currency_custody_account(
                db,
                statement=statement,
                user_id=user_id,
                currency=bucket_currency,
                account_type=secondary_type,
                create_if_missing=False,
            )
            if secondary_account is None or secondary_account.id in reconciled_ids:
                continue
            reconciled_ids.add(secondary_account.id)
            bucket_changed = await reconcile_account_statement_chain(
                db,
                user_id=user_id,
                account_id=secondary_account.id,
                dependencies=dependencies,
                base_currency=resolved_base,
            )
            changed = changed or bucket_changed
    return changed


async def try_auto_post_statement_opening_balance(
    db: AsyncSession,
    statement: StatementSummary,
    user_id: UUID,
    *,
    dependencies: StatementPostingDependencies | None = None,
    base_currency: str | None = None,
) -> bool:
    if dependencies is not None and dependencies.rebuild_book is not None:
        return False
    if statement.effective_opening_balance() is None or statement.period_start is None or statement.account_id is None:
        raise ValidationFailedError("Statement opening balance, date, and account are required before posting")
    resolved_base = await resolve_statement_base_currency(
        db, user_id, base_currency=base_currency, dependencies=dependencies
    )
    changed = await reconcile_account_statement_chain(
        db,
        user_id=user_id,
        account_id=statement.account_id,
        dependencies=dependencies,
        candidate_statement=statement,
        base_currency=resolved_base,
    )
    typed_balances = statement.typed_currency_balances()
    if len(typed_balances) > 1:
        primary_account = await get_account_by_id(db, statement.account_id)
        primary_currency = normalize_currency_code(
            (primary_account.currency if primary_account is not None else None) or statement.currency or ""
        )
        secondary_type = _secondary_custody_account_type(statement, primary_account)
        for balance in typed_balances:
            bucket_currency = balance.currency.code
            if bucket_currency == primary_currency:
                continue
            bucket_changed = await _reconcile_secondary_currency_opening_balance(
                db,
                statement=statement,
                user_id=user_id,
                currency=bucket_currency,
                opening_amount=balance.opening.amount,
                closing_amount=balance.closing.amount,
                secondary_account_type=secondary_type,
                dependencies=dependencies,
                base_currency=resolved_base,
            )
            changed = changed or bucket_changed
    return changed


async def try_auto_approve_high_confidence_statement(
    db: AsyncSession,
    statement_id: UUID,
    user_id: UUID,
    *,
    dependencies: StatementPostingDependencies,
    ignore_run_id: UUID | None = None,
    locked_statement: StatementSummary | None = None,
) -> int:
    statement = (
        locked_statement
        if locked_statement is not None
        else (
            await db.execute(
                select(StatementSummary).where(StatementSummary.id == statement_id, StatementSummary.user_id == user_id)
            )
        ).scalar_one_or_none()
    )
    if statement is None or not is_high_confidence_auto_approve_candidate(statement):
        return 0

    try:
        async with db.begin_nested():
            if statement.account_id is None:
                await create_statement_account_from_confirmation(
                    db, statement, user_id, settle_accounts=dependencies.settle_accounts
                )
                statement.status = BankStatementStatus.APPROVED
            if locked_statement is not None:
                approved, transactions = await approve_statement_with_transactions(
                    db, statement_id, user_id, ignore_run_id=ignore_run_id, statement=locked_statement
                )
            else:
                approved, transactions = await approve_statement_with_transactions(
                    db, statement_id, user_id, ignore_run_id=ignore_run_id
                )
            if await dependencies.void_released_txn_ids(db, [txn.id for txn in transactions]):
                raise ValueError(
                    "Not approved automatically: a transaction of this statement was voided. Review and approve it."
                )
            outcome = await auto_create_posted_entries_for_statement(
                db, approved, user_id, dependencies=dependencies, transactions=transactions
            )
            if outcome.status is not StatementPostingStatus.REVIEW_REQUIRED:
                await try_auto_post_statement_opening_balance(db, approved, user_id, dependencies=dependencies)
            await settle_transfers_after_change(db, user_id, dependencies=dependencies)
            await db.flush()
    except ActiveRunExists:
        raise
    except ValueError as exc:
        refreshed = await db.get(StatementSummary, statement_id)
        if refreshed is not None:
            refreshed.status = BankStatementStatus.PARSED
            refreshed.stage1_status = Stage1Status.PENDING_REVIEW
            refreshed.validation_error = str(exc)[:500]
            if isinstance(exc, BalanceChainValidationError):
                refreshed.balance_validated = False
            await db.flush()
        return 0

    return outcome.created_count


async def auto_approve_parsed_candidate(
    db: AsyncSession,
    statement_id: UUID,
    user_id: UUID,
    *,
    dependencies: StatementPostingDependencies,
    ignore_run_id: UUID | None = None,
) -> int:
    """Approve and post a statement that the parse marked as a candidate, while its classify run is still active (#2994).

    The parse leaves it PARSED, so a statement is APPROVED only when its entries are posted. The row is locked first
    (FOR NO KEY UPDATE), and a statement that is no longer PARSED stays as it is. The candidate mark that
    `try_auto_approve_high_confidence_statement` consumes is set here. `ignore_run_id` is the classify run that the
    caller ends in the same transaction. The caller commits.
    """
    await acquire_user_statement_approval_lock(db, user_id)
    statement = await lock_statement_for_run(db, statement_id, user_id, allowed=frozenset({BankStatementStatus.PARSED}))
    if statement is None:
        return 0
    if statement.account_id is not None:
        statement.status = BankStatementStatus.APPROVED
    if not is_high_confidence_auto_approve_candidate(statement):
        statement.status = BankStatementStatus.PARSED
        return 0
    return await try_auto_approve_high_confidence_statement(
        db,
        statement_id,
        user_id,
        dependencies=dependencies,
        ignore_run_id=ignore_run_id,
        locked_statement=statement,
    )


def posting_count_or_conflict(outcome: StatementPostingOutcome) -> int:
    """Return created entry count or raise ConflictError when economic review is required."""
    if outcome.status is StatementPostingStatus.REVIEW_REQUIRED:
        raise ConflictError(
            f"Economic review required: {', '.join(outcome.review_reasons)}",
            error_id="economic_disposition_required",
        )
    return outcome.created_count
