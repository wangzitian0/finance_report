from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.extraction import TransactionDirection
from src.extraction.orm.layer2 import AtomicTransaction
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.reconciliation.extension.matching import execute_matching
from src.reconciliation.orm.reconciliation import DispositionKind
from tests.factories import AccountFactory, AtomicTransactionFactory


def _atomic(
    uid, *, desc: str = "payment", direction: TransactionDirection = TransactionDirection.OUT, ccy: str = "SGD"
) -> AtomicTransaction:
    return AtomicTransaction(
        user_id=uid,
        txn_date=date(2026, 7, 20),
        amount=Decimal("100.00"),
        direction=direction,
        description=desc,
        currency=ccy,
        dedup_hash=uuid4().hex + uuid4().hex,
        source_documents=[],
    )


@pytest.mark.old_path
async def test_reconciliation_economic_disposition_1_normal_precedes_transfer(db: AsyncSession, test_user) -> None:
    uid = test_user.id
    txn = await AtomicTransactionFactory.create_async(
        db,
        user_id=uid,
        txn_date=date(2026, 7, 20),
        amount=Decimal("100.00"),
        direction=TransactionDirection.OUT,
        description="internal transfer rent",
        currency="SGD",
    )
    cash, expense = (
        await AccountFactory.create_async(db, user_id=uid, name="Cash"),
        await AccountFactory.create_async(db, user_id=uid, name="Rent", type=AccountType.EXPENSE),
    )
    entry = JournalEntry(
        user_id=uid,
        entry_date=txn.txn_date,
        memo=txn.description,
        source_type=JournalEntrySourceType.MANUAL,
        status=JournalEntryStatus.POSTED,
        lines=[
            JournalLine(account=expense, direction=Direction.DEBIT, amount=txn.amount, currency="SGD"),
            JournalLine(account=cash, direction=Direction.CREDIT, amount=txn.amount, currency="SGD"),
        ],
    )
    db.add(entry)
    await db.flush()
    matches = await execute_matching(db, user_id=uid, currency="SGD")
    assert len(matches) == 1 and (matches[0].disposition_kind, matches[0].journal_entry_ids) == (
        DispositionKind.JOURNAL_MATCH,
        [str(entry.id)],
    )
    assert (
        await db.scalar(
            select(func.count())
            .select_from(JournalLine)
            .join(Account, Account.id == JournalLine.account_id)
            .where(Account.user_id == uid, Account.code == "1199")
        )
        == 0
    )


async def test_reconciliation_economic_disposition_7_processing_uses_typed_ledger_boundary(monkeypatch) -> None:
    from src.reconciliation.extension.phases import transfer_detection

    events: list[str] = []
    repo = SimpleNamespace(
        claim_transaction=AsyncMock(side_effect=lambda _i: events.append("claim")),
        was_released_by_void=AsyncMock(return_value=False),
        add_match=AsyncMock(side_effect=lambda _m: events.append("disposition")),
    )
    monkeypatch.setattr(transfer_detection, "detect_transfer_pattern", lambda _d: True)
    monkeypatch.setattr(
        transfer_detection, "resolve_custody_account_id_for_transaction", AsyncMock(return_value=uuid4())
    )

    async def _cmd(tag, **_kw):
        events.append(tag)
        return SimpleNamespace(id=uuid4(), status=JournalEntryStatus.POSTED)

    async def _out_cmd(**kw):
        return await _cmd("ledger-out-command", **kw)

    async def _in_cmd(**kw):
        return await _cmd("ledger-in-command", **kw)

    out_spy, in_spy = AsyncMock(side_effect=_out_cmd), AsyncMock(side_effect=_in_cmd)
    monkeypatch.setattr(transfer_detection, "create_transfer_out_entry", out_spy)
    monkeypatch.setattr(transfer_detection, "create_transfer_in_entry", in_spy)
    uid = uuid4()
    out_t, in_t = (
        _atomic(uid, desc="internal transfer out"),
        _atomic(uid, desc="internal transfer in", direction=TransactionDirection.IN),
    )
    out_t.id, in_t.id = uuid4(), uuid4()
    created = await transfer_detection.run_transfer_detection_phase(
        AsyncMock(spec=AsyncSession),
        transactions=[out_t, in_t],
        matched_txn_ids=set(),
        repository=repo,
        user_id=uid,
        base_currency="SGD",
    )
    assert len(created) == 2 and events == [
        "claim",
        "ledger-out-command",
        "disposition",
        "claim",
        "ledger-in-command",
        "disposition",
    ]
    assert (
        out_spy.await_args.kwargs["currency"] == out_t.currency
        and in_spy.await_args.kwargs["currency"] == in_t.currency
    )
