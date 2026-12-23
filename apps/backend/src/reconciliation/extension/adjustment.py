"""Reconciliation rounding adjustment domain workflow."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.ledger import (
    AccountLike,
    AccountNature,
    AccountType,
    BalancedPostingCommand,
    JournalEntryLike,
    account_service,
    calculate_reconciliation_adjustment,
    submit_balanced_posting_command,
)
from src.reconciliation.base.errors import AdjustmentValidationError


@dataclass(frozen=True, slots=True)
class ReconciliationAdjustmentResult:
    """Outcome of applying a penny-rounding reconciliation adjustment."""

    account_id: UUID
    bank_balance: Decimal
    book_balance: Decimal
    difference: Decimal
    is_gain: bool
    journal_entry_id: UUID | None
    entry: JournalEntryLike | None


async def apply_reconciliation_adjustment(
    db: AsyncSession,
    *,
    account: AccountLike,
    base_currency: str,
    bank_balance: Decimal,
    book_balance: Decimal,
    threshold: Decimal,
    fx_rate: Decimal | None = None,
    entry_date: date | None = None,
) -> ReconciliationAdjustmentResult:
    """Validate threshold/FX, ensure BankRoundingDifference account, and post entry."""
    user_id = account.user_id
    diff = abs(bank_balance - book_balance)
    if diff > threshold:
        raise AdjustmentValidationError(f"difference {diff} exceeds immaterial threshold {threshold}")

    adj = calculate_reconciliation_adjustment(
        bank_balance=bank_balance,
        book_balance=book_balance,
        threshold=threshold,
    )
    if adj.difference == Decimal("0"):
        return ReconciliationAdjustmentResult(
            account_id=account.id,
            bank_balance=adj.bank_balance,
            book_balance=adj.book_balance,
            difference=adj.difference,
            is_gain=adj.is_gain,
            journal_entry_id=None,
            entry=None,
        )

    preferred_type = AccountType.INCOME if adj.is_gain else AccountType.EXPENSE
    preferred_nature = AccountNature.OPERATING_INCOME if adj.is_gain else AccountNature.OPERATING_EXPENSE

    rounding_account = await account_service.get_or_create_named_account(
        db,
        user_id=user_id,
        name="BankRoundingDifference",
        account_type=preferred_type,
        nature=preferred_nature,
        # One account takes the difference in both directions, so either operating side of it stays usable.
        also_compatible=(AccountNature.OPERATING_INCOME, AccountNature.OPERATING_EXPENSE),
        currency=account.currency,
        active_only=False,
        fallback_types=(AccountType.INCOME, AccountType.EXPENSE),
    )

    if account.currency != base_currency and fx_rate is None:
        raise AdjustmentValidationError(
            f"fx_rate is required for non-base currency account {account.currency} (base currency {base_currency})"
        )

    lines_data = [
        {
            "account_id": account.id if sl.role == "bank_adjustment" else rounding_account.id,
            "direction": sl.direction,
            "amount": sl.amount,
            "currency": account.currency,
            "fx_rate": fx_rate if account.currency != base_currency else None,
        }
        for sl in adj.lines
    ]
    command = BalancedPostingCommand.from_mappings(
        entry_date=entry_date or date.today(),
        memo=f"Reconciliation rounding adjustment for {account.name}",
        lines_data=lines_data,
        base_currency=base_currency,
        source_type=JournalEntrySourceType.SYSTEM,
        operation="reconciliation_adjustment",
        source_id=uuid4(),
        post_immediately=True,
    )
    entry = await submit_balanced_posting_command(db, user_id=user_id, command=command)
    await db.refresh(entry, ["lines"])
    return ReconciliationAdjustmentResult(
        account_id=account.id,
        bank_balance=adj.bank_balance,
        book_balance=adj.book_balance,
        difference=adj.difference,
        is_gain=adj.is_gain,
        journal_entry_id=entry.id,
        entry=entry,
    )
