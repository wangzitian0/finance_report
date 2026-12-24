"""Reconciliation matching engine."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import STATEMENT_SOURCE_TYPES, JournalEntrySourceType
from src.extraction import (
    AtomicTransactionView,
    get_atomic_transaction_user_ids,
    reconciliation_enabled,
)
from src.ledger import (
    JournalEntryLike,
    find_transfer_pairs,
    list_journal_entry_owners_by_ids,
    mark_journal_entry_reconciled,
)
from src.llm import ModelCallFailed, ai_semantic_score
from src.observability import get_logger, record_reconciliation_match_outcome
from src.reconciliation.base.config import (
    MatchCandidate,
    ReconciliationConfig,
)
from src.reconciliation.base.entry_claims import EntryClaims
from src.reconciliation.base.prompts import build_reconciliation_prompt
from src.reconciliation.base.repository import ReconciliationRepository
from src.reconciliation.extension.candidate_policy import (
    _normal_entry_combinations,
    _cap_for_amount_gap,
    _score_rule_candidate,
    build_many_to_one_groups,
    prune_candidates,
)
from src.reconciliation.extension.config import load_reconciliation_config
from src.reconciliation.extension.entry_reads import is_entry_balanced, settling_entries
from src.reconciliation.extension.repository import (
    HAND_RECORDED,
    SqlReconciliationRepository,
    statement_account_ids,
)
from src.reconciliation.extension.scoring import extract_merchant_tokens, score_description, score_pattern
from src.reconciliation.extension.transfer_pairs import paired_transfer_entry_ids, persist_transfer_pairs
from src.reconciliation.orm.reconciliation import (
    ReconciliationMatch,
    ReconciliationMatchJournalEntry,
    ReconciliationStatus,
)

logger = get_logger(__name__)


@dataclass(frozen=True)
class MatchingContext:
    """Stable dependencies and run-scoped closures shared by the matching phases."""

    config: ReconciliationConfig
    base_currency: str
    entries_by_id: dict[str, JournalEntryLike]
    get_candidates_for_date: Callable[[date], list[JournalEntryLike]]
    get_cached_pattern_score: Callable[[AtomicTransactionView], Awaitable[float]]
    semantic_scores: Mapping[str, int | None] | None = None
    claims: EntryClaims = field(default_factory=EntryClaims)
    # The account of each row's statement; a row is absent while its statement has no account.
    account_ids: Mapping[UUID, UUID] = field(default_factory=dict)


async def acquire_matching_run_lock(db: AsyncSession, *, user_id: UUID) -> None:
    """Serialize overlapping matching runs per user on PostgreSQL (#2890)."""
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    lock_key = int.from_bytes(
        hashlib.blake2b(f"reconciliation_matching:{user_id}".encode(), digest_size=8).digest(),
        "big",
        signed=True,
    )
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})


def _build_candidate_semantic_prompt(
    transaction: AtomicTransactionView,
    entries: Sequence[JournalEntryLike],
    scores: Mapping[str, float | str],
) -> str | None:
    """Build the semantic scoring prompt for a candidate match when an entry is present."""
    primary_entry = entries[0] if entries else None
    if primary_entry is None:
        return None
    date_diff = abs((transaction.txn_date - primary_entry.entry_date).days)
    amount_pct = float(scores.get("amount", 0.0))
    return build_reconciliation_prompt(
        txn_description=transaction.description,
        entry_memo=primary_entry.memo or "",
        date_diff_days=date_diff,
        amount_match_pct=amount_pct,
    )


async def _score_or_none(prompt: str) -> tuple[int | None, bool]:
    """Return the semantic score and False, or None and True when the model call failed (it is counted at the source)."""
    try:
        return await ai_semantic_score(prompt), False
    except ModelCallFailed:
        return None, True


