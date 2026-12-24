"""Deterministic candidate policy of live matching: pruning, grouping and rule scoring.

Ledger reads belong in this extension, not in the pure configuration layer.
History and optional AI I/O remain in the live matching adapter.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from datetime import date
from decimal import Decimal
from itertools import combinations
from uuid import UUID

from src.extraction import AtomicTransactionView
from src.ledger import JournalEntryLike, fit_journal_memo
from src.reconciliation.base.config import MAX_COMBINATION_CANDIDATES, MatchCandidate, ReconciliationConfig
from src.reconciliation.extension.entry_reads import (
    entry_bank_side_amount,
    entry_total_amount,
    is_entry_balanced,
)
from src.reconciliation.extension.scoring import (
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
