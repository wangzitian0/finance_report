"""Unified post-approval economic disposition orchestrator for reconciliation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import (
    Currency,
    InvalidCurrencyError,
    JournalEntrySourceType,
    TraceEmitter,
    TraceRecord,
    TraceResult,
    to_money,
)
from src.extraction import (
    AUTO_ACCEPT_POLICY_VERSION,
    AtomicTransactionView,
    DispositionContext,
    DispositionDecision,
    DispositionMode,
    DispositionPolicy,
    DispositionStatus,
    DispositionTraceInput,
    EconomicIntent,
    IntentProposal,
    IntentProposalOrigin,
    StatementEntryRequest,
    StatementIngestionConfigurationError,
    StatementPostingOutcome,
    StatementPostingStatus,
    StatementSummaryView,
    StatementTransaction,
    TransactionDirection,
    clear_statement_economic_review_notice,
    create_entries_from_txns,
    current_statement_disposition_policy_snapshot,
    emit_disposition_trace_records_many,
    ensure_txn_source_document_links,
    get_current_statement_extraction_result,
    intent_matches_counter_account,
    legacy_entry_txn_ids,
    mark_statement_economic_review_required,
    posted_entry_txn_ids,
    resolve_custody_account_id_for_transaction,
    resolve_custody_accounts_for_transactions,
    resolve_statement_posting_account,
    resolve_statement_transactions,
    statement_disposition_policy_for_user,
    validate_statement_period_unique,
)
from src.reconciliation.base.classification_vocabulary import ClassificationStatus, RuleType
from src.reconciliation.extension.transaction_classification import (
    FILLED_BY_DEFAULT_TAG,
    PROCESSING_LEG_CATEGORIES,
    SUSPENSE_TAG,
    TransactionCategory,
    promote_drafts_for_auto_accept,
)
from src.reconciliation.orm.classification import ClassificationRule, TransactionClassification
from src.ledger import (
    AccountLike,
    AccountType,
    JournalEntryLike,
    ProcessingCurrencyConflictError,
    TransferAccountCurrencyMismatchError,
    TransferEntryRequest,
    account_service,
    create_transfer_entries_batch,
    find_processing_account,
    find_transfer_pairs,
    get_account_by_id,
    get_processing_balance,
    get_unpaired_transfers,
    list_accounts_by_ids,
    list_processing_transfer_legs,
    list_processing_transfer_legs_page,
    mark_journal_entry_reconciled,
)
from src.observability import get_logger
from src.platform import ValidationFailedError, require_base_currency
from src.portfolio import find_matching_posted_investment_trade_entry_id
from src.pricing import ExchangeRateLookup, PricingError, get_exchange_rate
from src.reconciliation.base.processing_summary import ProcessingTransferSummary
from src.reconciliation.base.repository import ReconciliationRepository
from src.reconciliation.extension.matching import (
    accepted_transfer_txn_ids,
    match_rows_with_hand_entries,
    sync_reconciliation_matches_journal_entry_links_batch,
)
from src.reconciliation.extension.phases.transfer_detection import post_transfer_leg

_DEFAULT_POST_TRANSFER_LEG = post_transfer_leg
from src.reconciliation.extension.repository import SqlReconciliationRepository, rows_awaiting_a_match_decision
from src.reconciliation.extension.reviewed_disposition import ReviewedDispositionDependencies, book_as_a_person_decided
from src.reconciliation.extension.scoring import score_description
from src.reconciliation.extension.transfer_pairs import paired_transfer_entry_ids, persist_transfer_pairs
from src.reconciliation.orm.reconciliation import DispositionKind, ReconciliationMatch, ReconciliationStatus

logger = get_logger(__name__)

MIN_AUTO_DISPOSITION_CONFIDENCE = Decimal("0.60")

TransferExclusionsProvider = Callable[[AsyncSession, Sequence[UUID]], Awaitable[set[UUID]]]
NamedTransferPoster = Callable[[AsyncSession, UUID, Sequence[AtomicTransactionView]], Awaitable[int]]


@dataclass(frozen=True, slots=True)
class NamedTransfer:
    """Statement transaction named as an own-account transfer."""

    transaction: AtomicTransactionView
    category: str
    score: int
    decided_by_user: bool = False

    def __post_init__(self) -> None:
        if not 0 <= self.score <= 100:
            raise ValueError("score must be between 0 and 100")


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
    currency, paired_ids = await _paired_transfer_scope(db, user_id, default_currency=default_currency)
    return await list_processing_transfer_legs_page(
        db,
        user_id,
        currency=currency,
        exclude_entry_ids=paired_ids,
        limit=limit,
        offset=offset,
    )


async def post_named_transfer_legs(
    db: AsyncSession,
    *,
    user_id: UUID,
    named: Sequence[NamedTransfer],
    repository: ReconciliationRepository | None = None,
    accepted_by: Literal["user", "system"] = "user",
    base_currency: str | None = None,
    fx_rate_provider: ExchangeRateLookup = get_exchange_rate,
    fx_rate_error: type[Exception] = PricingError,
) -> list[ReconciliationMatch]:
    """Post a Processing leg for each eligible named transfer transaction and auto-pair arrived legs."""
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
    if not named:
        return []

    fx_cache: dict[tuple[str, Any], Decimal | None] = {}
    fx_candidates: list[tuple[NamedTransfer, str, Decimal | None]] = []
    for item in named:
        txn = item.transaction
        txn_ccy = (txn.currency or "").strip().upper()
        if not txn_ccy:
            logger.info("Named transfer skipped: missing transaction currency", txn_id=str(txn.id))
            continue
        try:
            Currency.of(txn_ccy)
        except InvalidCurrencyError:
            logger.info("Named transfer skipped: invalid transaction currency", txn_id=str(txn.id), currency=txn_ccy)
            continue
        fx_rate: Decimal | None = None
        if txn_ccy != resolved_base_currency:
            cache_key = (txn_ccy, txn.txn_date)
            if cache_key in fx_cache:
                fx_rate = fx_cache[cache_key]
                if fx_rate is None:
                    continue
            else:
                try:
                    fx_rate = await fx_rate_provider(db, txn_ccy, resolved_base_currency, txn.txn_date, lazy_load=True)
                    fx_cache[cache_key] = fx_rate
                except fx_rate_error as exc:
                    fx_cache[cache_key] = None
                    logger.info(
                        "Named transfer skipped: FX rate unavailable",
                        txn_id=str(txn.id),
                        currency=txn_ccy,
                        base_currency=resolved_base_currency,
                        error=str(exc),
                    )
                    continue
        fx_candidates.append((item, txn_ccy, fx_rate))

    if not fx_candidates:
        return []

    unclaimed: list[tuple[NamedTransfer, str, Decimal | None]] = []
    seen_txn_ids: set[UUID] = set()
    if hasattr(repo, "claim_transactions_for_decision"):
        claimed_map = await repo.claim_transactions_for_decision(
            [item.transaction.id for item, _ccy, _rate in fx_candidates]
        )
        for item, txn_ccy, fx_rate in fx_candidates:
            tid = item.transaction.id
            if tid in seen_txn_ids or tid in claimed_map:
                continue
            seen_txn_ids.add(tid)
            unclaimed.append((item, txn_ccy, fx_rate))
    else:
        for item, txn_ccy, fx_rate in fx_candidates:
            tid = item.transaction.id
            if tid in seen_txn_ids or await repo.claim_transaction_for_decision(tid) is not None:
                continue
            seen_txn_ids.add(tid)
            unclaimed.append((item, txn_ccy, fx_rate))

    if not unclaimed:
        return []

    matches: list[ReconciliationMatch] = []
    known_entries: list[JournalEntryLike] = []
    if post_transfer_leg is _DEFAULT_POST_TRANSFER_LEG:
        custody_by_txn_id = await resolve_custody_accounts_for_transactions(
            db,
            [item.transaction for item, _ccy, _rate in unclaimed],
            user_id=user_id,
            create_if_missing=True,
        )
        eligible: list[tuple[NamedTransfer, Decimal | None, AccountLike]] = []
        for item, txn_ccy, fx_rate in unclaimed:
            txn = item.transaction
            custody = custody_by_txn_id.get(txn.id)
            if custody is None:
                logger.info("Named transfer skipped: the statement has no linked account", txn_id=str(txn.id))
                continue
            if custody.user_id != user_id or custody.currency.upper() != txn_ccy:
                logger.info("Named transfer skipped: linked account currency mismatch", txn_id=str(txn.id))
                continue
            eligible.append((item, fx_rate, custody))

        if eligible:
            requests = [
                TransferEntryRequest(
                    account_id=custody.id,
                    amount=item.transaction.amount,
                    txn_date=item.transaction.txn_date,
                    description=item.transaction.description,
                    currency=item.transaction.currency,
                    direction="OUT" if item.transaction.direction == "OUT" else "IN",
                    source_id=item.transaction.id,
                    fx_rate=fx_rate,
                )
                for item, fx_rate, custody in eligible
            ]
            counterparties_by_id = {custody.id: custody for _item, _fx, custody in eligible}
            entries = await create_transfer_entries_batch(
                db,
                user_id=user_id,
                requests=requests,
                base_currency=resolved_base_currency,
                processing=processing,
                counterparties_by_id=counterparties_by_id,
            )
            for (item, _fx_rate, _custody), entry in zip(eligible, entries, strict=True):
                mark_journal_entry_reconciled(entry)
                known_entries.append(entry)
                is_out = item.transaction.direction == "OUT"
                leg_key = "transfer_out" if is_out else "transfer_in"
                extra_breakdown: dict[str, float | str] = (
                    {"user_category": item.category}
                    if item.decided_by_user
                    else {"ai_category": item.category, "ai_score": float(item.score)}
                )
                match = ReconciliationMatch(
                    atomic_txn_id=item.transaction.id,
                    journal_entry_ids=[str(entry.id)],
                    match_score=100 if item.decided_by_user else item.score,
                    score_breakdown={leg_key: 100.0, **extra_breakdown},
                    status=ReconciliationStatus.ACCEPTED
                    if accepted_by == "user" or item.decided_by_user
                    else ReconciliationStatus.AUTO_ACCEPTED,
                    disposition_kind=DispositionKind.TRANSFER_LEG,
                )
                matches.append(match)
            db.add_all(matches)
    else:
        for item, txn_ccy, fx_rate in unclaimed:
            txn = item.transaction
            try:
                async with db.begin_nested():
                    custody_id = await resolve_custody_account_id_for_transaction(
                        db, txn, user_id=user_id, create_if_missing=True
                    )
                    if custody_id is None:
                        logger.info("Named transfer skipped: the statement has no linked account", txn_id=str(txn.id))
                        raise _SkipTransferLeg
                    custody = await get_account_by_id(db, custody_id)
                    if custody is None or custody.user_id != user_id or custody.currency.upper() != txn_ccy:
                        logger.info("Named transfer skipped: linked account currency mismatch", txn_id=str(txn.id))
                        raise _SkipTransferLeg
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
                        base_currency=resolved_base_currency,
                        fx_rate=fx_rate,
                    )
            except (_SkipTransferLeg, ProcessingCurrencyConflictError, TransferAccountCurrencyMismatchError) as exc:
                if not isinstance(exc, _SkipTransferLeg):
                    logger.info(
                        "Named transfer skipped: the ledger refused the currency", txn_id=str(txn.id), error=str(exc)
                    )
                continue
            matches.append(match)

    if matches:
        await db.flush()
        await sync_reconciliation_matches_journal_entry_links_batch(
            db,
            matches,
            user_id=user_id,
            known_candidates=known_entries or None,
        )
        paired_ids = await paired_transfer_entry_ids(db, user_id=user_id)
        pairs = await find_transfer_pairs(
            db,
            user_id,
            currency=resolved_base_currency,
            description_scorer=score_description,
            exclude_entry_ids=paired_ids,
        )
        if pairs:
            await persist_transfer_pairs(db, pairs, base_currency=resolved_base_currency)
    return matches


async def _applied_classifications(
    db: AsyncSession,
    txn_ids: Sequence[UUID],
    *,
    user_id: UUID,
    include_drafts: bool = False,
) -> tuple[dict[UUID, tuple[TransactionClassification, ClassificationRule]], dict[UUID, AccountLike]]:
    classification_by_txn_id: dict[UUID, tuple[TransactionClassification, ClassificationRule]] = {}
    accounts_by_id: dict[UUID, AccountLike] = {}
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
        accounts_by_id = dict(await list_accounts_by_ids(db, user_id=user_id, account_ids=account_ids))
    return classification_by_txn_id, accounts_by_id


def _classification_intent(classification: TransactionClassification, counter_account: AccountLike) -> EconomicIntent:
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


_GENERIC_FALLBACK_CATEGORIES = frozenset({"unclassified", "general expense", "general income"})


class _SkipTransferLeg(Exception):
    """Internal control flow signal to abort and roll back a single transfer leg savepoint."""


class _ReviewRequiredRollback(Exception):
    """Internal signal that rolls back pre-posting mutations atomically on REVIEW_REQUIRED."""

    def __init__(
        self,
        reasons: list[str],
        planned: Sequence[
            tuple[
                AtomicTransactionView,
                IntentProposal | None,
                DispositionDecision,
                AccountLike | None,
                StatementTransaction,
            ]
        ]
        | None,
    ) -> None:
        super().__init__("review_required")
        self.reasons = reasons
        self.planned = planned


_PROCESSING_LEG_CATEGORY_NAMES = frozenset(c.value for c in PROCESSING_LEG_CATEGORIES)


def _classification_booking(cl: TransactionClassification) -> str | None:
    tags = cl.tags if isinstance(cl.tags, dict) else {}
    category = tags.get("category")
    if tags.get(SUSPENSE_TAG) is True or (isinstance(category, str) and category in _PROCESSING_LEG_CATEGORY_NAMES):
        return "processing_leg"
    if category == TransactionCategory.INVESTMENT_TRADE.value:
        return "investment_trade"
    return None


def _classification_corrected(cl: TransactionClassification) -> bool:
    tags = cl.tags if isinstance(cl.tags, dict) else {}
    return tags.get("corrected_by_user") is True


def _is_misc_counter_account(account: AccountLike | None) -> bool:
    return account is not None and "misc" in account.name.strip().lower()


def _is_generic_fallback_counter_account(account: AccountLike | None) -> bool:
    if account is None:
        return False
    normalized = account.name.strip().casefold()
    return (
        normalized == "general expense"
        or normalized.startswith("general expense (")
        or normalized == "general income"
        or normalized.startswith("general income (")
        or account.code in {"GENERAL-EXPENSE", "GENERAL-INCOME", "UNCLASSIFIED"}
    )


def _is_generic_fallback_proposal(proposal: IntentProposal, counter_account: AccountLike | None) -> bool:
    category = (proposal.category or "").strip().casefold()
    return category in _GENERIC_FALLBACK_CATEGORIES or _is_generic_fallback_counter_account(counter_account)


async def anchor_matched_investment_trades(
    db: AsyncSession,
    *,
    user_id: UUID,
    candidates: Sequence[tuple[AtomicTransactionView, int]],
    entry_ids_by_txn: Mapping[UUID, UUID] | None = None,
    repository: ReconciliationRepository | None = None,
    status: ReconciliationStatus = ReconciliationStatus.AUTO_ACCEPTED,
) -> list[ReconciliationMatch]:
    """Create accepted ReconciliationMatch anchors for investment_trade rows matched to posted trades."""
    if not candidates:
        return []
    repo = repository if repository is not None else SqlReconciliationRepository(db)
    anchored: list[ReconciliationMatch] = []
    for txn, score in candidates:
        entry_id = entry_ids_by_txn.get(txn.id) if entry_ids_by_txn is not None else None
        if entry_id is None:
            entry_id = await find_matching_posted_investment_trade_entry_id(
                db,
                user_id,
                txn_date=txn.txn_date,
                currency=txn.currency,
                direction=txn.direction,
                amount=txn.amount,
            )
        if entry_id is None:
            continue
        if await repo.claim_transaction_for_decision(txn.id) is not None:
            continue
        match = ReconciliationMatch(
            atomic_txn_id=txn.id,
            journal_entry_ids=[str(entry_id)],
            match_score=score,
            score_breakdown={"investment_trade": 100.0},
            status=status,
            disposition_kind=DispositionKind.JOURNAL_MATCH,
        )
        await repo.add_match(match)
        anchored.append(match)
    if anchored:
        await db.flush()
        await sync_reconciliation_matches_journal_entry_links_batch(db, anchored, user_id=user_id)
    return anchored


def _applied_proposal(
    classification: TransactionClassification,
    rule: ClassificationRule,
    counter_account: AccountLike,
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
    transactions: Sequence[AtomicTransactionView],
    *,
    mode: DispositionMode,
    policy: DispositionPolicy | None = None,
) -> set[UUID]:
    """Return txn IDs whose applied classification is authoritative under the policy and >=60 confidence."""
    if not transactions:
        return set()
    classification_by_txn_id, accounts_by_id = await _applied_classifications(
        db, [txn.id for txn in transactions], user_id=transactions[0].user_id
    )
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
            or proposal.confidence <= Decimal("0")
            or _is_generic_fallback_proposal(proposal, counter_account)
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


def _nobody_is_sure(proposal: IntentProposal | None) -> bool:
    if proposal is None or proposal.origin is IntentProposalOrigin.BEST_GUESS:
        return True
    return (
        proposal.origin is IntentProposalOrigin.LIVE_LLM
        and proposal.confidence is not None
        and proposal.confidence < MIN_AUTO_DISPOSITION_CONFIDENCE
    )


async def _best_guess(
    db: AsyncSession,
    user_id: UUID,
    txn: AtomicTransactionView,
    transaction: StatementTransaction,
    policy: DispositionPolicy,
) -> tuple[AtomicTransactionView, IntentProposal, DispositionDecision, AccountLike, StatementTransaction]:
    """General money in or out: the direction is all that is known of a row that nobody can place."""
    incoming = txn.direction == TransactionDirection.IN
    account = await account_service.get_or_create_default_account(
        db,
        user_id=user_id,
        account_type=AccountType.INCOME if incoming else AccountType.EXPENSE,
        currency=txn.currency,
        nature=None,
    )
    guess = IntentProposal(
        schema_version="1",
        policy_version="best-guess-v1",
        origin=IntentProposalOrigin.BEST_GUESS,
        intent=EconomicIntent.INCOME if incoming else EconomicIntent.EXPENSE,
        category="General Income" if incoming else "General Expense",
        confidence=Decimal("0"),
        evidence=("nobody-is-sure",),
    )
    decision = policy.decide(
        transaction,
        proposal=guess,
        context=DispositionContext(counter_account_id=account.id, counter_account_type=account.type.value),
    )
    return txn, guess, decision, account, transaction


async def orchestrate_statement_disposition(
    db: AsyncSession,
    *,
    statement: StatementSummaryView,
    user_id: UUID,
    disposition_mode: DispositionMode,
    trace_emitter: TraceEmitter,
    transactions: Sequence[AtomicTransactionView] | None = None,
    preloaded_bank_account: AccountLike | None = None,
    base_currency: str,
    transfer_exclusions: TransferExclusionsProvider | None = None,
    post_named_transfers: NamedTransferPoster | None = None,
    fx_rate_provider: ExchangeRateLookup = get_exchange_rate,
    fx_rate_error: type[Exception] = PricingError,
    compare_with_hand_entries: bool = True,
) -> StatementPostingOutcome:
    """Reconciliation's unified disposition orchestrator for approved statements.

    ``compare_with_hand_entries`` is False when a correction posts a booked row again: whether it is a hand-recorded
    payment was settled when it was first booked, and the correction replaces what a person had decided before.

    A row that nobody is sure of is booked as general income or expense and marked ``to_confirm``, so that one such
    row does not keep the whole statement out of the reports. A user who turned off the automatic acceptance of
    suggestions decides such rows first.
    """
    if transactions is None:
        transactions = await resolve_statement_transactions(db, statement)
    txn_ids = [txn.id for txn in transactions]
    if not txn_ids:
        clear_statement_economic_review_notice(statement)
        return StatementPostingOutcome(status=StatementPostingStatus.POSTED, created_count=0)

    existing_entry_txn_ids = await posted_entry_txn_ids(db, user_id, txn_ids)
    if await legacy_entry_txn_ids(db, user_id, txn_ids):
        normalized_reasons = await mark_statement_economic_review_required(
            db, statement, ("legacy_unanchored_source_entry",)
        )
        return StatementPostingOutcome(
            status=StatementPostingStatus.REVIEW_REQUIRED,
            created_count=0,
            review_reasons=normalized_reasons,
        )

    # Also when every row is posted already, by Auto-Fill or by a person: this is what lets the statement in.
    if (
        preloaded_bank_account is None
        or preloaded_bank_account.user_id != user_id
        or (statement.account_id is not None and preloaded_bank_account.id != statement.account_id)
    ):
        preloaded_bank_account = await resolve_statement_posting_account(db, statement, user_id)
    await validate_statement_period_unique(db, statement, user_id, preloaded_bank_account.id)

    exclusions_fn = transfer_exclusions or accepted_transfer_txn_ids
    txns_to_post = [txn for txn in transactions if txn.id not in existing_entry_txn_ids]
    if not txns_to_post:
        clear_statement_economic_review_notice(statement)
        return StatementPostingOutcome(status=StatementPostingStatus.POSTED, created_count=0)

    resolved_base_currency = require_base_currency(base_currency)
    decided: set[UUID] = set()
    if compare_with_hand_entries:
        decided = await book_as_a_person_decided(
            db,
            user_id=user_id,
            transactions=txns_to_post,
            dependencies=ReviewedDispositionDependencies(trace_emitter, DispositionPolicy()),
            base_currency=resolved_base_currency,
        )
        txns_to_post = [txn for txn in txns_to_post if txn.id not in decided]
        if not txns_to_post:
            clear_statement_economic_review_notice(statement)
            return StatementPostingOutcome(status=StatementPostingStatus.POSTED, created_count=len(decided))
        # Before a row is posted, look for it among the entries the person typed in, whether or not matching ever ran.
        # An accepted match covers its row; a suggestion holds the approval below.
        await match_rows_with_hand_entries(
            db, user_id=user_id, transactions=txns_to_post, currency=resolved_base_currency
        )
    transfer_txn_ids = await exclusions_fn(db, txn_ids)
    awaiting_decision = await rows_awaiting_a_match_decision(db, user_id, [txn.id for txn in txns_to_post])
    policy = await statement_disposition_policy_for_user(db, user_id)
    policy_snapshot = current_statement_disposition_policy_snapshot(mode=disposition_mode, policy=policy)
    include_drafts = policy.version == AUTO_ACCEPT_POLICY_VERSION
    is_auto_accept = include_drafts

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
    execution_id = f"statement:{statement.id}:result:{result_id or statement.file_hash}"

    all_classifications, accounts_by_id = await _applied_classifications(
        db, [txn.id for txn in txns_to_post], user_id=user_id, include_drafts=True
    )
    filled_by_default = {
        txn_id for txn_id, (cl, _) in all_classifications.items() if (cl.tags or {}).get(FILLED_BY_DEFAULT_TAG) is True
    }
    unmatched_ids = {txn.id for txn in txns_to_post if txn.id not in transfer_txn_ids}
    potential_trades = [
        (txn, cl.confidence_score or 90)
        for txn in txns_to_post
        if txn.id in unmatched_ids
        and (pair := all_classifications.get(txn.id)) is not None
        and _classification_booking(cl := pair[0]) == "investment_trade"
        and (_classification_corrected(cl) or (is_auto_accept and (cl.confidence_score or 0) > 0))
    ]
    potential_named_transfers = [
        txn
        for txn in txns_to_post
        if txn.id in unmatched_ids
        and (pair := all_classifications.get(txn.id)) is not None
        and _classification_booking(cl := pair[0]) == "processing_leg"
        and (_classification_corrected(cl) or (is_auto_accept and (cl.confidence_score or 0) > 0))
    ]
    draft_txn_ids = (
        {
            txn_id
            for txn_id, (cl, _) in all_classifications.items()
            if cl.status == ClassificationStatus.DRAFT and txn_id in unmatched_ids
        }
        if include_drafts
        else set()
    )
    has_pre_posting_work = bool(
        disposition_mode is DispositionMode.ENFORCE
        and (potential_trades or (potential_named_transfers and post_named_transfers is not None) or draft_txn_ids)
    )

    def _build_planned(
        cls_map: dict[UUID, tuple[TransactionClassification, ClassificationRule]],
        acct_map: dict[UUID, AccountLike],
        covered_ids: set[UUID],
    ) -> list[
        tuple[
            AtomicTransactionView, IntentProposal | None, DispositionDecision, AccountLike | None, StatementTransaction
        ]
    ]:
        rows_planned: list[
            tuple[
                AtomicTransactionView,
                IntentProposal | None,
                DispositionDecision,
                AccountLike | None,
                StatementTransaction,
            ]
        ] = []
        for txn in txns_to_post:
            pair = cls_map.get(txn.id)
            classification, classification_rule = pair if pair is not None else (None, None)
            if (
                not include_drafts
                and classification is not None
                and classification.status == ClassificationStatus.DRAFT
            ):
                classification, classification_rule = None, None
            counter_account = None
            proposal = None
            if classification is not None and classification.account_id is not None and classification_rule is not None:
                counter_account = acct_map.get(classification.account_id)
                if counter_account is None:
                    raise ValidationFailedError("Applied classification references a missing account")
                proposal = _applied_proposal(
                    classification, classification_rule, counter_account, covered_by_match=txn.id in covered_ids
                )
            elif txn.id in covered_ids:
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
            if (
                proposal is not None
                and proposal.origin is not IntentProposalOrigin.MANUAL_ADJUDICATION
                and txn.id not in covered_ids
                and (
                    (classification is not None and classification.confidence_score is None)
                    or proposal.confidence is None
                    or proposal.confidence <= Decimal("0")
                    or _is_generic_fallback_proposal(proposal, counter_account)
                    or (
                        proposal.confidence < MIN_AUTO_DISPOSITION_CONFIDENCE
                        and _is_misc_counter_account(counter_account)
                    )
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
                        accepted_transfer_match=txn.id in covered_ids,
                        counter_account_id=counter_account.id if counter_account else None,
                        counter_account_type=counter_account.type.value if counter_account else None,
                    ),
                    mode=disposition_mode,
                )
            rows_planned.append((txn, proposal, decision, counter_account, transaction))
        return rows_planned

    async def _with_best_guesses(
        rows_planned: Sequence[
            tuple[
                AtomicTransactionView,
                IntentProposal | None,
                DispositionDecision,
                AccountLike | None,
                StatementTransaction,
            ]
        ],
    ) -> list[
        tuple[
            AtomicTransactionView, IntentProposal | None, DispositionDecision, AccountLike | None, StatementTransaction
        ]
    ]:
        if not is_auto_accept or disposition_mode is not DispositionMode.ENFORCE:
            return list(rows_planned)
        guessed = []
        for row in rows_planned:
            txn, _, decision, _, transaction = row
            if decision.status is DispositionStatus.REVIEW and txn.id not in awaiting_decision:
                row = await _best_guess(db, user_id, txn, transaction, policy)
            guessed.append(row)
        return guessed

    def _collect_early_reasons(
        rows_planned: Sequence[
            tuple[
                AtomicTransactionView,
                IntentProposal | None,
                DispositionDecision,
                AccountLike | None,
                StatementTransaction,
            ]
        ],
    ) -> list[str]:
        reasons = [
            decision.reason_code
            for _txn, _proposal, decision, _counter_account, _transaction in rows_planned
            if decision.status is DispositionStatus.REVIEW
        ]
        reasons.extend("match_pending" for txn, *_rest in rows_planned if txn.id in awaiting_decision)
        if disposition_mode is not DispositionMode.ENFORCE:
            reasons.extend(
                f"authoritative_command_not_applied_in_{disposition_mode.value}"
                for _txn, _proposal, decision, _counter_account, _transaction in rows_planned
                if decision.status is DispositionStatus.AUTHORITATIVE
            )
        return reasons

    async def _emit_traces_and_collect_missing(
        rows_planned: Sequence[
            tuple[
                AtomicTransactionView,
                IntentProposal | None,
                DispositionDecision,
                AccountLike | None,
                StatementTransaction,
            ]
        ],
    ) -> tuple[dict[UUID, TraceRecord], list[str]]:
        src_decisions: dict[UUID, TraceRecord] = {}
        records_list = await emit_disposition_trace_records_many(
            emitter=trace_emitter,
            user_id=user_id,
            execution_id=execution_id,
            occurred_at=occurred_at,
            inputs=[
                DispositionTraceInput(transaction=transaction, proposal=proposal, decision=decision)
                for _txn, proposal, decision, _counter_account, transaction in rows_planned
            ],
            policy_snapshot=policy_snapshot,
        )
        for (txn, *_rest), records in zip(rows_planned, records_list, strict=True):
            if records and records[-1].result is TraceResult.AUTHORITATIVE:
                src_decisions[txn.id] = records[-1]
        missing = [
            "source_authority_missing"
            for txn, _proposal, decision, _counter_account, _transaction in rows_planned
            if decision.should_apply and txn.id not in src_decisions
        ]
        return src_decisions, missing

    legs_posted = 0
    planned: list[
        tuple[
            AtomicTransactionView, IntentProposal | None, DispositionDecision, AccountLike | None, StatementTransaction
        ]
    ] = []
    source_decisions: dict[UUID, TraceRecord] = {}

    if not has_pre_posting_work:
        planned = await _with_best_guesses(_build_planned(all_classifications, accounts_by_id, transfer_txn_ids))
        early_reasons = _collect_early_reasons(planned)
        source_decisions, missing_reasons = await _emit_traces_and_collect_missing(planned)
        all_reasons = [*early_reasons, *missing_reasons]
        if all_reasons:
            normalized_reasons = await mark_statement_economic_review_required(db, statement, all_reasons)
            return StatementPostingOutcome(
                status=StatementPostingStatus.REVIEW_REQUIRED,
                created_count=0,
                review_reasons=normalized_reasons,
            )
    else:
        try:
            # Wrap pre-posting side effects + verification in one savepoint that releases automatically on exit
            # (zero .commit() calls) and rolls back atomically on ANY REVIEW_REQUIRED reason.
            async with db.begin_nested():
                if potential_trades:
                    await anchor_matched_investment_trades(
                        db, user_id=user_id, candidates=potential_trades, status=ReconciliationStatus.AUTO_ACCEPTED
                    )
                    transfer_txn_ids = await exclusions_fn(db, txn_ids)
                if potential_named_transfers and post_named_transfers is not None:
                    legs_posted = await post_named_transfers(db, user_id, potential_named_transfers)
                    transfer_txn_ids = await exclusions_fn(db, txn_ids)
                remaining_draft_ids = draft_txn_ids - transfer_txn_ids
                if remaining_draft_ids:
                    await promote_drafts_for_auto_accept(
                        db,
                        user_id,
                        [t for t in txns_to_post if t.id in remaining_draft_ids],
                        check_setting=False,
                    )
                cls_map, acct_map = await _applied_classifications(
                    db, [txn.id for txn in txns_to_post], user_id=user_id, include_drafts=include_drafts
                )
                planned = await _with_best_guesses(_build_planned(cls_map, acct_map, transfer_txn_ids))
                early_reasons = _collect_early_reasons(planned)
                if early_reasons:
                    raise _ReviewRequiredRollback(early_reasons, planned)
                source_decisions, missing_reasons = await _emit_traces_and_collect_missing(planned)
                if missing_reasons:
                    raise _ReviewRequiredRollback(missing_reasons, None)
        except _ReviewRequiredRollback as stop:
            if stop.planned is not None:
                await _emit_traces_and_collect_missing(stop.planned)
            normalized_reasons = await mark_statement_economic_review_required(db, statement, stop.reasons)
            return StatementPostingOutcome(
                status=StatementPostingStatus.REVIEW_REQUIRED,
                created_count=0,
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
        is_accepted = proposal is not None and proposal.origin is IntentProposalOrigin.MANUAL_ADJUDICATION
        requests.append(
            StatementEntryRequest(
                txn=txn,
                disposition=decision,
                counter_account=counter_account,
                source_decision=source_decision,
                source_type=(
                    JournalEntrySourceType.USER_CONFIRMED if is_accepted else JournalEntrySourceType.AUTO_PARSED
                ),
                named_by_person=is_accepted and txn.id not in filled_by_default,
                to_confirm=_nobody_is_sure(proposal),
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

    clear_statement_economic_review_notice(statement)
    return StatementPostingOutcome(
        status=StatementPostingStatus.POSTED, created_count=len(decided) + legs_posted + len(postings)
    )