async def _calculate_candidate_score(
    db: AsyncSession,
    transaction: AtomicTransactionView,
    entries: list[JournalEntryLike],
    config: ReconciliationConfig,
    user_id: UUID,
    *,
    amount: Decimal,
    is_group: bool,
    history_score: float | None,
    semantic_scores: Mapping[str, int | None] | None = None,
    account_id: UUID | None = None,
) -> MatchCandidate:
    """Calculate the common score after the public mode selected semantics."""
    if history_score is None:
        history_score = await score_pattern(db, transaction, config, user_id=user_id)
    candidate = _score_rule_candidate(
        transaction,
        entries,
        config,
        amount=amount,
        is_group=is_group,
        history_score=history_score,
        account_id=account_id,
    )
    total = candidate.score
    scores = candidate.breakdown

    # Semantic adjudication for candidates below auto-accept whose hard amount invariant matches.
    if (
        config.enable_ai_reconciliation
        and total < config.auto_accept
        and (60 <= total or scores.get("amount", 0.0) >= 80.0)
    ):
        prompt = _build_candidate_semantic_prompt(transaction, entries, scores)
        if prompt is not None:
            if semantic_scores is not None:
                semantic = semantic_scores.get(prompt)
                unavailable = prompt in semantic_scores and semantic is None
            else:
                semantic, unavailable = await _score_or_none(prompt)
            if semantic is not None:
                total = max(0, min(100, int(semantic)))
                scores["ai_semantic"] = float(semantic)
                scores["hybrid_applied"] = 1.0
            elif unavailable:
                # Preserve algorithmic total untouched when the model call fails.
                scores["ai_semantic_unavailable"] = 1.0

    candidate.score = _cap_for_amount_gap(total, scores, config)
    return candidate


async def score_single(
    db: AsyncSession,
    transaction: AtomicTransactionView,
    entries: list[JournalEntryLike],
    config: ReconciliationConfig,
    user_id: UUID,
    *,
    history_score: float | None = None,
    semantic_scores: Mapping[str, int | None] | None = None,
    account_id: UUID | None = None,
) -> MatchCandidate:
    """Score a normal single- or multi-entry candidate against one transaction."""
    return await _calculate_candidate_score(
        db,
        transaction,
        entries,
        config,
        user_id,
        amount=transaction.amount,
        is_group=False,
        history_score=history_score,
        semantic_scores=semantic_scores,
        account_id=account_id,
    )


async def score_group(
    db: AsyncSession,
    transaction: AtomicTransactionView,
    entries: list[JournalEntryLike],
    config: ReconciliationConfig,
    user_id: UUID,
    *,
    group_amount: Decimal,
    history_score: float | None = None,
    semantic_scores: Mapping[str, int | None] | None = None,
    account_id: UUID | None = None,
) -> MatchCandidate:
    """Score a many-transactions-to-one-entry candidate with its group total."""
    return await _calculate_candidate_score(
        db,
        transaction,
        entries,
        config,
        user_id,
        amount=group_amount,
        is_group=True,
        history_score=history_score,
        semantic_scores=semantic_scores,
        account_id=account_id,
    )


