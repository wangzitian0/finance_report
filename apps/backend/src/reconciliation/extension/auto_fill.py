"""Reconciliation-owned auto-fill and named-transfer disposition orchestration."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import (
    JournalEntrySourceType,
    SqlTraceRecordRepository,
    TraceDecisionPolicyRegistry,
    TraceEmitter,
    TraceRecord,
    TraceScope,
)
from src.config import settings
from src.extraction import (
    ActiveRunExists,
    AtomicTransactionView,
    BankStatementStatus,
    DispositionContext,
    DispositionMode,
    DispositionPolicy,
    DispositionStatus,
    EconomicIntent,
    IntentProposal,
    IntentProposalOrigin,
    StatementEntryRequest,
    StatementSummaryView,
    StatementTransaction,
    TransactionDirection,
    build_disposition_trace_records,
    create_entries_from_txns,
    emit_disposition_trace_records,
    extraction_trace_policy_registry,
    get_active_run,
    legacy_entry_txn_ids,
    list_effective_atomic_transactions,
    lock_effective_atomic_transactions,
    lock_effective_transactions_statements_many,
    lock_statement_for_run,
    posted_entry_txn_ids,
    resolve_statement_transactions,
    statement_disposition_policy_for_user,
)
from src.identity import get_effective_base_currency
from src.ledger import (
    AccountLike,
    AccountNature,
    AccountType,
    account_service,
    ledger_trace_policy_registry,
    list_accounts_by_ids,
)
from src.observability import get_logger
from src.portfolio import find_matching_posted_investment_trade_entry_id, has_matching_posted_investment_trade
from src.reconciliation.base import ReviewedDispositionCommand, ReviewedDispositionError
from src.reconciliation.base.stand_in import (
    accepted_suggestion_rationale,
    command_digest,
    default_fill_terms,
    disposition_execution_id,
)
from src.reconciliation.extension.counterpart import replace_stand_in_bookings, rows_beside_a_persons_booking
from src.reconciliation.extension.disposition_orchestrator import (
    NamedTransfer,
    anchor_matched_investment_trades,
    applied_rows_the_policy_accepts,
    post_named_transfer_legs,
)
from src.reconciliation.extension.matching import acquire_matching_run_lock, match_rows_with_booked_entries
from src.reconciliation.extension.repository import (
    SqlReconciliationRepository,
    posted_statement_source_ids,
    rows_awaiting_a_match_decision,
    void_released_txn_ids,
)
from src.reconciliation.extension.reviewed_disposition import (
    ReviewedDispositionDependencies,
    ensure_statement_cash_account,
)
from src.reconciliation.extension.transaction_classification import (
    ClassificationSuggestion,
    balance_sheet_booking,
    classification_suggestions,
    settle_drafts_after_posting_many,
)
from src.reconciliation.orm.reconciliation import ReconciliationMatch, ReconciliationStatus

logger = get_logger(__name__)


def _compose_trace_emitter(db: AsyncSession) -> TraceEmitter:
    policies = TraceDecisionPolicyRegistry(
        (*extraction_trace_policy_registry().policies, *ledger_trace_policy_registry().policies)
    )
    return TraceEmitter(SqlTraceRecordRepository(db, policies))


def _compose_reviewed_disposition_dependencies(db: AsyncSession) -> ReviewedDispositionDependencies:
    return ReviewedDispositionDependencies(
        trace_emitter=_compose_trace_emitter(db),
        disposition_policy=DispositionPolicy(),
    )


def _active_matching_account(
    accounts_by_id: dict[UUID, Any],
    account_id: UUID | None,
    currency: str,
    expected_type: AccountType | None = None,
) -> AccountLike | None:
    if account_id is None:
        return None
    acc = accounts_by_id.get(account_id)
    if acc is None or not acc.is_active or acc.currency != currency:
        return None
    if expected_type is not None and acc.type != expected_type:
        return None
    return acc


async def _get_or_create_default_counter_account(
    db: AsyncSession,
    user_id: UUID,
    account_type: AccountType,
    currency: str,
    *,
    nature: AccountNature | None,
    name: str | None = None,
    code: str | None = None,
) -> AccountLike:
    return await account_service.get_or_create_default_account(
        db,
        user_id=user_id,
        account_type=account_type,
        currency=currency,
        name=name,
        code=code,
        nature=nature,
    )


async def _list_statement_unmatched_txns(db: AsyncSession, statement: StatementSummaryView, user_id: UUID) -> list[Any]:
    candidates = await list_effective_atomic_transactions(
        db,
        user_id,
        statement_id=statement.id,
        exclude_subqueries=(posted_statement_source_ids(user_id),),
        order_by="id",
    )
    if not candidates:
        return []
    candidate_ids = [txn.id for txn in candidates]
    matched_ids = set(
        (
            await db.execute(
                select(ReconciliationMatch.atomic_txn_id).where(
                    ReconciliationMatch.atomic_txn_id.in_(candidate_ids),
                    ReconciliationMatch.status.notin_((ReconciliationStatus.REJECTED, ReconciliationStatus.SUPERSEDED)),
                    ReconciliationMatch.superseded_by_id.is_(None),
                    ReconciliationMatch.atomic_txn_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    return [txn for txn in candidates if txn.id not in matched_ids]


def _suggestion_rationale(suggestion: ClassificationSuggestion) -> str:
    if suggestion.corrected:
        return f"Category corrected by the user: {suggestion.category}"
    return accepted_suggestion_rationale(suggestion.category, suggestion.confidence)


async def _balance_sheet_disposition_for(
    db: AsyncSession,
    user_id: UUID,
    txn: AtomicTransactionView,
    suggestion: ClassificationSuggestion,
    *,
    suggested_accounts: dict[UUID, Any] | None = None,
    accounts_cache: dict[tuple[AccountType, str, str | None], AccountLike] | None = None,
) -> tuple[EconomicIntent, AccountLike, str, str] | None:
    booking = balance_sheet_booking(suggestion.category, txn.direction, txn.currency)
    if booking is None:
        return None
    intent, account_type, name, nature = booking
    if suggestion.booking == "investment_trade" and await has_matching_posted_investment_trade(
        db,
        user_id,
        txn_date=txn.txn_date,
        currency=txn.currency,
        direction=txn.direction,
        amount=txn.amount,
    ):
        return None
    if suggested_accounts is None:
        accounts = (
            await list_accounts_by_ids(db, user_id=user_id, account_ids={suggestion.account_id})
            if suggestion.account_id is not None
            else {}
        )
    else:
        accounts = suggested_accounts
    account = _active_matching_account(accounts, suggestion.account_id, txn.currency, account_type)
    if account is None:
        if accounts_cache is not None:
            cache_key = (account_type, txn.currency, name)
            if cache_key not in accounts_cache:
                accounts_cache[cache_key] = await _get_or_create_default_counter_account(
                    db, user_id, account_type, txn.currency, name=name, nature=nature
                )
            account = accounts_cache[cache_key]
        else:
            account = await _get_or_create_default_counter_account(
                db, user_id, account_type, txn.currency, name=name, nature=nature
            )
    return intent, account, suggestion.category, _suggestion_rationale(suggestion)


def _statement_transaction(txn: AtomicTransactionView) -> StatementTransaction:
    return StatementTransaction(
        transaction_id=txn.id,
        transaction_date=txn.txn_date,
        amount=txn.amount,
        currency=txn.currency,
        direction=txn.direction,
        description=txn.description,
    )


async def post_and_settle_named_transfers(
    db: AsyncSession,
    user_id: UUID,
    named: Sequence[NamedTransfer],
    suggestions: dict[UUID, ClassificationSuggestion],
    *,
    default_accepted_by: str | None = None,
    base_currency: str | None = None,
) -> int:
    if not named:
        return 0
    resolved_base = (base_currency or await get_effective_base_currency(db, user_id=user_id)).upper()
    if default_accepted_by is not None:
        accepted_lit: Literal["user", "system"] = "system" if default_accepted_by == "system" else "user"
        legs = await post_named_transfer_legs(
            db, user_id=user_id, named=list(named), accepted_by=accepted_lit, base_currency=resolved_base
        )
    else:
        legs = await post_named_transfer_legs(db, user_id=user_id, named=list(named), base_currency=resolved_base)
    classification_ids = {item.transaction.id: suggestions[item.transaction.id].classification_id for item in named}
    chosen_by_user = {item.transaction.id for item in named if item.decided_by_user}
    settlements: list[tuple[UUID, UUID | None, Literal["user", "system"]]] = []
    for leg in legs:
        accepted_by: Literal["user", "system"] = (
            "system" if default_accepted_by == "system" and leg.atomic_txn_id not in chosen_by_user else "user"
        )
        settlements.append((leg.atomic_txn_id, classification_ids.get(leg.atomic_txn_id), accepted_by))
    await settle_drafts_after_posting_many(db, settlements)
    return len(legs)


async def post_named_transfers_for_user(
    db: AsyncSession, user_id: UUID, transactions: Sequence[AtomicTransactionView]
) -> int:
    suggestions = await classification_suggestions(db, [txn.id for txn in transactions])
    named = [
        NamedTransfer(
            transaction=txn,
            category=s.category,
            score=s.confidence,
            decided_by_user=s.corrected,
        )
        for txn in transactions
        if (s := suggestions.get(txn.id)) is not None and s.booking == "processing_leg"
    ]
    return await post_and_settle_named_transfers(db, user_id, named, suggestions, default_accepted_by="system")


@dataclass(frozen=True, slots=True)
class _PlannedAutoFillItem:
    txn: AtomicTransactionView
    counter_account: AccountLike
    accepted_id: UUID | None
    proposal: IntentProposal
    decision: Any
    execution_id: str
    statement_txn: StatementTransaction
    trace_bundle: tuple[TraceRecord, ...]


async def _emit_batch_disposition_traces(
    *,
    emitter: TraceEmitter,
    user_id: UUID,
    occurred_at: datetime,
    items: Sequence[_PlannedAutoFillItem],
) -> list[tuple[TraceRecord, ...]]:
    if not items:
        return []
    scope = TraceScope.tenant(user_id)
    all_lineages = [lin for item in items for lin in (item.trace_bundle[2].lineage, item.trace_bundle[3].lineage)]
    heads = await emitter.repository.lineages_with_decision_head(scope, all_lineages)
    uses = Counter(all_lineages)
    fresh = [
        idx
        for idx, item in enumerate(items)
        if item.trace_bundle[2].lineage not in heads
        and item.trace_bundle[3].lineage not in heads
        and uses[item.trace_bundle[2].lineage] == uses[item.trace_bundle[3].lineage] == 1
    ]
    results: dict[int, tuple[TraceRecord, ...]] = {}
    if fresh:
        emitted = await emitter.emit_many([rec for idx in fresh for rec in items[idx].trace_bundle])
        for pos, idx in enumerate(fresh):
            results[idx] = tuple(emitted[pos * 4 : (pos + 1) * 4])
    for idx, item in enumerate(items):
        if idx not in results:
            results[idx] = await emit_disposition_trace_records(
                emitter=emitter,
                user_id=user_id,
                execution_id=item.execution_id,
                occurred_at=occurred_at,
                transaction=item.statement_txn,
                proposal=item.proposal,
                decision=item.decision,
            )
    return [results[i] for i in range(len(items))]


async def auto_fill_default_statement_dispositions(
    db: AsyncSession, statement: StatementSummaryView, user_id: UUID
) -> int:
    """Accept draft AI suggestions and fill general counter accounts for the rest without calling an LLM."""
    if await lock_statement_for_run(db, statement.id, user_id, allowed=frozenset(BankStatementStatus)) is None:
        return 0
    active_run = await get_active_run(db, statement.id)
    if active_run is not None:
        raise ActiveRunExists(active_run.id)
    # A matching run takes its lock and then the rows. Take it before the rows are read or locked: after a run that
    # is under way, this reads what the run decided, and holds no row that the run waits for.
    await acquire_matching_run_lock(db, user_id=user_id)
    unmatched_txns = await _list_statement_unmatched_txns(db, statement, user_id)
    if not unmatched_txns:
        return 0

    # Global #3055 lock order step 1b & 2: additional StatementSummary rows -> AtomicTransaction in UUID order.
    await lock_effective_transactions_statements_many(db, user_id, unmatched_txns)
    txn_ids = [txn.id for txn in unmatched_txns]
    locked_txns = await lock_effective_atomic_transactions(db, user_id, txn_ids)
    unmatched_txns = [locked_txns[txn.id] for txn in unmatched_txns if txn.id in locked_txns]
    if not unmatched_txns:
        return 0
    base_currency = (await get_effective_base_currency(db, user_id=user_id)).upper()
    # Before a row is filled, look for its money in the books (the rows are locked by now).
    matched = await match_rows_with_booked_entries(
        db, user_id=user_id, transactions=unmatched_txns, currency=base_currency
    )
    # While a row of the statement waits for that decision, nothing is filled: the entry may turn out to be
    # another row's, and a row posted beside the suggestion would then be booked twice.
    statement_txn_ids = [txn.id for txn in await resolve_statement_transactions(db, statement)]
    if await rows_awaiting_a_match_decision(db, user_id, statement_txn_ids):
        return 0
    found = {match.atomic_txn_id for match in matched}
    # Only a person's decision posts a row that a void released: a default category would be a guess. The comparison
    # above still reads it, because the person's own entry may be what replaced the voided one.
    released = await void_released_txn_ids(db, [txn.id for txn in unmatched_txns])
    unmatched_txns = [txn for txn in unmatched_txns if txn.id not in found | released]
    if not unmatched_txns:
        return 0
    txn_ids = [txn.id for txn in unmatched_txns]

    # Global #3055 lock order step 3: active ReconciliationMatch rows.
    matched_row = (
        await db.execute(
            select(ReconciliationMatch.atomic_txn_id)
            .where(
                ReconciliationMatch.atomic_txn_id.in_(txn_ids),
                ReconciliationMatch.status.notin_((ReconciliationStatus.REJECTED, ReconciliationStatus.SUPERSEDED)),
                ReconciliationMatch.superseded_by_id.is_(None),
            )
            .order_by(ReconciliationMatch.id)
            .with_for_update()
        )
    ).first()
    if matched_row is not None:
        raise ReviewedDispositionError("Transaction already has a reconciliation match")

    dependencies = _compose_reviewed_disposition_dependencies(db)
    suggestions = await classification_suggestions(db, txn_ids)
    left_to_posting = await applied_rows_the_policy_accepts(
        db,
        unmatched_txns,
        mode=DispositionMode(settings.statement_disposition_mode),
        policy=await statement_disposition_policy_for_user(db, user_id),
    )

    candidate_account_ids = {s.account_id for s in suggestions.values() if s.account_id is not None}
    suggested_accounts = await list_accounts_by_ids(db, user_id=user_id, account_ids=candidate_account_ids)

    accounts_cache: dict[tuple[AccountType, str, str | None], AccountLike] = {}
    named_transfers: list[NamedTransfer] = []
    matched_trade_anchors: list[tuple[AtomicTransactionView, int, UUID]] = []
    skipped_settlements: list[tuple[UUID, UUID | None, Literal["user", "system"]]] = []
    candidate_rows: list[tuple[AtomicTransactionView, Any, AccountLike, str, str, UUID | None]] = []

    for txn in unmatched_txns:
        if txn.id in left_to_posting:
            continue
        suggestion = suggestions.get(txn.id)
        if suggestion is not None and suggestion.booking == "processing_leg":
            named_transfers.append(
                NamedTransfer(
                    transaction=txn,
                    category=suggestion.category,
                    score=suggestion.confidence,
                    decided_by_user=suggestion.corrected,
                )
            )
            continue

        accepted: tuple[EconomicIntent, AccountLike, str, str] | None = None
        if suggestion is not None and suggestion.non_pnl:
            if suggestion.booking == "investment_trade":
                matched_entry_id = await find_matching_posted_investment_trade_entry_id(
                    db,
                    user_id,
                    txn_date=txn.txn_date,
                    currency=txn.currency,
                    direction=txn.direction,
                    amount=txn.amount,
                )
                if matched_entry_id is not None:
                    matched_trade_anchors.append((txn, suggestion.confidence or 90, matched_entry_id))
                    skipped_settlements.append((txn.id, suggestion.classification_id, "system"))
                    continue
            accepted = await _balance_sheet_disposition_for(
                db,
                user_id,
                txn,
                suggestion,
                suggested_accounts=suggested_accounts,
                accounts_cache=accounts_cache,
            )
            if accepted is None:
                named_transfers.append(
                    NamedTransfer(
                        transaction=txn,
                        category=suggestion.category,
                        score=suggestion.confidence,
                        decided_by_user=suggestion.corrected,
                    )
                )
                continue
        elif suggestion is not None:
            account = _active_matching_account(suggested_accounts, suggestion.account_id, txn.currency)
            if account is not None:
                if account.type is AccountType.INCOME and txn.direction == TransactionDirection.IN:
                    accepted = (EconomicIntent.INCOME, account, suggestion.category, _suggestion_rationale(suggestion))
                elif account.type is AccountType.EXPENSE and txn.direction == TransactionDirection.OUT:
                    accepted = (EconomicIntent.EXPENSE, account, suggestion.category, _suggestion_rationale(suggestion))

        if accepted is not None:
            intent, counter_account, category, rationale = accepted
            accepted_id = suggestion.classification_id if suggestion else None
        else:
            intent, category, rationale = default_fill_terms(txn.direction)
            account_type = AccountType.EXPENSE if txn.direction == TransactionDirection.OUT else AccountType.INCOME
            cache_key = (account_type, txn.currency, None)
            if cache_key not in accounts_cache:
                accounts_cache[cache_key] = await _get_or_create_default_counter_account(
                    db, user_id, account_type, txn.currency, nature=None
                )
            counter_account = accounts_cache[cache_key]
            accepted_id = (
                suggestion.classification_id if suggestion and suggestion.booking == "processing_leg" else None
            )

        candidate_rows.append((txn, intent, counter_account, category, rationale, accepted_id))

    # Global #3055 lock order step 4: lock all referenced Accounts in sorted UUID order FOR KEY SHARE.
    account_ids_to_lock = {counter_account.id for _txn, _intent, counter_account, *_ in candidate_rows}
    if statement.account_id is not None:
        account_ids_to_lock.add(statement.account_id)
    locked_accounts = await list_accounts_by_ids(
        db, user_id=user_id, account_ids=account_ids_to_lock, for_key_share=True
    )

    # A person's booking of the same money on the named account wins: the row leaves its own account and waits in
    # Processing, unexplained, so that the statement is still posted.
    live = await posted_entry_txn_ids(db, user_id, [txn.id for txn, *_rest in candidate_rows])
    held_back = await rows_beside_a_persons_booking(
        db,
        user_id=user_id,
        postings=[(txn, account) for txn, _intent, account, *_rest in candidate_rows if txn.id not in live],
        traces=dependencies.trace_emitter.repository,
    )
    waiting_count = await post_and_settle_named_transfers(
        db,
        user_id,
        [
            NamedTransfer(
                transaction=txn,
                category=suggestions[txn.id].category,
                score=suggestions[txn.id].confidence,
                decided_by_user=suggestions[txn.id].corrected,
            )
            for txn, *_rest in candidate_rows
            if txn.id in held_back
        ],
        suggestions,
        base_currency=base_currency,
    )
    if held_back:
        # A row that got no leg is filled as its suggestion says: a held statement is worse than the money twice.
        waiting = await SqlReconciliationRepository(db).transactions_with_a_match(list(held_back))
        candidate_rows = [row for row in candidate_rows if row[0].id not in waiting]
        if len(waiting) < len(held_back):
            logger.warning(
                "A row could not wait in Processing beside a person's booking: its account holds the money twice",
                statement_id=str(statement.id),
                rows=len(held_back) - len(waiting),
            )

    occurred_at = datetime.now(UTC)
    planned_items: list[_PlannedAutoFillItem] = []
    for txn, intent, counter_account, category, rationale, accepted_id in candidate_rows:
        locked_counter = locked_accounts.get(counter_account.id, counter_account)
        if not locked_counter.is_active:
            raise ReviewedDispositionError("Counter account must be active")
        if locked_counter.currency != txn.currency:
            raise ReviewedDispositionError("Counter account currency must match the transaction currency")
        command = ReviewedDispositionCommand(
            intent=intent, counter_account_id=locked_counter.id, category=category, rationale=rationale
        )
        digest = command_digest(command)
        proposal = IntentProposal(
            schema_version="1",
            policy_version="reviewed-disposition-v1",
            origin=IntentProposalOrigin.MANUAL_ADJUDICATION,
            intent=command.intent,
            category=command.category.strip() if command.category else None,
            confidence=None,
            evidence=(f"reviewed-command:{digest}",),
        )
        stxn = _statement_transaction(txn)
        decision = dependencies.disposition_policy.decide(
            stxn,
            proposal=proposal,
            context=DispositionContext(
                counter_account_id=locked_counter.id,
                counter_account_type=locked_counter.type.value,
            ),
            mode=DispositionMode.ENFORCE,
        )
        if decision.status is not DispositionStatus.AUTHORITATIVE or not decision.should_apply:
            if decision.reason_code == "intent_counter_account_conflict":
                raise ReviewedDispositionError("Reviewed intent is incompatible with the counter-account type")
            raise ReviewedDispositionError(f"Reviewed disposition is not postable: {decision.reason_code}")

        execution_id = disposition_execution_id(txn.id, command)
        trace_bundle = build_disposition_trace_records(
            user_id=user_id,
            execution_id=execution_id,
            occurred_at=occurred_at,
            transaction=stxn,
            proposal=proposal,
            decision=decision,
        )
        planned_items.append(
            _PlannedAutoFillItem(
                txn=txn,
                counter_account=locked_counter,
                accepted_id=accepted_id,
                proposal=proposal,
                decision=decision,
                execution_id=execution_id,
                statement_txn=stxn,
                trace_bundle=trace_bundle,
            )
        )

    new_items: list[_PlannedAutoFillItem] = []
    idempotent_settlements: list[tuple[UUID, UUID | None, Literal["user", "system"]]] = []
    if planned_items:
        repo = dependencies.trace_emitter.repository
        scope = TraceScope.tenant(user_id)
        existing_decisions = await repo.current_decisions(
            scope, [item.trace_bundle[3].lineage for item in planned_items]
        )
        for item in planned_items:
            current_decision = existing_decisions.get(item.trace_bundle[3].lineage)
            if current_decision is not None:
                parents = await repo.get_many(scope, current_decision.parent_ids)
                manual_observation = next(
                    (
                        parent
                        for parent in parents.values()
                        if parent.assertion.kind == "economic_intent" and parent.authority.provenance == "manual"
                    ),
                    None,
                )
                if manual_observation is not None:
                    if manual_observation.evidence_manifest_digest != item.trace_bundle[0].evidence_manifest_digest:
                        raise ReviewedDispositionError(
                            "Reviewed disposition is incompatible with the already-recorded decision"
                        )
                    # The system voids the entry of a row when a statement is rejected, or when another account's
                    # entry held the row's money and is gone. The same decision then posts the row again.
                    if item.txn.id in live:
                        idempotent_settlements.append((item.txn.id, item.accepted_id, "user"))
                        continue
            new_items.append(item)

        if new_items:
            new_txn_ids = [item.txn.id for item in new_items]
            if await posted_entry_txn_ids(db, user_id, new_txn_ids):
                raise ReviewedDispositionError("A source journal entry already exists; reconcile that entry instead")
            if await legacy_entry_txn_ids(db, user_id, new_txn_ids):
                raise ReviewedDispositionError(
                    "A legacy unanchored source journal entry must be corrected or voided before review"
                )

    # Atomic savepoint guarantees K/N failure zero-residue rollback across custody, trace, ledger, and drafts.
    async with db.begin_nested():
        resolved_count = waiting_count
        if new_items:
            bank_account = await ensure_statement_cash_account(
                db,
                statement=statement,
                fallback_currency=new_items[0].txn.currency,
                user_id=user_id,
            )
            emitted_bundles = await _emit_batch_disposition_traces(
                emitter=dependencies.trace_emitter,
                user_id=user_id,
                occurred_at=occurred_at,
                items=new_items,
            )
            requests = [
                StatementEntryRequest(
                    txn=item.txn,
                    disposition=item.decision,
                    counter_account=item.counter_account,
                    source_decision=records[-1],
                    source_type=JournalEntrySourceType.USER_CONFIRMED,
                )
                for item, records in zip(new_items, emitted_bundles, strict=True)
            ]
            entries = await create_entries_from_txns(
                db,
                requests,
                user_id=user_id,
                base_currency=base_currency,
                auto_post=True,
                preloaded_statement=statement,
                preloaded_bank_account=bank_account,
                fx_rate_provider=None,
                fx_rate_error=None,
                trace_emitter=dependencies.trace_emitter,
            )
            resolved_count += len(new_items)
            await replace_stand_in_bookings(
                db,
                user_id=user_id,
                entries=entries,
                counter_accounts=[item.counter_account for item in new_items],
                traces=dependencies.trace_emitter.repository,
                refuse=False,
            )

        if matched_trade_anchors:
            await anchor_matched_investment_trades(
                db,
                user_id=user_id,
                candidates=[(txn, score) for txn, score, _eid in matched_trade_anchors],
                entry_ids_by_txn={txn.id: eid for txn, _score, eid in matched_trade_anchors},
                status=ReconciliationStatus.ACCEPTED,
            )

        all_settlements: list[tuple[UUID, UUID | None, Literal["user", "system"]]] = [
            *skipped_settlements,
            *idempotent_settlements,
            *((item.txn.id, item.accepted_id, "user") for item in new_items),
        ]
        await settle_drafts_after_posting_many(db, all_settlements)
        resolved_count += len(idempotent_settlements)

        resolved_count += await post_and_settle_named_transfers(
            db, user_id, named_transfers, suggestions, base_currency=base_currency
        )
    return resolved_count


__all__ = [
    "auto_fill_default_statement_dispositions",
    "post_and_settle_named_transfers",
    "post_named_transfers_for_user",
]
