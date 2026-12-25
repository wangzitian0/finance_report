"""Journal-entry creation from an atomic transaction (posting/classification seam)."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, overload
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType, TraceEmitter, TraceRecord
from src.extraction.base.disposition import (
    DispositionDecision,
    DispositionLeg,
    DispositionStatus,
    SplitDispositionCommand,
    intent_matches_counter_account,
)
from src.extraction.base.source_vocabulary import DocumentType, TransactionDirection
from src.extraction.extension.source_document_links import (
    filter_source_links_by_doc_type,
    list_atomic_txn_source_links_batch,
)
from src.extraction.extension.currency_resolution import CurrencyUnresolvedError
from src.extraction.extension.custody_binding import (
    custody_account_nature,
    find_bound_bank_custody_account,
    resolve_bank_custody_account,
)
from src.extraction.extension.statement_summary import resolve_custody_account_id
from src.extraction.extension.disposition_trace import (
    FinancialCommandRequest,
    authorize_financial_command,
    authorize_financial_commands_many,
)
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.layer2 import AtomicTransaction
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import (
    NAMED_BY_TAG,
    TO_CONFIRM_TAG,
    PROCESSING_ACCOUNT_CODE,
    AccountLike,
    AccountNature,
    AccountType,
    AnchoredJournalCommand,
    DecisionAnchor,
    Direction,
    JournalEntryLike,
    ValidationError,
    account_service,
    fit_journal_memo,
    get_owned_account_or_none,
    list_accounts_by_ids,
    submit_anchored_journal_entries,
    submit_anchored_journal_entry,
)
from src.observability import get_logger
from src.platform import ValidationFailedError, require_base_currency
from src.pricing import ExchangeRateLookup, PricingError, get_exchange_rate

logger = get_logger(__name__)


async def _resolve_statement_summary(
    db: AsyncSession, txn: AtomicTransaction, *, user_id: UUID
) -> StatementSummary | None:
    links_by_txn = await list_atomic_txn_source_links_batch(db, [txn])
    links = links_by_txn.get(txn.id, [])
    doc_ids = [
        *filter_source_links_by_doc_type(links, doc_type=DocumentType.BANK_STATEMENT.value),
        *filter_source_links_by_doc_type(links, doc_type=DocumentType.BROKERAGE_STATEMENT.value),
    ]
    if not doc_ids:
        return None
    result = await db.execute(
        select(StatementSummary)
        .join(UploadedDocument, StatementSummary.uploaded_document_id == UploadedDocument.id)
        .where(StatementSummary.user_id == user_id, UploadedDocument.id.in_(doc_ids))
    )
    summaries = {summary.uploaded_document_id: summary for summary in result.scalars()}
    matched = next((summaries[doc_id] for doc_id in doc_ids if doc_id in summaries), None)
    if matched is not None:
        return matched
    doc_hash_rows = (
        await db.execute(
            select(UploadedDocument.id, UploadedDocument.file_hash).where(
                UploadedDocument.user_id == user_id,
                UploadedDocument.id.in_(doc_ids),
            )
        )
    ).all()
    hash_by_doc_id = {doc_id: file_hash for doc_id, file_hash in doc_hash_rows}
    if not hash_by_doc_id:
        return None
    by_hash = {
        s.file_hash: s
        for s in (
            await db.execute(
                select(StatementSummary).where(
                    StatementSummary.user_id == user_id,
                    StatementSummary.file_hash.in_(hash_by_doc_id.values()),
                )
            )
        ).scalars()
    }
    return next((by_hash[h] for doc_id in doc_ids if (h := hash_by_doc_id.get(doc_id)) and h in by_hash), None)


async def resolve_custody_account_id_for_transaction(
    db: AsyncSession,
    atomic_txn: AtomicTransaction,
    *,
    user_id: UUID | None = None,
    statement: StatementSummary | None = None,
    create_if_missing: bool = False,
) -> UUID | None:
    """Resolve custody account ID for a statement transaction, including multi-currency sub-buckets."""
    resolved_user_id = user_id or atomic_txn.user_id
    primary_id = (
        statement.account_id
        if statement is not None and statement.account_id is not None
        else await resolve_custody_account_id(db, atomic_txn)
    )
    if primary_id is None:
        return None
    txn_currency = (getattr(atomic_txn, "currency", None) or "").strip().upper()
    if not txn_currency:
        return primary_id
    primary = await get_owned_account_or_none(db, user_id=resolved_user_id, account_id=primary_id)
    if primary is None:
        return None
    if primary.currency.upper() == txn_currency:
        return primary.id
    resolved_statement = statement or await _resolve_statement_summary(db, atomic_txn, user_id=resolved_user_id)
    if resolved_statement is not None and len(resolved_statement.typed_currency_balances()) > 1:
        secondary = await resolve_secondary_currency_custody_account(
            db,
            statement=resolved_statement,
            user_id=resolved_user_id,
            currency=txn_currency,
            account_type=primary.type,
            create_if_missing=create_if_missing,
        )
        if secondary is not None:
            return secondary.id
    return primary.id


async def resolve_custody_accounts_for_transactions(
    db: AsyncSession,
    atomic_txns: Sequence[AtomicTransaction],
    *,
    user_id: UUID,
    create_if_missing: bool = False,
) -> dict[UUID, AccountLike]:
    """Batch-resolve custody accounts (including multi-currency sub-buckets) for transactions (#3395)."""
    if not atomic_txns:
        return {}

    links_by_txn = await list_atomic_txn_source_links_batch(db, atomic_txns)
    bank_doc_ids_by_txn: dict[UUID, list[UUID]] = {}
    all_doc_ids_by_txn: dict[UUID, list[UUID]] = {}
    all_doc_ids: set[UUID] = set()
    for txn in atomic_txns:
        links = links_by_txn.get(txn.id, [])
        bank_ids = filter_source_links_by_doc_type(links, doc_type=DocumentType.BANK_STATEMENT.value)
        brokerage_ids = filter_source_links_by_doc_type(links, doc_type=DocumentType.BROKERAGE_STATEMENT.value)
        bank_doc_ids_by_txn[txn.id] = bank_ids
        combined = [*bank_ids, *brokerage_ids]
        all_doc_ids_by_txn[txn.id] = combined
        all_doc_ids.update(combined)

    if not all_doc_ids:
        return {}

    doc_hash_rows = (
        await db.execute(
            select(UploadedDocument.id, UploadedDocument.file_hash).where(
                UploadedDocument.user_id == user_id,
                UploadedDocument.id.in_(all_doc_ids),
            )
        )
    ).all()
    hash_by_doc_id = {doc_id: file_hash for doc_id, file_hash in doc_hash_rows}
    if not hash_by_doc_id:
        return {}

    summaries = list(
        (
            await db.execute(
                select(StatementSummary).where(
                    StatementSummary.user_id == user_id,
                    or_(
                        StatementSummary.uploaded_document_id.in_(all_doc_ids),
                        StatementSummary.file_hash.in_(set(hash_by_doc_id.values())),
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    summary_by_doc_id = {s.uploaded_document_id: s for s in summaries if s.uploaded_document_id is not None}
    summary_by_hash = {s.file_hash: s for s in summaries}
    account_id_by_hash = {s.file_hash: s.account_id for s in summaries if s.account_id is not None}

    primary_id_by_txn: dict[UUID, UUID] = {}
    for txn in atomic_txns:
        for doc_id in bank_doc_ids_by_txn[txn.id]:
            account_id = account_id_by_hash.get(hash_by_doc_id.get(doc_id))
            if account_id is not None:
                primary_id_by_txn[txn.id] = account_id
                break

    if not primary_id_by_txn:
        return {}

    primary_accounts = await list_accounts_by_ids(
        db,
        user_id=user_id,
        account_ids=set(primary_id_by_txn.values()),
    )

    resolved: dict[UUID, AccountLike] = {}
    secondary_cache: dict[tuple[UUID, str], AccountLike | None] = {}
    for txn in atomic_txns:
        primary_id = primary_id_by_txn.get(txn.id)
        if primary_id is None:
            continue
        primary = primary_accounts.get(primary_id)
        if primary is None:
            continue
        txn_currency = (getattr(txn, "currency", None) or "").strip().upper()
        if not txn_currency or primary.currency.upper() == txn_currency:
            resolved[txn.id] = primary
            continue

        doc_ids = all_doc_ids_by_txn[txn.id]
        resolved_statement = next(
            (summary_by_doc_id[doc_id] for doc_id in doc_ids if doc_id in summary_by_doc_id),
            None,
        )
        if resolved_statement is None:
            resolved_statement = next(
                (
                    summary_by_hash[h]
                    for doc_id in doc_ids
                    if (h := hash_by_doc_id.get(doc_id)) and h in summary_by_hash
                ),
                None,
            )

        if resolved_statement is not None and len(resolved_statement.typed_currency_balances()) > 1:
            cache_key = (resolved_statement.id, txn_currency)
            if cache_key not in secondary_cache:
                secondary_cache[cache_key] = await resolve_secondary_currency_custody_account(
                    db,
                    statement=resolved_statement,
                    user_id=user_id,
                    currency=txn_currency,
                    account_type=primary.type,
                    create_if_missing=create_if_missing,
                )
            secondary = secondary_cache[cache_key]
            if secondary is not None:
                resolved[txn.id] = secondary
                continue
        resolved[txn.id] = primary

    return resolved


async def get_or_create_account(
    db: AsyncSession,
    *,
    name: str,
    account_type: AccountType,
    currency: str,
    user_id: UUID,
    nature: AccountNature | None,
    guessed: bool = False,
) -> AccountLike:
    """Fetch or create an active default account, reusing the oldest on legacy duplicates."""
    return await account_service.get_or_create_default_account(
        db,
        user_id=user_id,
        account_type=account_type,
        currency=currency,
        name=name,
        nature=nature,
        guessed=guessed,
        duplicate_logger=logger,
    )


@overload
async def resolve_secondary_currency_custody_account(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    user_id: UUID,
    currency: str,
    account_type: AccountType = AccountType.ASSET,
    create_if_missing: Literal[True] = True,
) -> AccountLike: ...


@overload
async def resolve_secondary_currency_custody_account(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    user_id: UUID,
    currency: str,
    account_type: AccountType = AccountType.ASSET,
    create_if_missing: Literal[False],
) -> AccountLike | None: ...


async def resolve_secondary_currency_custody_account(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    user_id: UUID,
    currency: str,
    account_type: AccountType = AccountType.ASSET,
    create_if_missing: bool = True,
) -> AccountLike | None:
    """Resolve or create a custody account for a secondary statement currency."""
    if statement.institution and statement.account_last4:
        if create_if_missing:
            return await resolve_bank_custody_account(
                db,
                user_id=user_id,
                institution=statement.institution,
                account_last4=statement.account_last4,
                currency=currency,
                create_if_missing=True,
                account_type=account_type,
            )
        return await find_bound_bank_custody_account(
            db,
            user_id=user_id,
            institution=statement.institution,
            account_last4=statement.account_last4,
            currency=currency,
        )
    name = f"{statement.institution or 'Statement Account'} ({currency})"
    if not create_if_missing:
        return await account_service.find_default_account(
            db,
            user_id=user_id,
            account_type=account_type,
            currency=currency,
            name=name,
            nature=custody_account_nature(account_type),
        )
    return await get_or_create_account(
        db,
        name=name,
        account_type=account_type,
        currency=currency,
        user_id=user_id,
        nature=custody_account_nature(account_type),
        guessed=True,
    )


@dataclass(frozen=True, slots=True)
class PlannedEntryCommand:
    txn: AtomicTransaction
    lines_data: list[dict]
    memo: str
    base_currency: str
    source_type: JournalEntrySourceType
    auto_post: bool


async def _plan_entry_command(
    db: AsyncSession,
    txn: AtomicTransaction,
    *,
    user_id: UUID,
    base_currency: str | None = None,
    auto_post: bool = False,
    source_type: JournalEntrySourceType = JournalEntrySourceType.AUTO_PARSED,
    preloaded_statement: StatementSummary | None = None,
    preloaded_bank_account: AccountLike | None = None,
    fx_rate_provider: ExchangeRateLookup | None = None,
    fx_rate_error: type[Exception] | None = None,
    disposition: DispositionDecision | None = None,
    counter_account: AccountLike | None = None,
    split_accounts: Sequence[AccountLike] = (),
    named_by_person: bool = False,
    to_confirm: bool = False,
) -> PlannedEntryCommand:
    if txn.user_id != user_id:
        raise ValidationFailedError("Transaction does not belong to user")
    if getattr(txn, "currency_unresolved", False):
        raise CurrencyUnresolvedError(
            f"Transaction {txn.id} has an unresolved currency and cannot be promoted to a "
            "journal entry. A reviewer must specify its currency first."
        )

    statement = preloaded_statement
    if statement is not None:
        if statement.user_id != user_id:
            raise ValidationFailedError("Preloaded statement does not match transaction or user")
    else:
        statement = await _resolve_statement_summary(db, txn, user_id=user_id)

    base_currency = require_base_currency(base_currency)
    currency = (txn.currency or (statement.currency if statement else None) or base_currency).upper()
    line_fx_rate: Decimal | None = None
    if currency != base_currency:
        try:
            provider = fx_rate_provider or get_exchange_rate
            line_fx_rate = await provider(db, currency, base_currency, txn.txn_date, lazy_load=True)
        except fx_rate_error or PricingError as exc:
            raise ValidationFailedError(f"FX rate required to create {currency} journal entry: {exc}") from exc

    statement_account_id = statement.account_id if statement else None
    bank_account: AccountLike | None = preloaded_bank_account
    if bank_account is not None:
        if bank_account.user_id != user_id:
            raise ValidationFailedError("Bank account does not belong to user")
        if statement_account_id and bank_account.id != statement_account_id:
            raise ValidationFailedError("Preloaded bank account does not match statement")
    elif statement_account_id:
        bank_account = await get_owned_account_or_none(
            db,
            user_id=user_id,
            account_id=statement_account_id,
        )

    if not bank_account:
        raise ValidationFailedError("Account mapping required before statement posting")
    if bank_account.type not in (AccountType.ASSET, AccountType.LIABILITY) or not bank_account.is_active:
        raise ValidationFailedError("Statement posting account must be an active asset or liability account")
    if bank_account.currency != currency and statement is not None and len(statement.typed_currency_balances()) > 1:
        bank_account = await resolve_secondary_currency_custody_account(
            db, statement=statement, user_id=user_id, currency=currency, account_type=bank_account.type
        )
    if bank_account.currency != currency:
        raise ValidationFailedError("Statement posting account currency must match the transaction currency")
    if bank_account.code == PROCESSING_ACCOUNT_CODE:
        raise ValidationFailedError(
            f"Statement posting cannot use Processing account ({PROCESSING_ACCOUNT_CODE}) as bank account; "
            "external transactions must stage via AtomicTransaction"
        )
    if (
        disposition is None
        or disposition.status is not DispositionStatus.AUTHORITATIVE
        or disposition.command is None
        or disposition.transaction_id != txn.id
    ):
        raise ValidationFailedError("Authoritative economic disposition is required before statement posting")
    command = disposition.command
    # The counter side of the entry: one leg with the whole amount, or the legs of a split.
    legs = (
        command.legs
        if isinstance(command, SplitDispositionCommand)
        else (DispositionLeg(command.counter_account_id, disposition.intent, disposition.category, txn.amount),)
    )
    accounts = {account.id: account for account in (counter_account, *split_accounts) if account is not None}
    for leg in legs:
        account = accounts.get(leg.counter_account_id)
        if account is None:
            raise ValidationFailedError("Disposition counter-account context is missing or mismatched")
        if account.user_id != user_id or not account.is_active:
            raise ValidationFailedError("Disposition counter-account must be an active account owned by the user")
        if account.currency != currency:
            raise ValidationFailedError("Disposition counter-account currency must match the transaction currency")
        if account.code == PROCESSING_ACCOUNT_CODE:
            raise ValidationFailedError(
                f"Statement posting cannot use Processing account ({PROCESSING_ACCOUNT_CODE}) as counter account; "
                "external transactions must stage via AtomicTransaction"
            )
        # A line back on the statement's account would leave the entry moving less money than the row.
        if account.id == bank_account.id:
            raise ValidationFailedError("A transaction cannot be posted against the statement's own account")
        if not intent_matches_counter_account(leg.intent, account.type.value):
            raise ValidationFailedError("Disposition intent is incompatible with the counter-account type")

    incoming = txn.direction == TransactionDirection.IN
    if (command.debit_role, command.credit_role) != (("custody", "counter") if incoming else ("counter", "custody")):
        flow = "incoming" if incoming else "outgoing"
        raise ValidationFailedError(f"Disposition command conflicts with {flow} transaction flow")

    def _line(account_id: UUID, direction: Direction, amount: Decimal, category: str | None = None) -> dict:
        line = {
            "account_id": account_id,
            "direction": direction,
            "amount": amount,
            "currency": currency,
            "fx_rate": line_fx_rate,
            "event_type": "bank_txn",
        }
        if category:
            line["tags"] = {"economic_category": category}
        return line

    bank_line = _line(bank_account.id, Direction.DEBIT if incoming else Direction.CREDIT, txn.amount)
    counter_direction = Direction.CREDIT if incoming else Direction.DEBIT
    counter_lines = [_line(leg.counter_account_id, counter_direction, leg.amount, leg.category) for leg in legs]
    marks = {**({NAMED_BY_TAG: "person"} if named_by_person else {}), **({TO_CONFIRM_TAG: True} if to_confirm else {})}
    if marks:
        for line in counter_lines:
            line["tags"] = {**line.get("tags", {}), **marks}
    # Debits first.
    lines_data = [bank_line, *counter_lines] if incoming else [*counter_lines, bank_line]
    return PlannedEntryCommand(
        txn=txn,
        lines_data=lines_data,
        memo=fit_journal_memo(txn.description),
        base_currency=base_currency,
        source_type=source_type,
        auto_post=auto_post,
    )


def _journal_command(plan: PlannedEntryCommand, decision_anchor: DecisionAnchor) -> AnchoredJournalCommand:
    return AnchoredJournalCommand.from_mappings(
        entry_date=plan.txn.txn_date,
        memo=plan.memo,
        lines_data=plan.lines_data,
        base_currency=plan.base_currency,
        source_type=plan.source_type,
        source_id=plan.txn.id,
        source_identity=f"statement-transaction:{plan.txn.id}",
        decision_anchor=decision_anchor,
        post_immediately=plan.auto_post,
    )


def _posting_error_for_mode(*, auto_post: bool, exc: ValidationError) -> ValueError:
    if auto_post:
        return ValueError(f"Generated entry violates accounting invariants: {exc}")
    return ValueError(f"Generated entry does not balance: {exc}")


def _posting_error(plan: PlannedEntryCommand, exc: ValidationError) -> ValueError:
    return _posting_error_for_mode(auto_post=plan.auto_post, exc=exc)


async def _create_entry_from_txn(
    db: AsyncSession,
    txn: AtomicTransaction,
    *,
    user_id: UUID,
    base_currency: str | None = None,
    auto_post: bool = False,
    source_type: JournalEntrySourceType = JournalEntrySourceType.AUTO_PARSED,
    preloaded_statement: StatementSummary | None = None,
    preloaded_bank_account: AccountLike | None = None,
    fx_rate_provider: ExchangeRateLookup | None = None,
    fx_rate_error: type[Exception] | None = None,
    disposition: DispositionDecision | None = None,
    counter_account: AccountLike | None = None,
    source_decision: TraceRecord | None = None,
    trace_emitter: TraceEmitter | None = None,
    record_evidence: bool = True,
    split_accounts: Sequence[AccountLike] = (),
    named_by_person: bool = False,
) -> JournalEntryLike:
    plan = await _plan_entry_command(
        db,
        txn,
        user_id=user_id,
        base_currency=base_currency,
        auto_post=auto_post,
        source_type=source_type,
        preloaded_statement=preloaded_statement,
        preloaded_bank_account=preloaded_bank_account,
        fx_rate_provider=fx_rate_provider,
        fx_rate_error=fx_rate_error,
        disposition=disposition,
        counter_account=counter_account,
        split_accounts=split_accounts,
        named_by_person=named_by_person,
    )
    try:
        if source_decision is None or trace_emitter is None:
            raise ValidationFailedError("Statement posting requires a source-owned authoritative decision")
        decision_anchor = await authorize_financial_command(
            emitter=trace_emitter,
            user_id=user_id,
            upstream_decision=source_decision,
            entry_date=txn.txn_date,
            memo=plan.memo,
            lines_data=plan.lines_data,
            base_currency=plan.base_currency,
            source_id=txn.id,
        )
        entry = await submit_anchored_journal_entry(
            db,
            user_id=user_id,
            command=_journal_command(plan, decision_anchor),
            base_currency=plan.base_currency,
            trace_repository=trace_emitter.repository,
        )
    except ValidationError as exc:
        raise _posting_error(plan, exc) from exc

    _ = record_evidence
    return entry


async def create_entry_from_txn(
    db: AsyncSession,
    txn: AtomicTransaction,
    *,
    user_id: UUID,
    base_currency: str | None = None,
    auto_post: bool = False,
    source_type: JournalEntrySourceType = JournalEntrySourceType.AUTO_PARSED,
    preloaded_statement: StatementSummary | None = None,
    preloaded_bank_account: AccountLike | None = None,
    fx_rate_provider: ExchangeRateLookup | None = None,
    fx_rate_error: type[Exception] | None = None,
    disposition: DispositionDecision | None = None,
    counter_account: AccountLike | None = None,
    source_decision: TraceRecord | None = None,
    trace_emitter: TraceEmitter | None = None,
    record_evidence: bool = True,
    split_accounts: Sequence[AccountLike] = (),
    named_by_person: bool = False,
) -> JournalEntryLike:
    async def _run() -> JournalEntryLike:
        return await _create_entry_from_txn(
            db,
            txn,
            user_id=user_id,
            base_currency=base_currency,
            auto_post=auto_post,
            source_type=source_type,
            preloaded_statement=preloaded_statement,
            preloaded_bank_account=preloaded_bank_account,
            fx_rate_provider=fx_rate_provider,
            fx_rate_error=fx_rate_error,
            disposition=disposition,
            counter_account=counter_account,
            source_decision=source_decision,
            trace_emitter=trace_emitter,
            record_evidence=record_evidence,
            split_accounts=split_accounts,
            named_by_person=named_by_person,
        )

    if auto_post:
        async with db.begin_nested():
            return await _run()
    return await _run()


@dataclass(frozen=True, slots=True)
class StatementEntryRequest:
    txn: AtomicTransaction
    disposition: DispositionDecision
    counter_account: AccountLike | None
    source_decision: TraceRecord
    source_type: JournalEntrySourceType
    named_by_person: bool = False
    to_confirm: bool = False


async def create_entries_from_txns(
    db: AsyncSession,
    requests: Sequence[StatementEntryRequest],
    *,
    user_id: UUID,
    base_currency: str | None,
    auto_post: bool,
    preloaded_statement: StatementSummary,
    preloaded_bank_account: AccountLike,
    fx_rate_provider: ExchangeRateLookup | None,
    fx_rate_error: type[Exception] | None,
    trace_emitter: TraceEmitter,
) -> list[JournalEntryLike]:
    if not requests:
        return []

    async def create() -> list[JournalEntryLike]:
        plans = [
            await _plan_entry_command(
                db,
                request.txn,
                user_id=user_id,
                base_currency=base_currency,
                auto_post=auto_post,
                source_type=request.source_type,
                preloaded_statement=preloaded_statement,
                preloaded_bank_account=preloaded_bank_account,
                fx_rate_provider=fx_rate_provider,
                fx_rate_error=fx_rate_error,
                disposition=request.disposition,
                counter_account=request.counter_account,
                named_by_person=request.named_by_person,
                to_confirm=request.to_confirm,
            )
            for request in requests
        ]
        try:
            anchors = await authorize_financial_commands_many(
                emitter=trace_emitter,
                user_id=user_id,
                requests=[
                    FinancialCommandRequest(
                        upstream_decision=request.source_decision,
                        entry_date=plan.txn.txn_date,
                        memo=plan.memo,
                        lines_data=plan.lines_data,
                        base_currency=plan.base_currency,
                        source_id=plan.txn.id,
                    )
                    for request, plan in zip(requests, plans, strict=True)
                ],
            )
            return await submit_anchored_journal_entries(
                db,
                user_id=user_id,
                commands=[_journal_command(plan, anchor) for plan, anchor in zip(plans, anchors, strict=True)],
                base_currency=plans[0].base_currency,
                trace_repository=trace_emitter.repository,
            )
        except ValidationError as exc:
            raise _posting_error_for_mode(auto_post=auto_post, exc=exc) from exc

    if auto_post:
        async with db.begin_nested():
            return await create()
    return await create()