def _collect_ambiguous_semantic_prompts(
    *,
    transactions: Sequence[AtomicTransactionView],
    config: ReconciliationConfig,
    base_currency: str,
    get_candidates_for_date: Callable[[date], list[JournalEntryLike]],
    history_scores: Mapping[UUID, float],
    account_ids: Mapping[UUID, UUID] | None = None,
    claims: EntryClaims | None = None,
) -> list[str]:
    """Collect unique semantic prompts for candidates scoring in the 60-84 hybrid range."""
    prompts: list[str] = []
    seen: set[str] = set()

    def _record_if_ambiguous(
        transaction: AtomicTransactionView,
        entries: Sequence[JournalEntryLike],
        candidate: MatchCandidate,
    ) -> None:
        if not (
            candidate.score < config.auto_accept
            and (60 <= candidate.score or candidate.breakdown.get("amount", 0.0) >= 80.0)
        ):
            return
        prompt = _build_candidate_semantic_prompt(transaction, entries, candidate.breakdown)
        if prompt is not None and prompt not in seen:
            seen.add(prompt)
            prompts.append(prompt)

    account_ids = account_ids or {}
    claims = claims or EntryClaims()
    for group in build_many_to_one_groups(transactions, account_ids):
        group_total = sum((txn.amount for txn in group), Decimal("0.00"))
        group_date = max(txn.txn_date for txn in group)
        account_id = account_ids.get(group[0].id)
        candidates = settling_entries(
            [e for e in get_candidates_for_date(group_date) if claims.is_free(e, account_id, group[0].id)],
            group[0].direction,
            currency=group[0].currency,
            account_id=account_id,
        )
        if not candidates:
            continue
        candidates = prune_candidates(
            candidates,
            txn_date=group_date,
            target_amount=group_total,
            currency=group[0].currency,
            direction=group[0].direction,
            account_id=account_id,
        )
        history_score = history_scores.get(group[0].id, 0.0)
        for entry in candidates:
            if not is_entry_balanced(entry, base_currency=base_currency):
                continue
            candidate = _score_rule_candidate(
                group[0],
                [entry],
                config,
                amount=group_total,
                is_group=True,
                history_score=history_score,
                account_id=account_id,
            )
            _record_if_ambiguous(group[0], [entry], candidate)

    for txn in transactions:
        account_id = account_ids.get(txn.id)
        available_entries = [e for e in get_candidates_for_date(txn.txn_date) if claims.is_free(e, account_id, txn.id)]
        candidates = prune_candidates(
            settling_entries(available_entries, txn.direction, currency=txn.currency, account_id=account_id),
            txn_date=txn.txn_date,
            target_amount=txn.amount,
            currency=txn.currency,
            direction=txn.direction,
            account_id=account_id,
        )
        if not candidates:
            continue
        history_score = history_scores.get(txn.id, 0.0)
        for entries in _normal_entry_combinations(
            txn,
            candidates,
            config,
            base_currency=base_currency,
            account_id=account_id,
        ):
            candidate = _score_rule_candidate(
                txn,
                entries,
                config,
                amount=txn.amount,
                is_group=False,
                history_score=history_score,
                account_id=account_id,
            )
            _record_if_ambiguous(txn, entries, candidate)

    return prompts


async def _resolve_semantic_scores(
    prompts: Sequence[str],
    *,
    max_concurrency: int = 5,
) -> dict[str, int | None]:
    """Evaluate unique semantic prompts concurrently outside database transactions.

    A prompt whose model call failed maps to None. Any other error is a bug: it cancels the other calls and leaves.
    """
    unique_prompts = list(dict.fromkeys(prompts))
    if not unique_prompts:
        return {}
    semaphore = asyncio.Semaphore(max(1, max_concurrency))

    async def _evaluate(prompt: str) -> tuple[str, int | None]:
        async with semaphore:
            score, _unavailable = await _score_or_none(prompt)
            return prompt, score

    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(_evaluate(prompt)) for prompt in unique_prompts]
    except BaseExceptionGroup as failure:
        # One error of the group is the error of the run: re-raise it as it is, so that a caller sees its type
        # and its cause. The other errors of the group are logged, not dropped.
        for other in failure.exceptions[1:]:
            logger.error("Another semantic score task failed", error_type=type(other).__name__)
        raise failure.exceptions[0]
    return dict(task.result() for task in tasks)


async def accepted_transfer_txn_ids(db: AsyncSession, txn_ids: Sequence[UUID]) -> set[UUID]:
    """Return atomic-transaction IDs covered by a live accepted match with journal entries."""
    ids = list(txn_ids)
    if not ids:
        return set()
    result = await db.execute(
        select(ReconciliationMatch).where(
            ReconciliationMatch.atomic_txn_id.in_(ids),
            ReconciliationMatch.status.in_([ReconciliationStatus.AUTO_ACCEPTED, ReconciliationStatus.ACCEPTED]),
            ReconciliationMatch.superseded_by_id.is_(None),
        )
    )
    return {match.atomic_txn_id for match in result.scalars().all() if match.journal_entry_ids}


def _candidates_by_date(
    candidates: Sequence[JournalEntryLike], config: ReconciliationConfig
) -> Callable[[date], list[JournalEntryLike]]:
    window = timedelta(days=config.date_days)
    return lambda day: [entry for entry in candidates if day - window <= entry.entry_date <= day + window]


