"""Deterministic candidate policy shared by live matching and its audit.

Ledger reads belong in this extension, not in the pure configuration layer.
History and optional AI I/O remain in the live matching adapter.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from datetime import date, timedelta
from decimal import Decimal
from itertools import combinations
from uuid import UUID

from src.extraction import AtomicTransactionView
from src.ledger import JournalEntryLike, JournalEntryStatus, fit_journal_memo
from src.reconciliation.base.config import MAX_COMBINATION_CANDIDATES, MatchCandidate, ReconciliationConfig
from src.reconciliation.base.scoring_engine import detect_transfer_pattern
from src.reconciliation.extension.entry_reads import (
    _candidate_is_better,
    entry_bank_side_amount,
    entry_total_amount,
    is_entry_balanced,
    settling_entries,
)
from src.reconciliation.extension.scoring import (
    extract_merchant_tokens,
    normalize_text,
    score_amount,
    score_business_logic,
    score_date,
    score_description,
    weighted_total,
)


def _within_combination_tolerance(
    combined: Decimal, transaction: AtomicTransactionView, config: ReconciliationConfig
) -> bool:
    """Whether a multi-entry ``combined`` total is within the matching amount band.

    The shared multi-entry guard, historically inlined verbatim at every 2-/3-entry
    combination site: the per-config band ``max(absolute, percent * |amount|)``
    widened 2x for combinations.

    Kept on raw ``Decimal`` magnitudes because callers first derive ``combined``
    from lines filtered by the non-null transaction currency. The helper
    compares magnitudes only and must never receive a cross-currency nominal sum.
    """
    tolerance = max(transaction.amount * config.amount_percent, config.amount_absolute)
    return abs(combined - transaction.amount) <= tolerance * 2


def prune_candidates(
    candidates: list[JournalEntryLike],
    *,
    txn_date: date,
    target_amount: Decimal,
    currency: str,
    limit: int = MAX_COMBINATION_CANDIDATES,
    direction: str | None = None,
    account_id: UUID | None = None,
) -> list[JournalEntryLike]:
    """Reduce candidates before combinational matching to avoid blow-ups.

    Prioritizes:
    1. Exact amount matches (within 1%)
    2. Then by absolute amount difference
    3. Then by date proximity
    """
    if len(candidates) <= limit:
        return candidates

    tolerance = target_amount * Decimal("0.01")  # 1% tolerance for "exact" match

    scored: list[tuple[int, Decimal, int, JournalEntryLike]] = []
    for entry in candidates:
        # With a direction, rank by what the entry moves on the row's account: a split entry's total is larger.
        amount = (
            entry_total_amount(entry, currency=currency)
            if direction is None
            else entry_bank_side_amount(entry, direction, currency=currency, account_id=account_id)
        )
        amount_diff = abs(amount - target_amount)
        date_diff = abs((txn_date - entry.entry_date).days)
        # Exact match bonus: 0 if within tolerance, 1 otherwise
        exact_match = 0 if amount_diff <= tolerance else 1
        scored.append((exact_match, amount_diff, date_diff, entry))

    # Sort by: exact match first, then amount diff, then date diff
    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    return [entry for _, _, _, entry in scored[:limit]]


def build_many_to_one_groups(
    transactions: Iterable[AtomicTransactionView],
    account_ids: Mapping[UUID, UUID] | None = None,
) -> list[list[AtomicTransactionView]]:
    """Group transactions that look like batch payments from one account."""
    groups: dict[str, list[AtomicTransactionView]] = {}
    keywords = {"batch", "bulk", "settlement", "aggregate"}
    for txn in transactions:
        key = normalize_text(txn.description)
        if not key:
            continue
        if not any(keyword in key for keyword in keywords):
            continue
        account_id = account_ids.get(txn.id) if account_ids else None
        group_key = f"{key}:{txn.txn_date.isoformat()}:{txn.direction}:{txn.currency}:{account_id}"
        groups.setdefault(group_key, []).append(txn)
    return [group for group in groups.values() if len(group) > 1]


def _find_transfer_candidates(
    pending_txns: list[AtomicTransactionView],
    atomic_txns: list[JournalEntryLike],
    pattern_scores: dict[str, float],
    config: ReconciliationConfig,
) -> list[tuple[AtomicTransactionView, MatchCandidate, AtomicTransactionView | None]]:
    """Identify transfer-pattern transactions and return scored candidates.

    Pure scoring function: no DB access. Each result is
    (bank_txn, candidate_with_score_100, paired_txn_or_None).
    The paired_txn is always None here because actual pairing (find_transfer_pairs)
    happens after all phases in execute_matching.
    """
    _ = (atomic_txns, pattern_scores, config)
    results: list[tuple[AtomicTransactionView, MatchCandidate, AtomicTransactionView | None]] = []
    for txn in pending_txns:
        if not detect_transfer_pattern(txn.description):
            continue
        direction_key = "transfer_out" if txn.direction == "OUT" else "transfer_in"
        candidate = MatchCandidate(
            journal_entry_ids=[],  # Will be populated by orchestrator after DB write
            score=100,
            breakdown={direction_key: 100.0},
        )
        results.append((txn, candidate, None))
    return results


def _cap_for_amount_gap(score: int, breakdown: Mapping[str, float | str], config: ReconciliationConfig) -> int:
    """Only the same amount reaches auto-accept, however strong the other evidence is."""
    return min(score, config.auto_accept - 1) if "amount_gap" in breakdown else score


def _score_rule_candidate(
    transaction: AtomicTransactionView,
    entries: list[JournalEntryLike],
    config: ReconciliationConfig,
    *,
    amount: Decimal,
    is_group: bool,
    history_score: float,
    total_amount: Decimal | None = None,
    account_id: UUID | None = None,
) -> MatchCandidate:
    """Score loaded evidence without performing history or provider I/O."""
    if total_amount is None:
        total_amount = sum(
            (
                entry_bank_side_amount(
                    entry, transaction.direction, currency=transaction.currency, account_id=account_id
                )
                for entry in entries
            ),
            Decimal("0.00"),
        )
    txn_description = (
        fit_journal_memo(transaction.description or "") if len(entries) == 1 else (transaction.description or "")
    )
    scores = {
        "amount": score_amount(amount, total_amount, config, is_multi=is_group or len(entries) > 1),
        "date": max(score_date(transaction.txn_date, entry.entry_date, config) for entry in entries),
        "description": score_description(txn_description, " / ".join(entry.memo for entry in entries).strip()),
        "business": min(score_business_logic(transaction, entry) for entry in entries) if entries else 0.0,
        "history": history_score,
    }
    if is_group:
        scores["many_to_one_bonus"] = 10.0
        scores["amount"] = min(100.0, scores["amount"] + 5.0)
    candidate = MatchCandidate(
        journal_entry_ids=[str(entry.id) for entry in entries],
        score=weighted_total(scores, config),
        breakdown=dict(scores),
    )
    if amount != total_amount:
        candidate.breakdown["amount_gap"] = str(abs(amount - total_amount))
    return candidate


def _normal_entry_combinations(
    transaction: AtomicTransactionView,
    candidates: list[JournalEntryLike],
    config: ReconciliationConfig,
    *,
    base_currency: str,
    account_id: UUID | None = None,
) -> Iterator[list[JournalEntryLike]]:
    """Enumerate balanced singles and amount-eligible pairs/triples once."""
    balanced = [entry for entry in candidates if is_entry_balanced(entry, base_currency=base_currency)]
    for entry in balanced:
        yield [entry]

    if len(balanced) < 2:
        return

    amount_by_id = {
        entry.id: entry_bank_side_amount(
            entry, transaction.direction, currency=transaction.currency, account_id=account_id
        )
        for entry in balanced
    }

    for e0, e1 in combinations(balanced, 2):
        combined = amount_by_id[e0.id] + amount_by_id[e1.id]
        if _within_combination_tolerance(combined, transaction, config):
            yield [e0, e1]

    for e0, e1, e2 in combinations(balanced, 3):
        combined = amount_by_id[e0.id] + amount_by_id[e1.id] + amount_by_id[e2.id]
        if _within_combination_tolerance(combined, transaction, config):
            yield [e0, e1, e2]


def _date_candidates(
    entries: list[JournalEntryLike], txn_date: date, config: ReconciliationConfig
) -> list[JournalEntryLike]:
    start = txn_date - timedelta(days=config.date_days)
    end = txn_date + timedelta(days=config.date_days)
    return [entry for entry in entries if start <= entry.entry_date <= end]


def _history_score(transaction: AtomicTransactionView, pattern_scores: dict[str, float]) -> float:
    tokens = extract_merchant_tokens(transaction.description)
    return pattern_scores.get(tokens[0], 0.0) if tokens else 0.0


def _find_many_to_one_candidates(
    pending_txns: list[AtomicTransactionView],
    atomic_txns: list[JournalEntryLike],
    pattern_scores: dict[str, float],
    config: ReconciliationConfig,
    *,
    base_currency: str,
) -> list[tuple[AtomicTransactionView, MatchCandidate]]:
    """Evaluate batch groups with the live rule score and source ordering."""
    results: list[tuple[AtomicTransactionView, MatchCandidate]] = []
    entries_by_id = {str(entry.id): entry for entry in atomic_txns}
    for group in build_many_to_one_groups(pending_txns):
        transaction = group[0]
        amount = sum((txn.amount for txn in group), Decimal("0.00"))
        txn_date = max(txn.txn_date for txn in group)
        candidates = prune_candidates(
            settling_entries(
                _date_candidates(atomic_txns, txn_date, config),
                transaction.direction,
                currency=transaction.currency,
                account_id=None,
            ),
            txn_date=txn_date,
            target_amount=amount,
            currency=transaction.currency,
        )
        best = None
        for entry in candidates:
            if not is_entry_balanced(entry, base_currency=base_currency):
                continue
            candidate = _score_rule_candidate(
                transaction,
                [entry],
                config,
                amount=amount,
                is_group=True,
                history_score=_history_score(transaction, pattern_scores),
                total_amount=entry_bank_side_amount(entry, transaction.direction, currency=transaction.currency),
            )
            candidate.score = _cap_for_amount_gap(candidate.score, candidate.breakdown, config)
            candidate.breakdown["group_total"] = str(amount)
            if candidate.score >= config.pending_review and _candidate_is_better(candidate, best, entries_by_id):
                best = candidate
        if best:
            results.append((transaction, best))
    return results


def _find_normal_candidates(
    pending_txns: list[AtomicTransactionView],
    atomic_txns: list[JournalEntryLike],
    pattern_scores: dict[str, float],
    config: ReconciliationConfig,
    *,
    base_currency: str,
) -> list[tuple[AtomicTransactionView, MatchCandidate]]:
    """Evaluate journal evidence with the live enumeration, rules and ordering."""
    results: list[tuple[AtomicTransactionView, MatchCandidate]] = []
    entries_by_id = {str(entry.id): entry for entry in atomic_txns}
    consumed_entry_ids: set[str] = set()
    for transaction in pending_txns:
        available_entries = [
            entry
            for entry in _date_candidates(atomic_txns, transaction.txn_date, config)
            if str(entry.id) not in consumed_entry_ids
            and getattr(entry, "status", None) != JournalEntryStatus.RECONCILED
        ]
        candidates = prune_candidates(
            settling_entries(available_entries, transaction.direction, currency=transaction.currency, account_id=None),
            txn_date=transaction.txn_date,
            target_amount=transaction.amount,
            currency=transaction.currency,
        )
        best = None
        for entries in _normal_entry_combinations(transaction, candidates, config, base_currency=base_currency):
            candidate = _score_rule_candidate(
                transaction,
                entries,
                config,
                amount=transaction.amount,
                is_group=False,
                history_score=_history_score(transaction, pattern_scores),
            )
            candidate.score = _cap_for_amount_gap(candidate.score, candidate.breakdown, config)
            if len(entries) > 1:
                candidate.breakdown["multi_entry"] = len(entries) - 1
            if _candidate_is_better(candidate, best, entries_by_id):
                best = candidate
        if best and best.score >= config.pending_review:
            results.append((transaction, best))
            consumed_entry_ids.update(best.journal_entry_ids)
    return results
