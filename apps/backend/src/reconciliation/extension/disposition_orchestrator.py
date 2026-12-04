"""Unified post-approval economic disposition orchestrator for reconciliation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import (
    JournalEntrySourceType,
    TraceEmitter,
    TraceRecord,
    TraceResult,
    to_money,
)
from src.extraction import (
    AUTO_ACCEPT_POLICY_VERSION,
    AtomicTransaction,
    BankStatementStatus,
    DispositionContext,
    DispositionDecision,
    DispositionMode,
    DispositionPolicy,
    DispositionStatus,
    DispositionTraceInput,
    EconomicIntent,
    IntentProposal,
    IntentProposalOrigin,
    Stage1Status,
    StatementEntryRequest,
    StatementIngestionConfigurationError,
    StatementPostingOutcome,
    StatementPostingStatus,
    StatementSummary,
    StatementTransaction,
    auto_accept_enabled,
    create_entries_from_txns,
    current_statement_disposition_policy_snapshot,
    emit_disposition_trace_records_many,
    ensure_txn_source_document_links,
    get_current_statement_extraction_result,
    intent_matches_counter_account,
    legacy_entry_txn_ids,
    posted_entry_txn_ids,
    resolve_custody_account_id,
    resolve_statement_posting_account,
    resolve_statement_transactions,
    statement_disposition_policy_for_user,
    validate_statement_period_unique,
)
from src.reconciliation.base.classification_vocabulary import ClassificationStatus, RuleType
from src.reconciliation.extension.transaction_classification import (
    classification_suggestions,
    promote_drafts_for_auto_accept,
)
from src.reconciliation.orm.classification import ClassificationRule, TransactionClassification
from src.ledger import (
    Account,
    BalancedPostingCommand,
    JournalEntry,
    ProcessingCurrencyConflictError,
    TransferAccountCurrencyMismatchError,
    find_processing_account,
    find_transfer_pairs,
    get_processing_balance,
    get_unpaired_transfers,
    list_processing_transfer_legs,
    submit_balanced_posting_command,
)
from src.observability import get_logger
from src.platform import ValidationFailedError, require_base_currency
from src.pricing import ExchangeRateLookup, PricingError, get_exchange_rate
from src.reconciliation.base.errors import AdjustmentValidationError
from src.reconciliation.base.processing_summary import ProcessingTransferSummary
from src.reconciliation.base.repository import ReconciliationRepository
from src.reconciliation.base.transfer_fx_verifier import verify_split_conservation
from src.reconciliation.extension.matching import (
    accepted_transfer_txn_ids,
    sync_reconciliation_matches_journal_entry_links_batch,
)
from src.reconciliation.extension.phases.transfer_detection import post_transfer_leg
from src.reconciliation.extension.repository import SqlReconciliationRepository
from src.reconciliation.extension.scoring import score_description
from src.reconciliation.extension.transfer_pairs import paired_transfer_entry_ids
from src.reconciliation.orm.reconciliation import ReconciliationMatch, ReconciliationStatus

logger = get_logger(__name__)

ECONOMIC_REVIEW_NOTICE = "Economic review required:"
MIN_AUTO_DISPOSITION_CONFIDENCE = Decimal("0.60")

TransferExclusionsProvider = Callable[[AsyncSession, Sequence[UUID]], Awaitable[set[UUID]]]
NamedTransferPoster = Callable[[AsyncSession, UUID, Sequence[AtomicTransaction]], Awaitable[int]]


@dataclass(frozen=True, slots=True)
class NamedTransfer:
    """Statement transaction named as an own-account transfer."""

    transaction: AtomicTransaction
    category: str
    score: int
    decided_by_user: bool = False

    def __post_init__(self) -> None:
        if not 0 <= self.score <= 100:
            raise ValueError("score must be between 0 and 100")


@dataclass(frozen=True, slots=True)
class SplitDispositionLeg:
    """One non-bank split leg (e.g. gross salary, tax, CPF, loan principal, or interest)."""

    role: str
    account: Account
    amount: Decimal
    direction: Literal["DEBIT", "CREDIT"]


async def _paired_transfer_scope(
    db: AsyncSession,
    user_id: UUID,
    *,
    default_currency: str,
) -> tuple[str, set[UUID]]:
    processing_account = await find_processing_account(db, user_id)
    currency = processing_account.currency if processing_account else default_currency
    persisted_paired_ids = await paired_transfer_entry_ids(db, user_id=user_id)
    pairs = await find_transfer_pairs(
        db,
        user_id,
        currency=currency,
        description_scorer=score_description,
        exclude_entry_ids=persisted_paired_ids,
    )
    paired_ids = {pair.out_entry.id for pair in pairs} | {pair.in_entry.id for pair in pairs} | persisted_paired_ids
    return currency, paired_ids


async def get_processing_transfer_summary(
    db: AsyncSession,
    user_id: UUID,
    *,
    default_currency: str,
) -> ProcessingTransferSummary:
    """Return unpaired in-transit transfer summary for the Processing virtual account."""
    currency, paired_ids = await _paired_transfer_scope(db, user_id, default_currency=default_currency)
    unpaired = [
        item
        for item in await get_unpaired_transfers(db, user_id, currency=currency)
        if item["entry_id"] not in paired_ids
    ]
    debits = sum((item["amount"] for item in unpaired if item["direction"] == "OUT"), start=Decimal("0"))
    credits = sum((item["amount"] for item in unpaired if item["direction"] == "IN"), start=Decimal("0"))
    return ProcessingTransferSummary(
        pending_count=len(unpaired),
        pending_total=to_money(abs(debits - credits)),
        current_balance=to_money(await get_processing_balance(db, user_id, currency=currency)),
        currency=currency,
        oldest_pending_date=min((item["date"] for item in unpaired), default=None),
    )


async def list_pending_processing_transfers(
    db: AsyncSession,
    user_id: UUID,
    *,
    default_currency: str,
) -> list[dict[str, Any]]:
    """Return pending unpaired transfer legs in the Processing pipeline."""
    currency, paired_ids = await _paired_transfer_scope(db, user_id, default_currency=default_currency)
    return [
        leg
        for leg in await list_processing_transfer_legs(db, user_id, currency=currency)
        if leg["entry_id"] not in paired_ids
    ]


async def list_pending_processing_transfers_page(
    db: AsyncSession,
    user_id: UUID,
    *,
    default_currency: str,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], int]:
    """Return one paginated slice of pending unpaired transfer legs and total count."""
    legs = await list_pending_processing_transfers(db, user_id, default_currency=default_currency)
    return legs[offset : offset + limit], len(legs)


async def post_named_transfer_legs(
    db: AsyncSession,
    *,
    user_id: UUID,
    named: Sequence[NamedTransfer],
    repository: ReconciliationRepository | None = None,
    accepted_by: Literal["user", "system"] = "user",
    base_currency: str | None = None,
) -> list[ReconciliationMatch]:
    """Post a Processing leg for each eligible named transfer transaction."""
    repo = repository if repository is not None else SqlReconciliationRepository(db)
    resolved_base_currency = require_base_currency(base_currency)
    processing = await find_processing_account(db, user_id)
    if processing is not None and processing.currency.upper() != resolved_base_currency:
        logger.info(
            "Named transfers skipped: the Processing account holds another currency",
            processing_currency=processing.currency,
            base_currency=resolved_base_currency,
        )
        return []

    matches: list[ReconciliationMatch] = []
    for item in named:
        txn = item.transaction
        if await repo.claim_transaction_for_decision(txn.id) is not None:
            continue
        if (txn.currency or "").upper() != resolved_base_currency:
            logger.info("Named transfer skipped: the row is not in the base currency", txn_id=str(txn.id))
            continue
        custody_id = await resolve_custody_account_id(db, txn)
        if custody_id is None:
            logger.info("Named transfer skipped: the statement has no linked account", txn_id=str(txn.id))
            continue
        custody = await db.get(Account, custody_id)
        if custody is None or custody.user_id != user_id or custody.currency.upper() != resolved_base_currency:
            logger.info("Named transfer skipped: the linked account is not in the base currency", txn_id=str(txn.id))
            continue
        try:
            async with db.begin_nested():
                match = await post_transfer_leg(
                    db,
                    repository=repo,
                    user_id=user_id,
                    txn=txn,
                    custody_account_id=custody_id,
                    status=ReconciliationStatus.ACCEPTED
                    if accepted_by == "user" or item.decided_by_user
                    else ReconciliationStatus.AUTO_ACCEPTED,
                    match_score=100 if item.decided_by_user else item.score,
                    extra_breakdown=(
                        {"user_category": item.category}
                        if item.decided_by_user
                        else {"ai_category": item.category, "ai_score": float(item.score)}
                    ),
                )
        except (ProcessingCurrencyConflictError, TransferAccountCurrencyMismatchError) as exc:
            logger.info("Named transfer skipped: the ledger refused the currency", txn_id=str(txn.id), error=str(exc))
            continue
        matches.append(match)
    if matches:
        await db.flush()
        await sync_reconciliation_matches_journal_entry_links_batch(db, matches, user_id=user_id)
    return matches


async def submit_split_disposition(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction: AtomicTransaction,
    bank_account: Account,
    base_currency: str,
    memo: str,
    legs: Sequence[SplitDispositionLeg],
    fx_rate: Decimal | None = None,
) -> JournalEntry:
    """Validate V2 split conservation and post a multi-account split via BalancedPostingCommand."""
    if bank_account.user_id != user_id:
        raise AdjustmentValidationError("Bank account does not belong to user")
    direction_str: Literal["IN", "OUT"] = "IN" if transaction.direction.value == "IN" else "OUT"
    verdict = verify_split_conservation(
        bank_amount=to_money(transaction.amount),
        bank_direction=direction_str,
        split_legs=[(leg.role, to_money(leg.amount), leg.direction) for leg in legs],
    )
    if not verdict.conserved:
        raise AdjustmentValidationError(
            f"Split disposition is unbalanced ({verdict.reason_code}): {verdict.discrepancy}"
        )

    bank_direction: Literal["DEBIT", "CREDIT"] = "DEBIT" if direction_str == "IN" else "CREDIT"
    resolved_base = require_base_currency(base_currency)
    lines_data: list[dict[str, object]] = [
        {
            "account_id": bank_account.id,
            "direction": bank_direction,
            "amount": to_money(transaction.amount),
            "currency": bank_account.currency,
            "fx_rate": fx_rate if bank_account.currency != resolved_base else None,
            "event_type": "split_bank_leg",
        }
    ]
    for leg in legs:
        if leg.account.user_id != user_id:
            raise AdjustmentValidationError(f"Split leg account {leg.role} does not belong to user")
        lines_data.append(
            {
                "account_id": leg.account.id,
                "direction": leg.direction,
                "amount": to_money(leg.amount),
                "currency": leg.account.currency,
                "fx_rate": fx_rate if leg.account.currency != resolved_base else None,
                "event_type": f"split_{leg.role}",
            }
        )

    command = BalancedPostingCommand.from_mappings(
        entry_date=transaction.txn_date,
        memo=memo,
        lines_data=lines_data,
        base_currency=resolved_base,
        source_type=JournalEntrySourceType.USER_CONFIRMED,
        operation="split-disposition",
        source_id=transaction.id,
        post_immediately=True,
    )
    return await submit_balanced_posting_command(db, user_id=user_id, command=command)


async def _applied_classifications(
    db: AsyncSession, txn_ids: Sequence[UUID], *, include_drafts: bool = False
) -> tuple[dict[UUID, tuple[TransactionClassification, ClassificationRule]], dict[UUID, Account]]:
    classification_by_txn_id: dict[UUID, tuple[TransactionClassification, ClassificationRule]] = {}
    accounts_by_id: dict[UUID, Account] = {}
    if not txn_ids:
        return classification_by_txn_id, accounts_by_id
    allowed_statuses = (
        (ClassificationStatus.APPLIED, ClassificationStatus.DRAFT)
        if include_drafts
        else (ClassificationStatus.APPLIED,)
    )
    rows = (
        await db.execute(
            select(TransactionClassification, ClassificationRule)
            .join(ClassificationRule, TransactionClassification.rule_version_id == ClassificationRule.id)
            .where(
                TransactionClassification.atomic_txn_id.in_(list(txn_ids)),
                TransactionClassification.status.in_(allowed_statuses),
            )
            .order_by(
                case((TransactionClassification.status == ClassificationStatus.APPLIED, 0), else_=1),
                TransactionClassification.created_at.desc(),
            )
        )
    ).all()
    for cl, rule in rows:
        classification_by_txn_id.setdefault(cl.atomic_txn_id, (cl, rule))
    account_ids = {
        cl.account_id for cl, _rule in classification_by_txn_id.values() if getattr(cl, "account_id", None) is not None
    }
    if account_ids:
        accounts = (await db.execute(select(Account).where(Account.id.in_(account_ids)))).scalars().all()
        accounts_by_id = {account.id: account for account in accounts}
    return classification_by_txn_id, accounts_by_id


def _classification_intent(classification: TransactionClassification, counter_account: Account) -> EconomicIntent:
    tags = classification.tags if isinstance(classification.tags, dict) else {}
    tagged_intent = tags.get("intent")
    if tagged_intent is not None:
        try:
            intent = EconomicIntent(str(tagged_intent))
        except ValueError:
            return EconomicIntent.UNKNOWN
        return intent if intent_matches_counter_account(intent, counter_account.type.value) else EconomicIntent.UNKNOWN
    if counter_account.type.value == "INCOME":
        return EconomicIntent.INCOME
    if counter_account.type.value == "EXPENSE":
        return EconomicIntent.EXPENSE
    return EconomicIntent.UNKNOWN


def _classification_proposal_origin(rule_type: RuleType) -> IntentProposalOrigin:
    if rule_type is RuleType.ML_MODEL:
        return IntentProposalOrigin.LIVE_LLM
    raise StatementIngestionConfigurationError(f"Unsupported classification rule type: {rule_type}")


def _is_misc_counter_account(account: Account | None) -> bool:
    return account is not None and "misc" in account.name.strip().lower()


def _applied_proposal(
    classification: TransactionClassification,
    rule: ClassificationRule,
    counter_account: Account,
    *,
    covered_by_match: bool = False,
) -> IntentProposal:
    tags = classification.tags if isinstance(classification.tags, dict) else {}
    corrected_by_user = tags.get("corrected_by_user") is True
    accepted_by_user = tags.get("accepted_by_user") is True
    if corrected_by_user and covered_by_match:
        logger.warning(
            "A correction of the user conflicts with an accepted match; the match stays",
            classification_id=str(classification.id),
        )
        corrected_by_user = False
    user_adjudicated = corrected_by_user or accepted_by_user
    intent = EconomicIntent.TRANSFER if covered_by_match else _classification_intent(classification, counter_account)
    origin = (
        IntentProposalOrigin.MANUAL_ADJUDICATION
        if user_adjudicated
        else _classification_proposal_origin(rule.rule_type)
    )
    return IntentProposal(
        schema_version="1",
        policy_version=str(classification.rule_version_id),
        origin=origin,
        intent=intent,
        category=str(tags.get("category") or "") or None,
        confidence=None if user_adjudicated else Decimal(classification.confidence_score or 0) / Decimal("100"),
        evidence=(str(classification.id),),
    )


async def applied_rows_the_policy_accepts(
    db: AsyncSession,
    transactions: Sequence[AtomicTransaction],
    *,
    mode: DispositionMode,
    policy: DispositionPolicy | None = None,
) -> set[UUID]:
    """Return txn IDs whose applied classification is authoritative under the policy and >=60 confidence."""
    classification_by_txn_id, accounts_by_id = await _applied_classifications(db, [txn.id for txn in transactions])
    policy = policy or DispositionPolicy()
    accepted: set[UUID] = set()
    for txn in transactions:
        pair = classification_by_txn_id.get(txn.id)
        if pair is None or pair[0].account_id is None:
            continue
        counter_account = accounts_by_id.get(pair[0].account_id)
        if counter_account is None:
            continue
        proposal = _applied_proposal(pair[0], pair[1], counter_account)
        if proposal.origin is not IntentProposalOrigin.MANUAL_ADJUDICATION and (
            pair[0].confidence_score is None
            or proposal.confidence is None
            or (proposal.confidence < MIN_AUTO_DISPOSITION_CONFIDENCE and _is_misc_counter_account(counter_account))
        ):
            continue
        decision = policy.decide(
            StatementTransaction(
                transaction_id=txn.id,
                transaction_date=txn.txn_date,
                amount=txn.amount,
                currency=txn.currency,
                direction=txn.direction,
                description=txn.description,
            ),
            proposal=proposal,
            context=DispositionContext(
                counter_account_id=counter_account.id,
                counter_account_type=counter_account.type.value,
            ),
            mode=mode,
        )
        if decision.status is DispositionStatus.AUTHORITATIVE and decision.should_apply:
            accepted.add(txn.id)
    return accepted


async def orchestrate_statement_disposition(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    user_id: UUID,
    disposition_mode: DispositionMode,
    trace_emitter: TraceEmitter,
    transactions: list[AtomicTransaction] | None = None,
    preloaded_bank_account: Account | None = None,
    base_currency: str,
    transfer_exclusions: TransferExclusionsProvider | None = None,
    post_named_transfers: NamedTransferPoster | None = None,
    fx_rate_provider: ExchangeRateLookup = get_exchange_rate,
    fx_rate_error: type[Exception] = PricingError,
) -> StatementPostingOutcome:
    """Reconciliation's unified disposition orchestrator for approved statements."""
    if transactions is None:
        transactions = await resolve_statement_transactions(db, statement)
    txn_ids = [txn.id for txn in transactions]
    if not txn_ids:
        if statement.validation_error and statement.validation_error.startswith(ECONOMIC_REVIEW_NOTICE):
            statement.validation_error = None
        return StatementPostingOutcome(status=StatementPostingStatus.POSTED, created_count=0)

    existing_entry_txn_ids = await posted_entry_txn_ids(db, user_id, txn_ids)
    if await legacy_entry_txn_ids(db, user_id, txn_ids):
        statement.status = BankStatementStatus.PARSED
        statement.stage1_status = Stage1Status.PENDING_REVIEW
        statement.validation_error = f"{ECONOMIC_REVIEW_NOTICE} legacy_unanchored_source_entry"
        await db.flush()
        return StatementPostingOutcome(
            status=StatementPostingStatus.REVIEW_REQUIRED,
            created_count=0,
            review_reasons=("legacy_unanchored_source_entry",),
        )

    exclusions_fn = transfer_exclusions or accepted_transfer_txn_ids
    transfer_txn_ids = await exclusions_fn(db, txn_ids)
    txns_to_post = [txn for txn in transactions if txn.id not in existing_entry_txn_ids]
    if not txns_to_post:
        if statement.validation_error and statement.validation_error.startswith(ECONOMIC_REVIEW_NOTICE):
            statement.validation_error = None
        return StatementPostingOutcome(status=StatementPostingStatus.POSTED, created_count=0)

    if (
        preloaded_bank_account is None
        or preloaded_bank_account.user_id != user_id
        or (statement.account_id is not None and preloaded_bank_account.id != statement.account_id)
    ):
        preloaded_bank_account = await resolve_statement_posting_account(db, statement, user_id)
    await validate_statement_period_unique(db, statement, user_id, preloaded_bank_account.id)

    legs_posted = 0
    unmatched_to_post = [txn for txn in txns_to_post if txn.id not in transfer_txn_ids]
    if unmatched_to_post and post_named_transfers is not None and disposition_mode is DispositionMode.ENFORCE:
        if await auto_accept_enabled(db, user_id):
            legs_posted = await post_named_transfers(db, user_id, unmatched_to_post)
            transfer_txn_ids = await exclusions_fn(db, txn_ids)
        else:
            suggestions = await classification_suggestions(db, [txn.id for txn in unmatched_to_post])
            user_transfer_txns = [
                txn
                for txn in unmatched_to_post
                if (s := suggestions.get(txn.id)) is not None and s.corrected and s.booking == "processing_leg"
            ]
            if user_transfer_txns:
                legs_posted = await post_named_transfers(db, user_id, user_transfer_txns)
                transfer_txn_ids = await exclusions_fn(db, txn_ids)

    resolved_base_currency = require_base_currency(base_currency)
    policy = await statement_disposition_policy_for_user(db, user_id)
    policy_snapshot = current_statement_disposition_policy_snapshot(mode=disposition_mode, policy=policy)
    planned: list[
        tuple[AtomicTransaction, IntentProposal | None, DispositionDecision, Account | None, StatementTransaction]
    ] = []

    include_drafts = policy.version == AUTO_ACCEPT_POLICY_VERSION
    classification_by_txn_id, accounts_by_id = await _applied_classifications(
        db, [txn.id for txn in txns_to_post], include_drafts=include_drafts
    )
    if include_drafts:
        draft_txn_ids = {
            txn_id for txn_id, (cl, _) in classification_by_txn_id.items() if cl.status == ClassificationStatus.DRAFT
        }
        if draft_txn_ids:
            await promote_drafts_for_auto_accept(
                db, user_id, [t for t in txns_to_post if t.id in draft_txn_ids], check_setting=False
            )
            classification_by_txn_id, accounts_by_id = await _applied_classifications(
                db, [txn.id for txn in txns_to_post]
            )
    for txn in txns_to_post:
        pair = classification_by_txn_id.get(txn.id)
        classification, classification_rule = pair if pair is not None else (None, None)
        counter_account = None
        proposal = None
        if classification is not None and classification.account_id is not None and classification_rule is not None:
            counter_account = accounts_by_id.get(classification.account_id)
            if counter_account is None:
                raise ValidationFailedError("Applied classification references a missing account")
            proposal = _applied_proposal(
                classification, classification_rule, counter_account, covered_by_match=txn.id in transfer_txn_ids
            )
        elif txn.id in transfer_txn_ids:
            proposal = IntentProposal(
                schema_version="1",
                policy_version="reconciliation-match-v1",
                origin=IntentProposalOrigin.RECONCILIATION_FACT,
                intent=EconomicIntent.TRANSFER,
                category=None,
                confidence=Decimal("1"),
                evidence=("accepted-transfer-match",),
            )

        transaction = StatementTransaction(
            transaction_id=txn.id,
            transaction_date=txn.txn_date,
            amount=txn.amount,
            currency=txn.currency,
            direction=txn.direction,
            description=txn.description,
        )
        # Hard guard: unscored rows and AI proposals < 60% targeting Miscellaneous NEVER auto-book; route to Stage 2 review.
        if (
            proposal is not None
            and proposal.origin is not IntentProposalOrigin.MANUAL_ADJUDICATION
            and txn.id not in transfer_txn_ids
            and (
                (classification is not None and classification.confidence_score is None)
                or proposal.confidence is None
                or (proposal.confidence < MIN_AUTO_DISPOSITION_CONFIDENCE and _is_misc_counter_account(counter_account))
            )
        ):
            decision = DispositionDecision(
                transaction_id=txn.id,
                policy_version=policy.version,
                status=DispositionStatus.REVIEW,
                intent=proposal.intent,
                category=proposal.category,
                reason_code="low_confidence_requires_stage2_review",
                command=None,
                pnl_effect=False,
                mode=disposition_mode,
            )
        else:
            decision = policy.decide(
                transaction,
                proposal=proposal,
                context=DispositionContext(
                    accepted_transfer_match=txn.id in transfer_txn_ids,
                    counter_account_id=counter_account.id if counter_account else None,
                    counter_account_type=counter_account.type.value if counter_account else None,
                ),
                mode=disposition_mode,
            )
        planned.append((txn, proposal, decision, counter_account, transaction))

    current_result = (
        await get_current_statement_extraction_result(
            db, user_id=user_id, statement_id=statement.id, statement=statement
        )
        if statement.current_extraction_result_id is not None
        else None
    )
    result_id: str | None = str(current_result.result_id) if current_result is not None else None
    occurred_at = statement.created_at or datetime.now(UTC)
    if occurred_at.tzinfo is None:
        occurred_at = occurred_at.replace(tzinfo=UTC)
    source_decisions: dict[UUID, TraceRecord] = {}
    disposition_records = await emit_disposition_trace_records_many(
        emitter=trace_emitter,
        user_id=user_id,
        execution_id=f"statement:{statement.id}:result:{result_id or statement.file_hash}",
        occurred_at=occurred_at,
        inputs=[
            DispositionTraceInput(transaction=transaction, proposal=proposal, decision=decision)
            for _txn, proposal, decision, _counter_account, transaction in planned
        ],
        policy_snapshot=policy_snapshot,
    )
    for (txn, *_rest), records in zip(planned, disposition_records, strict=True):
        if records and records[-1].result is TraceResult.AUTHORITATIVE:
            source_decisions[txn.id] = records[-1]

    review_reasons = [
        decision.reason_code
        for _txn, _proposal, decision, _counter_account, _transaction in planned
        if decision.status is DispositionStatus.REVIEW
    ]
    review_reasons.extend(
        "source_authority_missing"
        for txn, _proposal, decision, _counter_account, _transaction in planned
        if decision.should_apply and txn.id not in source_decisions
    )
    if disposition_mode is not DispositionMode.ENFORCE:
        review_reasons.extend(
            f"authoritative_command_not_applied_in_{disposition_mode.value}"
            for _txn, _proposal, decision, _counter_account, _transaction in planned
            if decision.status is DispositionStatus.AUTHORITATIVE
        )
    if review_reasons:
        statement.status = BankStatementStatus.PARSED
        statement.stage1_status = Stage1Status.PENDING_REVIEW
        normalized_reasons = tuple(sorted(set(review_reasons)))
        statement.validation_error = f"{ECONOMIC_REVIEW_NOTICE} {', '.join(normalized_reasons)}"[:500]
        await db.flush()
        return StatementPostingOutcome(
            status=StatementPostingStatus.REVIEW_REQUIRED,
            created_count=legs_posted,
            review_reasons=normalized_reasons,
        )

    requests: list[StatementEntryRequest] = []
    for txn, proposal, decision, counter_account, _transaction in planned:
        if decision.status is DispositionStatus.ALREADY_COVERED:
            continue
        if not decision.should_apply:
            raise RuntimeError("Disposition command reached application without enforce authority")
        source_decision = source_decisions.get(txn.id)
        if source_decision is None:
            raise RuntimeError("authoritative disposition is missing its source decision")
        requests.append(
            StatementEntryRequest(
                txn=txn,
                disposition=decision,
                counter_account=counter_account,
                source_decision=source_decision,
                source_type=(
                    JournalEntrySourceType.USER_CONFIRMED
                    if proposal is not None and proposal.origin is IntentProposalOrigin.MANUAL_ADJUDICATION
                    else JournalEntrySourceType.AUTO_PARSED
                ),
            )
        )
    entries = await create_entries_from_txns(
        db,
        requests,
        user_id=user_id,
        base_currency=resolved_base_currency,
        auto_post=True,
        preloaded_statement=statement,
        preloaded_bank_account=preloaded_bank_account,
        fx_rate_provider=fx_rate_provider,
        fx_rate_error=fx_rate_error,
        trace_emitter=trace_emitter,
    )
    postings = [(entry, request.txn) for entry, request in zip(entries, requests, strict=True)]
    if postings:
        await ensure_txn_source_document_links(db, user_id=user_id, transactions=[txn for _, txn in postings])

    if statement.validation_error and statement.validation_error.startswith(ECONOMIC_REVIEW_NOTICE):
        statement.validation_error = None
    return StatementPostingOutcome(status=StatementPostingStatus.POSTED, created_count=legs_posted + len(postings))