def _pattern_scores(
    db: AsyncSession, config: ReconciliationConfig, user_id: UUID
) -> Callable[[AtomicTransactionView], Awaitable[float]]:
    """Cache pattern scores by merchant to avoid repeated DB hits for similar rows."""
    cache: dict[str, float] = {}

    async def get_cached_pattern_score(txn: AtomicTransactionView) -> float:
        tokens = extract_merchant_tokens(txn.description)
        if not tokens:
            return 0.0
        token = tokens[0]
        if token not in cache:
            cache[token] = await score_pattern(db, txn, config, user_id=user_id)
        return cache[token]

    return get_cached_pattern_score


async def match_rows_with_booked_entries(
    db: AsyncSession,
    *,
    user_id: UUID,
    transactions: Sequence[AtomicTransactionView],
    currency: str,
    repository: ReconciliationRepository | None = None,
) -> list[ReconciliationMatch]:
    """Look for rows that are about to be posted in the books: their money may be there already.

    The system posts a statement row only after this. It looks at two kinds of entry, with no model call. An entry
    that the row of another account posted, and that names this row's account, covers the row (the counterpart
    phase). An entry that the person typed in is compared as the matching run compares it: an auto-accepted match
    covers its row, and a suggestion holds the approval. A row that has a match already, a rejected one too, has had
    its answer. A row is compared only with entries that move the account it will be posted to; a row whose account
    is not known yet is not compared.
    """
    if not transactions:
        return []
    repo = repository if repository is not None else SqlReconciliationRepository(db)
    config = replace(load_reconciliation_config(), enable_ai_reconciliation=False)
    window = timedelta(days=config.date_days)
    dates = [txn.txn_date for txn in transactions]
    bounds = {"user_id": user_id, "start_date": min(dates) - window, "end_date": max(dates) + window}
    compared = (*HAND_RECORDED, *STATEMENT_SOURCE_TYPES)
    amounts = {txn.amount for txn in transactions}

    def _may_hold_a_row(entry: JournalEntryLike) -> bool:
        return entry.source_type in HAND_RECORDED or (
            entry.source_id is not None and any(line.amount in amounts for line in entry.lines)
        )

    if not any(_may_hold_a_row(e) for e in await repo.list_journal_candidates(**bounds, source_types=compared)):
        return []
    # A match claims its entry. Take the matching run's lock, then read again, so two claims cannot cross.
    await acquire_matching_run_lock(db, user_id=user_id)
    entries = await repo.list_journal_candidates(**bounds, source_types=compared)
    answered = await repo.transactions_with_a_match([txn.id for txn in transactions])
    account_ids = await statement_account_ids(db, transactions, user_id=user_id)
    rows = [txn for txn in transactions if txn.id in account_ids and txn.id not in answered]
    if not rows:
        return []

    context = MatchingContext(
        config=config,
        base_currency=currency,
        entries_by_id={str(entry.id): entry for entry in entries},
        get_candidates_for_date=_candidates_by_date(entries, config),
        get_cached_pattern_score=_pattern_scores(db, config, user_id),
        account_ids=account_ids,
        claims=await repo.load_entry_claims(user_id=user_id, entries=entries),
    )
    # Imported here so phase modules can import this module's typed helpers without a cycle.
    from src.reconciliation.extension.phases import run_counterpart_phase

    matched_txn_ids: set[UUID] = set()
    matches = await run_counterpart_phase(
        db,
        transactions=rows,
        matched_txn_ids=matched_txn_ids,
        context=context,
        repository=repo,
        user_id=user_id,
    )
    # Only a hand-recorded entry is compared by score. A statement's own posting of another row is not this row's.
    hand_recorded = [entry for entry in entries if entry.source_type in HAND_RECORDED]
    by_hand = replace(context, get_candidates_for_date=_candidates_by_date(hand_recorded, config))
    matches.extend(await _match_against_books(db, rows, matched_txn_ids, by_hand, repo, user_id))
    await db.flush()
    await sync_reconciliation_matches_journal_entry_links_batch(
        db, matches, user_id=user_id, known_candidates=context.entries_by_id
    )
    for match in matches:
        record_reconciliation_match_outcome(outcome=match.status.value)
    if matches:
        logger.info(
            "Rows matched to booked entries before posting",
            user_id=str(user_id),
            rows=len(rows),
            matched=len(matches),
            covered=sum(match.status is ReconciliationStatus.AUTO_ACCEPTED for match in matches),
        )
    return matches


