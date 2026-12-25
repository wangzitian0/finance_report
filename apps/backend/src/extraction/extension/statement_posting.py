"""Putting a read statement into the books."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, fields
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.audit import (
    STATEMENT_SOURCE_TYPES,
    JournalEntrySourceType,
    TraceEmitter,
)
from src.extraction.base.run_vocabulary import RunKind
from src.extraction.base.result import StatementExtractionResult
from src.extraction.base.source_vocabulary import BankStatementStatus
from src.extraction.base.types import StatementIngestionConfigurationError
from src.extraction.extension.custody_binding import (
    custody_account_type_of,
    find_bound_bank_custody_account,
    get_or_create_custody_account,
    is_bank_custody_source,
    resolve_bank_custody_account,
    validate_custody_account,
)
from src.extraction.extension.source_document_links import list_atomic_txn_source_document_ids_batch
from src.extraction.extension.statement_results import get_current_statement_extraction_result
from src.extraction.extension.statement_runs import ActiveRunExists, get_active_run, lock_statement_for_run
from src.extraction.extension.statement_validation import (
    lock_user_statements,
    resolve_statement_transactions,
)
from src.extraction.extension.transaction_membership import effective_statement_transaction_filter
from src.extraction.extension.uploaded_document_reads import resolve_uploaded_document
from src.extraction.orm.layer2 import AtomicTransaction
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import (
    NON_CASH_ASSET_CODES,
    AccountLike,
    get_owned_account_or_none,
    list_active_statement_journal_entry_ids,
    void_journal_entry,
    void_linked_fx_settlement_entries,
)
from src.observability import get_logger
from src.platform import ValidationFailedError, require_base_currency

logger = get_logger(__name__)

TraceEmitterFactory = Callable[[AsyncSession], TraceEmitter]
BaseCurrencyResolver = Callable[[AsyncSession, UUID], Awaitable[str]]
AccountSettler = Callable[[AsyncSession, UUID, UUID | None], Awaitable[None]]

_WHICH_ACCOUNT = (
    "The file does not state its account number, and it may be of more than one of your {} accounts. "
    "Say which account it is of."
)


@dataclass(frozen=True, slots=True, kw_only=True)
class StatementPostingDependencies:
    """Cross-domain ports wired by composition to put a read statement into the books."""

    base_currency_resolver: BaseCurrencyResolver
    # Makes the entries follow from all rows.
    rebuild_book: Callable[[AsyncSession, UUID], Awaitable[None]]
    ask_payers: Callable[[async_sessionmaker[AsyncSession], UUID], Awaitable[tuple[bool, Mapping[str, int]]]]
    # Says which own account a file without an account number is of, from all files together.
    settle_accounts: AccountSettler
    # The files with money that nobody knows the purpose of, the largest first.
    files_to_look_at: Callable[[AsyncSession, UUID], Awaitable[Sequence[UUID]]]
    # The bytes of an uploaded file, by its storage key.
    load_content: Callable[[str], Awaitable[bytes]]

    def __post_init__(self) -> None:
        for field in fields(self):
            if getattr(self, field.name) is None:
                raise StatementIngestionConfigurationError(f"Missing statement posting dependency: {field.name}")


def holds_something(result: StatementExtractionResult | None) -> bool:
    """Whether a reading has a row, a balance or a holding: what it takes to be in the books."""
    return result is not None and bool(result.transactions or result.balances or result.positions)


def _take_what_is_known(statement: StatementSummary, result: StatementExtractionResult, base_currency: str) -> None:
    """A currency or a date that the file does not name is taken from what is known, and the file says so."""
    said = []
    if not statement.currency:
        statement.currency = base_currency
        said.append(f"This file names no currency: {base_currency} is used.")
    if statement.period_start is None or statement.period_end is None:
        days = [row.transaction_date for row in result.transactions]
        days += [day for day in (statement.period_start, statement.period_end) if day]
        if days:
            statement.period_start = statement.period_start or min(days)
            statement.period_end = statement.period_end or max(days)
            said.append("This file names no period: the days of its rows are used.")
    if said:
        statement.validation_error = " ".join(filter(None, [statement.validation_error, *said]))[:500]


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


def _is_non_cash_securities_account(account: AccountLike | None) -> bool:
    if account is None:
        return False
    code = (getattr(account, "code", None) or "").strip().upper()
    return code in NON_CASH_ASSET_CODES


async def create_statement_account(
    db: AsyncSession, statement: StatementSummary, user_id: UUID, *, settle_accounts: AccountSettler
) -> AccountLike:
    """The custody account of a file: the one of its number, else a new one for its bank."""
    document = await resolve_uploaded_document(db, statement, user_id)
    source_filename = document.original_filename if document else statement.file_hash
    custody_account_type = await custody_account_type_of(db, statement, filename=source_filename)
    existing_account = (
        await get_owned_account_or_none(db, user_id=user_id, account_id=statement.account_id)
        if statement.account_id
        else None
    )
    if statement.account_id and existing_account is None:
        raise ValidationFailedError("The account of this file is gone. Say which account it is of.")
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
            "The currency of this file is not known, so no account is made for it.",
            error_id="missing_statement_currency",
        )
    institution = (statement.institution or "").strip()
    if not institution:
        # The creation of an account commits at once. No account gets an invented name (#3167).
        raise ValidationFailedError(
            "This file names no bank: say which account it is of.",
            error_id="custody_account_required",
        )
    if is_securities_account and not statement.account_last4:
        institution = f"{institution} Cash"
    elif not statement.account_last4:
        await settle_accounts(db, user_id, statement.id)
        settled = await get_owned_account_or_none(db, user_id=user_id, account_id=statement.account_id)
        if settled is None:
            raise ValidationFailedError(_WHICH_ACCOUNT.format(institution), error_id="custody_account_required")
        return settled

    created = await get_or_create_custody_account(
        db,
        user_id=user_id,
        institution=institution,
        account_last4=statement.account_last4,
        currency=currency,
        account_type=custody_account_type,
        description=f"Created from the statement file {source_filename}",
    )
    statement.account_id = created.id
    await db.flush()
    return created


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
                effective_statement_transaction_filter(user_id, other_statement_id, include_waiting=not was_approved),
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
    dependencies: StatementPostingDependencies,
    tolerate_unresolved_rows: bool = False,
    base_currency: str | None = None,
) -> int:
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"statement-release:{user_id}"}
    )
    owned = await statement_owned_transaction_ids(
        db, statement, user_id, was_approved=was_approved, tolerate_unresolved_rows=tolerate_unresolved_rows
    )
    if not owned:
        return 0
    resolved_base = await resolve_statement_base_currency(
        db, user_id, base_currency=base_currency, dependencies=dependencies
    )
    return await _void_entries_of_transactions(
        db, user_id, owned, reason=reason, base_currency=resolved_base, dependencies=dependencies
    )


async def book_read_statement(
    db: AsyncSession,
    statement_id: UUID,
    user_id: UUID,
    *,
    dependencies: StatementPostingDependencies,
    ignore_run_id: UUID | None = None,
) -> None:
    """Put a file that was read into the books. The caller commits.

    The parse leaves it PARSED, so a statement is APPROVED (in the books) only when its entries are there. The row is
    locked first (FOR NO KEY UPDATE), and a statement that is no longer PARSED stays as it is. It also stays PARSED
    when the reading holds nothing, or when the account cannot be told. ``ignore_run_id`` is the classify run of the
    caller, which is still active (#2994).
    """
    await lock_user_statements(db, user_id)
    statement = await lock_statement_for_run(db, statement_id, user_id, allowed=frozenset({BankStatementStatus.PARSED}))
    if statement is None:
        return
    result = await get_current_statement_extraction_result(
        db, user_id=user_id, statement_id=statement.id, statement=statement
    )
    # A statement from before the readings were kept has none. Its stored rows decide.
    if statement.current_extraction_result_id is not None:
        if not holds_something(result):
            return
        base = await resolve_statement_base_currency(db, user_id, dependencies=dependencies)
        _take_what_is_known(statement, result, base)
        await db.flush()
    # Another run changes the file: a rerun parses it again, or a classify run writes answers. A look run does neither.
    run = await get_active_run(db, statement_id)
    if run is not None and run.id != ignore_run_id and run.kind != RunKind.LOOK:
        raise ActiveRunExists(run.id)

    try:
        async with db.begin_nested():
            if statement.account_id is None:
                await create_statement_account(db, statement, user_id, settle_accounts=dependencies.settle_accounts)
            _require_what_the_books_need(statement)
            # Proves that the rows of the file can be told apart.
            await resolve_statement_transactions(db, statement)
            statement.status = BankStatementStatus.APPROVED
            await db.flush()
            await dependencies.rebuild_book(db, user_id)
            await db.flush()
    except ValueError as exc:
        refreshed = await db.get(StatementSummary, statement_id)
        if refreshed is not None:
            refreshed.status = BankStatementStatus.PARSED
            refreshed.validation_error = str(exc)[:500]
            await db.flush()


def _require_what_the_books_need(statement: StatementSummary) -> None:
    if statement.account_id is None:
        raise ValidationFailedError("Say which account this file is of.", error_id="custody_account_required")
    if not (statement.currency or "").strip():
        raise ValidationFailedError("The currency of this file is not known.", error_id="missing_statement_currency")
    if statement.period_start is None or statement.period_end is None:
        raise ValidationFailedError("This file shows no days: run it again with a note that names its period.")
    if statement.period_start > statement.period_end:
        raise ValidationFailedError("The days of this file end before they start: run it again with a note.")


async def set_statement_account(
    db: AsyncSession,
    statement_id: UUID,
    user_id: UUID,
    account_id: UUID,
    *,
    dependencies: StatementPostingDependencies,
) -> None:
    """A person says which account a file is of. The books follow, and a file that waited goes in. The caller commits."""
    await lock_user_statements(db, user_id)
    statement = await lock_statement_for_run(
        db, statement_id, user_id, allowed=frozenset({BankStatementStatus.PARSED, BankStatementStatus.APPROVED})
    )
    if statement is None:
        raise ValidationFailedError("Only a file that was read has an account.")
    if (run := await get_active_run(db, statement_id)) is not None and run.kind != RunKind.LOOK:
        raise ActiveRunExists(run.id)
    await validate_custody_account(db, user_id=user_id, account_id=account_id, currency=statement.currency)
    await assign_statement_account(db, statement, account_id, by_person=True)
    if statement.status is BankStatementStatus.PARSED:
        statement.validation_error = None
        await book_read_statement(db, statement_id, user_id, dependencies=dependencies)
    else:
        await dependencies.rebuild_book(db, user_id)
    await db.flush()
