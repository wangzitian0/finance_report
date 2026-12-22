from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.extraction import TransactionDirection
from src.extraction.orm.layer2 import AtomicTransaction
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
    fit_journal_memo,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.reconciliation import (
    DEFAULT_CONFIG,
    ReconciliationConfig,
    build_many_to_one_groups,
    derive_reconciliation_score_tier,
    extract_merchant_tokens,
    is_cross_period,
    normalize_text,
    score_amount,
    score_date,
    score_description,
    score_single,
    weighted_total,
)
from src.reconciliation.extension.candidate_policy import (
    _find_many_to_one_candidates,
    _find_normal_candidates,
    _find_transfer_candidates,
)


def _txn(
    description: str,
    amount: str = "10.00",
    *,
    user_id=None,
    txn_date: date = date(2024, 1, 1),
    direction: str = "OUT",
    statement_id=None,
) -> AtomicTransaction:
    return AtomicTransaction(
        id=uuid4(),
        user_id=user_id or uuid4(),
        txn_date=txn_date,
        description=description,
        amount=Decimal(amount),
        direction=TransactionDirection(direction),
        currency="SGD",
        dedup_hash=uuid4().hex,
        source_documents=[{"doc_id": str(statement_id or uuid4()), "doc_type": "bank_statement"}],
    )


def _entry(
    memo: str = "Entry",
    amount: Decimal = Decimal("100.00"),
    entry_date: date = date(2024, 1, 1),
    *,
    debit_type: AccountType = AccountType.EXPENSE,
    credit_type: AccountType = AccountType.ASSET,
    user_id=None,
) -> JournalEntry:
    uid = user_id or uuid4()
    entry = JournalEntry(
        id=uuid4(),
        user_id=uid,
        entry_date=entry_date,
        memo=memo,
        source_type=JournalEntrySourceType.MANUAL,
        status=JournalEntryStatus.POSTED,
    )
    da, ca = (
        Account(id=uuid4(), user_id=uid, name="D", type=debit_type, currency="SGD"),
        Account(id=uuid4(), user_id=uid, name="C", type=credit_type, currency="SGD"),
    )
    entry.lines = [
        JournalLine(
            journal_entry_id=entry.id,
            account_id=da.id,
            account=da,
            direction=Direction.DEBIT,
            amount=amount,
            currency="SGD",
        ),
        JournalLine(
            journal_entry_id=entry.id,
            account_id=ca.id,
            account=ca,
            direction=Direction.CREDIT,
            amount=amount,
            currency="SGD",
        ),
    ]
    return entry


@pytest.mark.no_db
@pytest.mark.parametrize(
    ("score", "expected"), [(None, "LOW"), (59, "LOW"), (60, "MEDIUM"), (84, "MEDIUM"), (85, "HIGH"), (100, "HIGH")]
)
def test_reconciliation_derive_score_tier(score: int | None, expected: str) -> None:
    assert derive_reconciliation_score_tier(score) == expected


async def test_bank_side_cjk_and_truncated_memo_scoring(db: AsyncSession) -> None:
    uid = uuid4()
    bank, expense, clearing, payable = [
        Account(id=uuid4(), user_id=uid, name=n, type=t, currency="SGD")
        for n, t in (
            ("Chk", AccountType.ASSET),
            ("Exp", AccountType.EXPENSE),
            ("Clr", AccountType.ASSET),
            ("Pay", AccountType.LIABILITY),
        )
    ]
    entry = JournalEntry(
        id=uuid4(),
        user_id=uid,
        entry_date=date(2026, 1, 5),
        memo="Vendor split",
        lines=[
            JournalLine(account=expense, direction=Direction.DEBIT, amount=Decimal("100.00")),
            JournalLine(account=clearing, direction=Direction.DEBIT, amount=Decimal("20.00")),
            JournalLine(account=bank, direction=Direction.CREDIT, amount=Decimal("100.00")),
            JournalLine(account=payable, direction=Direction.CREDIT, amount=Decimal("20.00")),
        ],
    )
    assert (
        await score_single(
            db,
            _txn("Vendor payment", "100.00", user_id=uid, txn_date=date(2026, 1, 5)),
            [entry],
            DEFAULT_CONFIG,
            user_id=uid,
            history_score=0,
        )
    ).breakdown["amount"] == 100.0

    assert (
        normalize_text("微信支付-星巴克") == "微信支付 星巴克"
        and score_description("微信支付-星巴克", "微信支付-星巴克") == 100.0
        and score_description("微信支付星巴克", "星巴克咖啡") > 0.0
    )
    assert "星巴克" in extract_merchant_tokens("微信支付-星巴克") and "美团" in extract_merchant_tokens("微信支付美团")
    cjk = await score_single(
        db,
        _txn("微信支付-星巴克", "38.00", user_id=uid, txn_date=date(2026, 3, 1)),
        [_entry("微信支付-星巴克", Decimal("38.00"), date(2026, 3, 1), user_id=uid)],
        DEFAULT_CONFIG,
        user_id=uid,
        history_score=0.0,
    )
    assert cjk.breakdown["description"] == 100.0 and cjk.score >= 85

    long_desc = "PAYNOW " + "A" * 593
    cut_memo = fit_journal_memo(long_desc)
    assert len(long_desc) == 600 and len(cut_memo) == 500
    long_entry = _entry(cut_memo, Decimal("120.00"), date(2026, 3, 2), user_id=uid)
    c_long = await score_single(
        db,
        _txn(long_desc, "120.00", user_id=uid, txn_date=date(2026, 3, 2)),
        [long_entry],
        DEFAULT_CONFIG,
        user_id=uid,
        history_score=0.0,
    )
    c_short = await score_single(
        db,
        _txn(cut_memo, "120.00", user_id=uid, txn_date=date(2026, 3, 2)),
        [long_entry],
        DEFAULT_CONFIG,
        user_id=uid,
        history_score=0.0,
    )
    assert c_long.breakdown["description"] == 100.0 and c_long.score == c_short.score >= 85