async def _match_against_books(
    db: AsyncSession,
    transactions: list[AtomicTransactionView],
    matched_txn_ids: set[UUID],
    context: MatchingContext,
    repository: ReconciliationRepository,
    user_id: UUID,
) -> list[ReconciliationMatch]:
    """Match rows to entries that are in the books: rows that sum to one entry first, then row by row."""
    # Imported here so phase modules can import this module's typed helpers without a cycle.
    from src.reconciliation.extension.phases import run_many_to_one_phase, run_normal_matching_phase

    matches: list[ReconciliationMatch] = []
    for run_phase in (run_many_to_one_phase, run_normal_matching_phase):
        matches.extend(
            await run_phase(
                db,
                transactions=transactions,
                matched_txn_ids=matched_txn_ids,
                context=context,
                repository=repository,
                user_id=user_id,
            )
        )
    return matches


def _mark_auto_accepted_entry_reconciled(entry: Any) -> None:
    mark_journal_entry_reconciled(entry, promote_source_type=JournalEntrySourceType.AUTO_MATCHED)


async def execute_matching(
    db: AsyncSession,
    *,
    user_id: UUID,
    currency: str,
    limit: int | None = None,
    repository: ReconciliationRepository | None = None,
    release_session_for_llm: bool = True,
) -> list[ReconciliationMatch]:
    """Execute reconciliation matching for pending transactions."""
    caller_in_tx = db.in_transaction()
    caller_has_uncommitted_state = bool(db.new or db.dirty or db.deleted)
    base_config = load_reconciliation_config()
    config = replace(
        base_config,
        enable_ai_reconciliation=await reconciliation_enabled(
            db, user_id, default=base_config.enable_ai_reconciliation
        ),
    )
    repo = repository if repository is not None else SqlReconciliationRepository(db)
    if repository is None:
        await acquire_matching_run_lock(db, user_id=user_id)

    # Read pending transactions from Layer 2 (atomic_transactions).
    transactions = await repo.list_pending_transactions(user_id, limit)

    if not transactions:
        return []

    # Optimization: Pre-fetch all candidates for the entire period to avoid an N+1 candidate query per transaction
    min_date = min(txn.txn_date for txn in transactions) - timedelta(days=config.date_days)
    max_date = max(txn.txn_date for txn in transactions) + timedelta(days=config.date_days)

    all_candidates = await repo.list_journal_candidates(
        user_id=user_id,
        start_date=min_date,
        end_date=max_date,
    )
    entries_by_id = {str(entry.id): entry for entry in all_candidates}

    matches: list[ReconciliationMatch] = []
    matched_txn_ids: set[UUID] = set()

    get_cached_pattern_score = _pattern_scores(db, config, user_id)

    account_ids = await statement_account_ids(db, transactions, user_id=user_id)
    claims = await repo.load_entry_claims(user_id=user_id, entries=all_candidates)
    semantic_scores: dict[str, int | None] | None = None
    if config.enable_ai_reconciliation:
        history_scores = {txn.id: await get_cached_pattern_score(txn) for txn in transactions}
        prompts = _collect_ambiguous_semantic_prompts(
            transactions=transactions,
            config=config,
            base_currency=currency,
            get_candidates_for_date=_candidates_by_date(all_candidates, config),
            history_scores=history_scores,
            account_ids=account_ids,
            claims=claims,
        )
        if prompts:
            if (
                release_session_for_llm
                and repository is None
                and not caller_in_tx
                and not caller_has_uncommitted_state
                and not db.new
                and not db.dirty
                and not db.deleted
            ):
                # Close the session so any injected FastAPI Ctx returns its DBAPI connection to the pool during LLM I/O.
                await db.close()
                semantic_scores = await _resolve_semantic_scores(prompts)
                await acquire_matching_run_lock(db, user_id=user_id)
                transactions = await repo.list_pending_transactions(user_id, limit)
                if not transactions:
                    return []
                min_date = min(txn.txn_date for txn in transactions) - timedelta(days=config.date_days)
                max_date = max(txn.txn_date for txn in transactions) + timedelta(days=config.date_days)
                all_candidates = await repo.list_journal_candidates(
                    user_id=user_id,
                    start_date=min_date,
                    end_date=max_date,
                )
                entries_by_id = {str(entry.id): entry for entry in all_candidates}
                account_ids = await statement_account_ids(db, transactions, user_id=user_id)
                claims = await repo.load_entry_claims(user_id=user_id, entries=all_candidates)
            else:
                semantic_scores = await _resolve_semantic_scores(prompts)
        else:
            semantic_scores = {}

    context = MatchingContext(
        config=config,
        base_currency=currency,
        entries_by_id=entries_by_id,
        get_candidates_for_date=_candidates_by_date(all_candidates, config),
        get_cached_pattern_score=get_cached_pattern_score,
        semantic_scores=semantic_scores,
        account_ids=account_ids,
        claims=claims,
    )

    from src.reconciliation.extension.phases import run_counterpart_phase, run_transfer_detection_phase

    # Journal evidence is authoritative; keyword-based transfer detection is
    # only a fallback for transactions left without a disposition.
    matches.extend(
        await run_counterpart_phase(
            db,
            transactions=transactions,
            matched_txn_ids=matched_txn_ids,
            context=context,
            repository=repo,
            user_id=user_id,
        )
    )
    matches.extend(await _match_against_books(db, transactions, matched_txn_ids, context, repo, user_id))

    matches.extend(
        await run_transfer_detection_phase(
            db,
            transactions=transactions,
            matched_txn_ids=matched_txn_ids,
            repository=repo,
            user_id=user_id,
            base_currency=currency,
        )
    )

    # Materialize normalized anchors before pairing so pair persistence resolves
    # ledger entries back to the winning disposition heads.
    try:
        await db.flush()
        await sync_reconciliation_matches_journal_entry_links_batch(
            db,
            matches,
            user_id=user_id,
            known_candidates=entries_by_id,
        )
    except Exception as e:
        logger.error(
            "Reconciliation flush failed",
            user_id=str(user_id),
            matches_attempted=len(matches),
            error=str(e),
            error_type=type(e).__name__,
        )
        raise

    # Auto-pair transfers only after every current disposition is durable in
    # the transaction. Pair persistence is idempotent under unique leg indexes.
    # Find and pair transfers automatically per common/ledger/readme.md
    try:
        paired_ids = await paired_transfer_entry_ids(db, user_id=user_id)
        transfer_pairs = await find_transfer_pairs(
            db,
            user_id,
            currency=currency,
            description_scorer=score_description,
            threshold=85,
            exclude_entry_ids=paired_ids,
        )
    except Exception as e:
        from src.observability import record_core_loop_degraded

        record_core_loop_degraded(stage="reconciliation_transfer_pairing", reason=type(e).__name__)
        logger.error(
            "Failed to auto-pair transfers",
            user_id=str(user_id),
            error=str(e),
            error_type=type(e).__name__,
        )
        raise

    if transfer_pairs:
        await persist_transfer_pairs(db, transfer_pairs, base_currency=currency)
        logger.info(
            "Auto-pairing complete",
            user_id=str(user_id),
            pairs_found=len(transfer_pairs),
        )

    # : emit one business metric per resolved match, labelled by its
    # final disposition (auto_accepted / pending_review / rejected). Low
    # cardinality — the label is the bounded ReconciliationStatus enum value.
    for created_match in matches:
        record_reconciliation_match_outcome(outcome=created_match.status.value)

    return matches


