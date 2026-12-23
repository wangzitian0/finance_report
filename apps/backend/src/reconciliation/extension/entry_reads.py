"""Ledger-dependent entry reads and candidate ordering for matching."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

from src.audit import source_type_rank
from src.audit.money import Currency, Money
from src.ledger import AccountType, Direction, JournalEntryLike, ValidationError, validate_journal_balance
from src.reconciliation.base.config import MatchCandidate


def _candidate_source_rank(candidate: MatchCandidate, entries_by_id: dict[str, JournalEntryLike]) -> int:
    """Return the highest source_type trust rank among a candidate's entries."""
    return max(
        (source_type_rank(entries_by_id[entry_id].source_type) for entry_id in candidate.journal_entry_ids), default=0
    )


def _candidate_is_better(
    candidate: MatchCandidate,
    best: MatchCandidate | None,
    entries_by_id: dict[str, JournalEntryLike],
) -> bool:
    """Prefer higher score, then higher source_type trust for deterministic conflict resolution."""
    if best is None:
        return True
    if candidate.score != best.score:
        return candidate.score > best.score

    candidate_rank = _candidate_source_rank(candidate, entries_by_id)
    best_rank = _candidate_source_rank(best, entries_by_id)
    if candidate_rank > best_rank:
        candidate.breakdown["source_type_winner_rank"] = float(candidate_rank)
        candidate.breakdown["source_type_loser_rank"] = float(best_rank)
        return True
    if candidate_rank < best_rank:
        best.breakdown["source_type_winner_rank"] = float(best_rank)
        best.breakdown["source_type_loser_rank"] = float(candidate_rank)
    return False


def entry_total_amount(entry: JournalEntryLike, *, currency: str) -> Decimal:
    """Return debit magnitude in one explicit transaction currency."""
    lines = getattr(entry, "lines", None)
    if lines is None:
        amount = getattr(entry, "amount", None)
        return amount if isinstance(amount, Decimal) else Decimal("0.00")
    target = Currency.of(currency)
    debits = [line.money for line in lines if line.direction == Direction.DEBIT and line.money.currency == target]
    return Money.sum(debits, currency=target).amount


def entry_bank_side_amount(
    entry: JournalEntryLike,
    transaction_direction: str,
    *,
    currency: str,
    account_id: UUID | None = None,
) -> Decimal:
    """What the entry moves on the statement's account, the way the row moves it.

    Money in is a debit of that account and money out is a credit, for a bank account and for a card. Zero means the
    entry is not the row's money: it moves the account the other way, or it does not touch it. ``account_id`` is
    unknown while the statement has no account yet; then each asset or liability account of the entry is tried.
    """
    lines = getattr(entry, "lines", None)
    if lines is None:
        amount = getattr(entry, "amount", None)
        return amount if isinstance(amount, Decimal) else Decimal("0.00")
    if not transaction_direction:
        return entry_total_amount(entry, currency=currency)
    grows = Direction.DEBIT if transaction_direction.upper() == "IN" else Direction.CREDIT
    target = Currency.of(currency)
    moved: dict[UUID, Decimal] = {}
    for line in lines:
        if line.money.currency != target:
            continue
        if account_id is not None:
            if line.account_id != account_id:
                continue
        elif line.account is None or line.account.type not in (AccountType.ASSET, AccountType.LIABILITY):
            continue
        signed = line.money.amount if line.direction == grows else -line.money.amount
        moved[line.account_id] = moved.get(line.account_id, Decimal("0.00")) + signed
    return max((value for value in moved.values() if value > 0), default=Decimal("0.00"))


def settling_entries(
    entries: Sequence[JournalEntryLike],
    transaction_direction: str,
    *,
    currency: str,
    account_id: UUID | None,
) -> list[JournalEntryLike]:
    """The entries that can be a row's money: they move its account the way the row does."""
    return [
        entry
        for entry in entries
        if entry_bank_side_amount(entry, transaction_direction, currency=currency, account_id=account_id) > 0
    ]


def is_entry_balanced(entry: JournalEntryLike, *, base_currency: str) -> bool:
    """Return True if entry is balanced."""
    try:
        validate_journal_balance(cast(Sequence[Any], entry.lines), base_currency=base_currency)
    except ValidationError:
        return False
    return True
