"""Explicit, auditable posting command for an unmatched statement transaction."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import STATEMENT_SOURCE_TYPES, JournalEntrySourceType, TraceEmitter, canonical_json_digest
from src.extraction import (
    AtomicTransactionView,
    DispositionContext,
    DispositionMode,
    DispositionPolicy,
    DispositionStatus,
    EconomicIntent,
    IntentProposal,
    IntentProposalOrigin,
    StatementSummaryView,
    StatementTransaction,
    TransactionDirection,
    assign_statement_account,
    build_disposition_trace_records,
    create_entry_from_txn,
    custody_account_type_of,
    emit_disposition_trace_records,
    find_statement_by_uploaded_doc_ids,
    get_or_create_custody_account,
    list_atomic_txn_source_document_ids,
    lock_effective_atomic_transaction,
    lock_effective_transaction_statements,
)
from src.observability import get_logger
from src.platform import ResourceNotFoundError
from src.ledger import (
    NON_CASH_ASSET_CODES,
    AccountLike,
    AccountType,
    JournalEntryLike,
    get_owned_account_or_none,
    lock_anchored_non_void_entry_for_transaction,
    lock_legacy_unproven_source_entry,
    voided_answers_of_a_person,
)
from src.reconciliation.base import (
    ReviewedDispositionCommand,
    ReviewedDispositionError,
    ReviewedDispositionLeg,
    ReviewedSplitCommand,
)
from src.reconciliation.base.classification_vocabulary import ClassificationStatus
from src.reconciliation.base.repository import RELEASED_BY_VOID
from src.reconciliation.orm.classification import TransactionClassification
from src.reconciliation.orm.reconciliation import ReconciliationMatch, ReconciliationStatus

logger = get_logger(__name__)

# A split leg that moves a balance-sheet account states what moved it on the line, because the transaction as a whole
# has no single intent. The cash-flow report reads this category.
_BALANCE_SHEET_LEG_CATEGORIES = {
    EconomicIntent.LOAN_PRINCIPAL: "LOAN_PRINCIPAL",
    EconomicIntent.CARD_REPAYMENT: "CARD_REPAYMENT",
    EconomicIntent.INVESTMENT_PURCHASE: "INVESTMENT_TRADE",
    EconomicIntent.INVESTMENT_SALE: "INVESTMENT_TRADE",
}


@dataclass(frozen=True, slots=True)
class ReviewedDispositionDependencies:
    """Explicit policy and assurance dependencies supplied by composition."""

    trace_emitter: TraceEmitter
    disposition_policy: DispositionPolicy


def _command_digest(command: ReviewedDispositionCommand | ReviewedSplitCommand) -> str:
    if isinstance(command, ReviewedSplitCommand):
        # The order of the legs is not part of the meaning, so a resend in another order is the same command.
        legs = sorted(
            (
                str(leg.account_id),
                leg.intent.value,
                str(leg.amount.quantize(Decimal("0.01"))),
                leg.category.strip() if leg.category else "",
            )
            for leg in command.legs
        )
        return canonical_json_digest({"schema_version": "1", "legs": legs, "rationale": command.rationale.strip()})
    payload = {
        "schema_version": "1",
        "intent": command.intent.value,
        "counter_account_id": str(command.counter_account_id),
        "category": command.category.strip() if command.category else None,
        "rationale": command.rationale.strip(),
    }
    return canonical_json_digest(payload)


def _statement_transaction(txn: AtomicTransactionView) -> StatementTransaction:
    return StatementTransaction(
        transaction_id=txn.id,
        transaction_date=txn.txn_date,
        amount=txn.amount,
        currency=txn.currency,
        direction=txn.direction,
        description=txn.description,
    )


async def ensure_statement_cash_account(
    db: AsyncSession,
    *,
    statement: StatementSummaryView,
    fallback_currency: str,
    user_id: UUID,
) -> AccountLike:
    """Return the cash account of a statement. Map one when it has none or names a securities account."""
    institution = (statement.institution or "").strip() or "Statement Account"
    if statement.account_id is not None:
        existing = await get_owned_account_or_none(
            db, user_id=user_id, account_id=statement.account_id, for_key_share=True
        )
        if existing is not None:
            if (existing.code or "").strip().upper() not in NON_CASH_ASSET_CODES:
                return existing
            # A brokerage statement that is mapped to its securities account. Its cash goes to a cash account.
            if not statement.account_last4:
                institution = f"{institution} Cash"
    bank_account = await get_or_create_custody_account(
        db,
        user_id=user_id,
        institution=institution,
        account_last4=statement.account_last4,
        currency=(statement.currency or fallback_currency or "SGD").strip().upper(),
        account_type=await custody_account_type_of(db, statement),
        description=f"Created from reviewed disposition on statement {statement.id}",
    )
    await assign_statement_account(db, statement, bank_account.id, by_person=False)
    return bank_account


async def _ensure_statement_custody_account(
    db: AsyncSession,
    *,
    txn: AtomicTransactionView,
    user_id: UUID,
) -> None:
    doc_ids = await list_atomic_txn_source_document_ids(db, txn)
    statement = await find_statement_by_uploaded_doc_ids(db, user_id, doc_ids)
    if statement is None:
        return
    await ensure_statement_cash_account(db, statement=statement, fallback_currency=txn.currency, user_id=user_id)


async def _find_existing_entry(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
) -> JournalEntryLike | None:
    # A source id by itself is historical metadata, not a proof that the
    # reviewed financial command was accepted. Only the generic anchored
    # writer can establish this command target.
    return await lock_anchored_non_void_entry_for_transaction(
        db,
        user_id=user_id,
        transaction_id=transaction_id,
    )


async def _find_legacy_source_entry(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
) -> JournalEntryLike | None:
    """Find historical source metadata that must be corrected before re-posting."""
    return await lock_legacy_unproven_source_entry(
        db,
        user_id=user_id,
        transaction_id=transaction_id,
        source_types=STATEMENT_SOURCE_TYPES,
    )


async def _lock_txn_statements(db: AsyncSession, *, user_id: UUID, transaction_id: UUID) -> None:
    """Acquire StatementSummary locks before AtomicTransaction to keep global lock order (#3055)."""
    await lock_effective_transaction_statements(db, user_id, transaction_id)


async def _counter_account(db: AsyncSession, *, user_id: UUID, account_id: UUID, currency: str) -> AccountLike:
    account = await get_owned_account_or_none(db, user_id=user_id, account_id=account_id, for_key_share=True)
    if account is None:
        raise ReviewedDispositionError("Counter account not found")
    if not account.is_active:
        raise ReviewedDispositionError("Counter account must be active")
    if account.currency != currency:
        raise ReviewedDispositionError("Counter account currency must match the transaction currency")
    return account


def _proposal(intent: EconomicIntent, category: str | None, command_digest: str) -> IntentProposal:
    return IntentProposal(
        schema_version="1",
        policy_version="reviewed-disposition-v1",
        origin=IntentProposalOrigin.MANUAL_ADJUDICATION,
        intent=intent,
        category=category.strip() if category else None,
        confidence=None,
        evidence=(f"reviewed-command:{command_digest}",),
    )


def _leg_category(leg: ReviewedDispositionLeg) -> str | None:
    derived = _BALANCE_SHEET_LEG_CATEGORIES.get(leg.intent)
    if derived is None:
        return leg.category
    if leg.category is not None:
        raise ReviewedDispositionError("Only income, expense, refund and interest legs take a category")
    return derived


async def submit_reviewed_disposition(
    db: AsyncSession,
    *,
    transaction_id: UUID,
    user_id: UUID,
    command: ReviewedDispositionCommand | ReviewedSplitCommand,
    dependencies: ReviewedDispositionDependencies,
    base_currency: str | None = None,
    make_room: Callable[[], Awaitable[None]] | None = None,
) -> JournalEntryLike:
    """Append one reviewed causal decision and post its single source entry.

    The counter side is one account, or the legs of a split. A row whose entry was voided can be decided again,
    with the same answer or another one. ``make_room`` voids what the books have for the row; without it, a row that
    has an entry is refused.

    Follows the global lock order: StatementSummary -> AtomicTransaction ->
    ReconciliationMatch -> Account (FOR KEY SHARE on Account so concurrent
    postings to one shared counter account never deadlock, #3055).
    """
    await lock_effective_transaction_statements(db, user_id, transaction_id)
    txn = await lock_effective_atomic_transaction(db, user_id, transaction_id)
    if txn is None:
        raise ResourceNotFoundError("Transaction not found")

    # Rejected history remains evidence, but cannot block an explicit new human
    # decision. Only a current non-rejected match owns the active review workflow.
    matched_result = await db.execute(
        select(ReconciliationMatch.status)
        .where(
            ReconciliationMatch.atomic_txn_id == txn.id,
            ReconciliationMatch.status.notin_((ReconciliationStatus.REJECTED, ReconciliationStatus.SUPERSEDED)),
            ReconciliationMatch.superseded_by_id.is_(None),
        )
        .with_for_update()
    )
    # A suggestion that nobody has answered holds an entry that may be of another row.
    current = set(matched_result.scalars())
    if ReconciliationStatus.PENDING_REVIEW in current or (current and make_room is None):
        raise ReviewedDispositionError("Transaction already has a reconciliation match")

    command_digest = _command_digest(command)
    split_accounts: list[AccountLike] = []
    counter_account: AccountLike | None = None
    if isinstance(command, ReviewedSplitCommand):
        total = sum((leg.amount for leg in command.legs), Decimal("0"))
        if total != txn.amount:
            raise ReviewedDispositionError(
                f"Split amounts add up to {total:.2f}, not the transaction amount {txn.amount:.2f}"
            )
        legs = []
        for leg in command.legs:
            account = await _counter_account(db, user_id=user_id, account_id=leg.account_id, currency=txn.currency)
            split_accounts.append(account)
            context = DispositionContext(counter_account_id=account.id, counter_account_type=account.type.value)
            legs.append((_proposal(leg.intent, _leg_category(leg), command_digest), context, leg.amount))
        decision = dependencies.disposition_policy.decide_split(
            _statement_transaction(txn), legs=legs, mode=DispositionMode.ENFORCE
        )
        proposal = _proposal(decision.intent, None, command_digest)
    else:
        counter_account = await _counter_account(
            db, user_id=user_id, account_id=command.counter_account_id, currency=txn.currency
        )
        proposal = _proposal(command.intent, command.category, command_digest)
        decision = dependencies.disposition_policy.decide(
            _statement_transaction(txn),
            proposal=proposal,
            context=DispositionContext(
                counter_account_id=counter_account.id,
                counter_account_type=counter_account.type.value,
            ),
            mode=DispositionMode.ENFORCE,
        )
    if decision.status is not DispositionStatus.AUTHORITATIVE or not decision.should_apply:
        if decision.reason_code == "intent_counter_account_conflict":
            raise ReviewedDispositionError("Reviewed intent is incompatible with the counter-account type")
        raise ReviewedDispositionError(f"Reviewed disposition is not postable: {decision.reason_code}")

    occurred_at = datetime.now(UTC)
    execution_id = f"reviewed-disposition:{txn.id}:{command_digest}"
    candidate_record, _invariant_record, _guard_record, disposition_record = build_disposition_trace_records(
        user_id=user_id,
        execution_id=execution_id,
        occurred_at=occurred_at,
        transaction=_statement_transaction(txn),
        proposal=proposal,
        decision=decision,
    )
    current_decision = await dependencies.trace_emitter.repository.current_decision(
        disposition_record.scope,
        disposition_record.lineage,
    )
    if current_decision is not None:
        current_parents = []
        for parent_id in current_decision.parent_ids:
            current_parents.append(await dependencies.trace_emitter.repository.get(current_decision.scope, parent_id))
        manual_observation = next(
            (
                parent
                for parent in current_parents
                if parent is not None
                and parent.assertion.kind == "economic_intent"
                and parent.authority.provenance == "manual"
            ),
            None,
        )
        if manual_observation is not None:
            existing_entry = await _find_existing_entry(db, user_id=user_id, transaction_id=txn.id)
            if existing_entry is not None:
                if manual_observation.evidence_manifest_digest == candidate_record.evidence_manifest_digest:
                    return existing_entry
                if make_room is None:
                    raise ReviewedDispositionError(
                        "Reviewed disposition is incompatible with the already-recorded decision"
                    )
            elif await _find_legacy_source_entry(db, user_id=user_id, transaction_id=txn.id):
                raise ReviewedDispositionError(
                    "A legacy unanchored source journal entry must be corrected or voided before review"
                )
            # The entry of the recorded decision was voided. This is a new decision, and it supersedes the old one.

    if make_room is not None:
        await make_room()
    if await _find_existing_entry(db, user_id=user_id, transaction_id=txn.id):
        raise ReviewedDispositionError("A source journal entry already exists; reconcile that entry instead")
    if await _find_legacy_source_entry(db, user_id=user_id, transaction_id=txn.id):
        raise ReviewedDispositionError(
            "A legacy unanchored source journal entry must be corrected or voided before review"
        )

    emitted_records = await emit_disposition_trace_records(
        emitter=dependencies.trace_emitter,
        user_id=user_id,
        execution_id=execution_id,
        occurred_at=occurred_at,
        transaction=_statement_transaction(txn),
        proposal=proposal,
        decision=decision,
    )

    await _ensure_statement_custody_account(db, txn=txn, user_id=user_id)

    try:
        from src.platform import require_base_currency

        return await create_entry_from_txn(
            db,
            txn,
            user_id=user_id,
            base_currency=require_base_currency(base_currency),
            auto_post=True,
            source_type=JournalEntrySourceType.USER_CONFIRMED,
            disposition=decision,
            counter_account=counter_account,
            split_accounts=split_accounts,
            named_by_person=True,
            source_decision=emitted_records[-1],
            trace_emitter=dependencies.trace_emitter,
        )
    except ValueError as exc:
        raise ReviewedDispositionError(str(exc)) from exc


def _intent_of_leg(account_type: AccountType, category: str | None, direction: TransactionDirection) -> EconomicIntent:
    """The meaning of a booked leg. The account, the category and the direction of the row say it."""
    incoming = direction == TransactionDirection.IN
    if account_type is AccountType.INCOME:
        return EconomicIntent.INCOME
    if account_type is AccountType.EXPENSE:
        return EconomicIntent.EXPENSE_REFUND if incoming else EconomicIntent.EXPENSE
    if category == "INVESTMENT_TRADE":
        return EconomicIntent.INVESTMENT_SALE if incoming else EconomicIntent.INVESTMENT_PURCHASE
    named = {category: intent for intent, category in _BALANCE_SHEET_LEG_CATEGORIES.items()}
    return named.get(category or "", EconomicIntent.TRANSFER)


async def book_as_a_person_decided(
    db: AsyncSession,
    *,
    user_id: UUID,
    transactions: Sequence[AtomicTransactionView],
    dependencies: ReviewedDispositionDependencies,
    base_currency: str,
) -> set[UUID]:
    """Book again the rows whose entry, named by a person, went with a statement that was removed or rejected.

    A row is left alone when a person voided that entry, or gave the row another category since.
    """
    answers = await voided_answers_of_a_person(db, user_id=user_id, source_ids=[txn.id for txn in transactions])
    if not answers:
        return set()
    voided_by_a_person = {
        UUID(entry_id)
        for entry_ids in await db.scalars(
            select(ReconciliationMatch.journal_entry_ids).where(
                ReconciliationMatch.atomic_txn_id.in_(answers),
                ReconciliationMatch.score_breakdown.has_key(RELEASED_BY_VOID),
            )
        )
        for entry_id in entry_ids
    }
    corrected_at = {
        row: last
        for row, last in await db.execute(
            select(TransactionClassification.atomic_txn_id, func.max(TransactionClassification.updated_at))
            .where(
                TransactionClassification.atomic_txn_id.in_(answers),
                TransactionClassification.status == ClassificationStatus.APPLIED,
                TransactionClassification.tags["corrected_by_user"].astext == "true",
            )
            .group_by(TransactionClassification.atomic_txn_id)
        )
    }
    booked: set[UUID] = set()
    for txn in transactions:
        answer = answers.get(txn.id)
        if answer is None or answer.entry_id in voided_by_a_person:
            continue
        if txn.id in corrected_at and corrected_at[txn.id] > answer.booked_at:
            continue
        legs = []
        for account_id, account_type, amount, category in answer.legs:
            intent = _intent_of_leg(account_type, category, txn.direction)
            stated = None if intent in _BALANCE_SHEET_LEG_CATEGORIES and len(answer.legs) > 1 else category
            legs.append(ReviewedDispositionLeg(account_id=account_id, intent=intent, amount=amount, category=stated))
        rationale = "As decided before the statement was removed or rejected"
        command: ReviewedDispositionCommand | ReviewedSplitCommand
        if len(legs) > 1:
            command = ReviewedSplitCommand(legs=tuple(legs), rationale=rationale)
        else:
            command = ReviewedDispositionCommand(legs[0].intent, legs[0].account_id, legs[0].category, rationale)
        try:
            async with db.begin_nested():
                await submit_reviewed_disposition(
                    db,
                    transaction_id=txn.id,
                    user_id=user_id,
                    command=command,
                    dependencies=dependencies,
                    base_currency=base_currency,
                )
        except ReviewedDispositionError as exc:
            logger.info("A person's earlier decision cannot be booked again", transaction_id=txn.id, reason=str(exc))
            continue
        booked.add(txn.id)
    return booked