def _parse_unique_uuids(raw_values: Iterable[object]) -> list[UUID]:
    parsed: list[UUID] = []
    seen: set[UUID] = set()
    for raw in raw_values:
        try:
            uid = UUID(str(raw))
        except (TypeError, ValueError):
            continue
        if uid not in seen:
            seen.add(uid)
            parsed.append(uid)
    return parsed


def _collect_known_candidates_by_user(
    known_candidates: Mapping[UUID, JournalEntryLike] | Iterable[JournalEntryLike | UUID | str] | None,
    user_id: UUID | None,
) -> dict[UUID, set[UUID]]:
    known_by_user: dict[UUID, set[UUID]] = {}
    if known_candidates is None:
        return known_by_user
    items = known_candidates.values() if isinstance(known_candidates, Mapping) else known_candidates
    for item in items:
        if not isinstance(item, UUID | str):
            item_id = getattr(item, "id", None)
            item_user_id = getattr(item, "user_id", None)
            if item_id is not None and item_user_id is not None:
                known_by_user.setdefault(item_user_id, set()).add(item_id)
        elif user_id is not None and isinstance(item, UUID | str):
            try:
                known_by_user.setdefault(user_id, set()).add(item if isinstance(item, UUID) else UUID(item))
            except (TypeError, ValueError):
                pass
    return known_by_user


async def sync_reconciliation_matches_journal_entry_links_batch(
    db: AsyncSession,
    matches: Sequence[ReconciliationMatch],
    *,
    user_id: UUID | None = None,
    known_candidates: Mapping[UUID, JournalEntryLike] | Iterable[JournalEntryLike | UUID | str] | None = None,
) -> None:
    """Batch synchronize trusted reconciliation anchor links from compatibility JSONB lists."""
    if not matches:
        return
    if any(m.id is None for m in matches):
        await db.flush()

    target_ids_by_match = {match: _parse_unique_uuids(match.journal_entry_ids or []) for match in matches}
    all_target_ids = {eid for ids in target_ids_by_match.values() for eid in ids}

    if all_target_ids:
        if user_id is not None:
            match_user_ids: dict[ReconciliationMatch, UUID | None] = {match: user_id for match in matches}
        else:
            txn_ids = [match.atomic_txn_id for match in matches if match.atomic_txn_id is not None]
            txn_user_map = await get_atomic_transaction_user_ids(db, txn_ids)
            match_user_ids = {match: txn_user_map.get(match.atomic_txn_id) for match in matches}

        known_valid_by_user = _collect_known_candidates_by_user(known_candidates, user_id)
        unresolved_target_ids = {
            eid
            for match, t_ids in target_ids_by_match.items()
            if (m_uid := match_user_ids.get(match)) is not None
            for eid in t_ids
            if eid not in known_valid_by_user.get(m_uid, set())
        }
        if unresolved_target_ids:
            for eid, e_uid in await list_journal_entry_owners_by_ids(db, entry_ids=unresolved_target_ids):
                known_valid_by_user.setdefault(e_uid, set()).add(eid)

        for match in matches:
            m_uid = match_user_ids.get(match)
            valid_entries = known_valid_by_user.get(m_uid, set()) if m_uid is not None else set()
            target_ids_by_match[match] = [eid for eid in target_ids_by_match[match] if eid in valid_entries]

    match_ids = [match.id for match in matches if match.id is not None]
    existing_by_match: dict[UUID, set[UUID]] = {}
    if match_ids:
        for m_id, j_id in (
            await db.execute(
                select(
                    ReconciliationMatchJournalEntry.match_id, ReconciliationMatchJournalEntry.journal_entry_id
                ).where(ReconciliationMatchJournalEntry.match_id.in_(match_ids))
            )
        ).all():
            existing_by_match.setdefault(m_id, set()).add(j_id)

    for match in matches:
        if match.id is None:
            continue
        existing_ids = existing_by_match.get(match.id, set())
        target_ids = target_ids_by_match.get(match, [])
        if stale_ids := existing_ids - set(target_ids):
            await db.execute(
                delete(ReconciliationMatchJournalEntry).where(
                    ReconciliationMatchJournalEntry.match_id == match.id,
                    ReconciliationMatchJournalEntry.journal_entry_id.in_(stale_ids),
                )
            )
        for ordinal_entry_id in target_ids:
            if ordinal_entry_id not in existing_ids:
                db.add(ReconciliationMatchJournalEntry(match_id=match.id, journal_entry_id=ordinal_entry_id))

    await db.flush()


def auto_accept(match_score: int, config: ReconciliationConfig) -> bool:
    """Return True if match score meets auto-accept threshold."""
    return match_score >= config.auto_accept
