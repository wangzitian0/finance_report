from __future__ import annotations

import asyncio
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from src.audit import JournalEntrySourceType
from src.extraction import RetireStatementCommand
from src.extraction.extension.source_lifecycle import retire_statement
from src.ledger import (
    PROCESSING_ACCOUNT_CODE,
    AccountType,
    Direction,
    JournalEntryStatus,
    TransferAccountCurrencyMismatchError,
    create_transfer_out_entry,
    find_transfer_pairs,
    get_or_create_processing_account,
    get_processing_balance,
    verify_accounting_equation,
)
from src.pricing import PricingError
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry
from src.reconciliation import NamedTransfer, post_named_transfer_legs, score_description
from src.reconciliation.extension import disposition_orchestrator as named_transfers
from src.reconciliation.extension.phases.transfer_detection import run_transfer_detection_phase
from src.reconciliation.extension.repository import SqlReconciliationRepository
from src.reconciliation.extension.transfer_pairs import persist_transfer_pairs
from src.reconciliation.orm.reconciliation import (
    DispositionKind,
    ReconciliationMatch,
    ReconciliationStatus,
    ReconciliationTransferPair,
)
from tests.api._statement_router_fixtures import add_txn, build_statement, create_statement_account
from tests.db_lock_probe import backend_pid, backend_waits_for_a_lock
from tests.factories import UserFactory

pytestmark = pytest.mark.asyncio


async def _stmt(db, uid, file_hash: str, *, account_name: str = "Bank A", linked: bool = True, currency: str = "SGD"):
    bank = await create_statement_account(db, uid, account_name)
    bank.currency = currency
    s = build_statement(uid, file_hash, 90)
    s.account_id, s.currency = (bank.id if linked else None), currency
    db.add(s)
    await db.flush()
    return s, bank


async def _count(db, col, *cond) -> int:
    return (await db.execute(select(func.count(col)).where(*cond))).scalar_one()


async def test_reconciliation_named_transfer_legs_2_idempotency_unlinked_and_refusals(db, test_user, monkeypatch):
    uid = test_user.id
    s, _ = await _stmt(db, uid, "named_leg_twice")
    txn = await add_txn(
        db, s, txn_date=date(2025, 1, 11), description="Wallet", amount=Decimal("80.00"), direction="OUT"
    )
    named = [NamedTransfer(transaction=txn, category="TRANSFER", score=88)]
    assert len(await post_named_transfer_legs(db, user_id=uid, named=named, base_currency="SGD")) == 1
    assert await post_named_transfer_legs(db, user_id=uid, named=named, base_currency="SGD") == []
    assert (await _count(db, ReconciliationMatch.id), await _count(db, JournalEntry.id)) == (1, 1)

    s_unl, _ = await _stmt(db, uid, "named_leg_unlinked", linked=False)
    t_unl = await add_txn(
        db, s_unl, txn_date=date(2025, 1, 11), description="Wallet", amount=Decimal("80.00"), direction="OUT"
    )
    assert (
        await post_named_transfer_legs(
            db,
            user_id=uid,
            named=[NamedTransfer(transaction=t_unl, category="TRANSFER", score=88)],
            base_currency="SGD",
        )
        == []
        and await _count(db, JournalEntry.id) == 1
    )

    first = await add_txn(
        db, s, txn_date=date(2025, 1, 5), description="Wallet A", amount=Decimal("10.00"), direction="OUT"
    )
    second = await add_txn(
        db, s, txn_date=date(2025, 1, 6), description="Wallet B", amount=Decimal("20.00"), direction="OUT"
    )
    real = named_transfers.post_transfer_leg

    async def _refuse_first(db_, **kw):
        if kw["txn"].id == first.id:
            await get_or_create_processing_account(db_, kw["user_id"], currency="SGD")
            raise TransferAccountCurrencyMismatchError("refused")
        return await real(db_, **kw)

    monkeypatch.setattr(named_transfers, "post_transfer_leg", _refuse_first)
    m_iso = await post_named_transfer_legs(
        db,
        user_id=uid,
        named=[
            NamedTransfer(transaction=first, category="TRANSFER", score=90),
            NamedTransfer(transaction=second, category="TRANSFER", score=90),
        ],
        base_currency="SGD",
    )
    assert [m.atomic_txn_id for m in m_iso] == [second.id] and await _count(db, JournalEntry.id) == 2

    solo = await add_txn(
        db, s, txn_date=date(2025, 1, 7), description="Wallet C", amount=Decimal("10.00"), direction="OUT"
    )

    async def _post_then_refuse(db_, **kw):
        await real(db_, **kw)
        raise TransferAccountCurrencyMismatchError("refused after")

    monkeypatch.setattr(named_transfers, "post_transfer_leg", _post_then_refuse)
    assert (
        await post_named_transfer_legs(
            db, user_id=uid, named=[NamedTransfer(transaction=solo, category="TRANSFER", score=90)], base_currency="SGD"
        )
        == []
    )
    assert (await _count(db, JournalEntry.id), await _count(db, ReconciliationMatch.id)) == (2, 2)


async def test_sequential_cross_currency_1199_multiccy_custody_and_retire_cleanup(db, test_user, monkeypatch) -> None:
    """S2: sequential multi-currency USD->SGD transfer (+/-2d, name-agnostic) clears 1199 & retires to 0."""
    from src.composition import compose_statement_posting_dependencies

    uid = test_user.id
    # Statement A: Multi-currency primary SGD bank + USD secondary bucket; USD outbound wire on Feb 10.
    primary_sgd = await create_statement_account(db, uid, "Wise Multi")
    stmt_a = build_statement(uid, "hash_s2_multi_a", 95)
    stmt_a.account_id = primary_sgd.id
    stmt_a.institution = "Wise"
    stmt_a.account_last4 = "4321"
    stmt_a.currency = "SGD"
    stmt_a.currency_balances = [
        {"currency": "SGD", "opening": "0.00", "closing": "0.00"},
        {"currency": "USD", "opening": "2000.00", "closing": "1000.00"},
    ]
    db.add(stmt_a)
    await db.flush()
    txn_out = await add_txn(
        db,
        stmt_a,
        txn_date=date(2025, 2, 10),
        description="WIRE TO BROKER ACCOUNT",
        amount=Decimal("1000.00"),
        direction="OUT",
    )
    txn_out.currency = "USD"
    await db.flush()

    # Statement B: Destination SGD bank arriving +2 days later with unrelated memo.
    stmt_b, _sgd_dest = await _stmt(db, uid, "hash_s2_dest_b", account_name="DBS Checking", currency="SGD")
    txn_in = await add_txn(
        db,
        stmt_b,
        txn_date=date(2025, 2, 12),
        description="FAST RECEIPT REF 9981",
        amount=Decimal("1365.00"),
        direction="IN",
    )

    async def _fx(_db, from_ccy: str, to_ccy: str, _on_date: date, **_kw) -> Decimal:
        if from_ccy == "USD" and to_ccy == "SGD":
            return Decimal("1.350000")
        return Decimal("1")

    monkeypatch.setattr("src.reconciliation.extension.phases.transfer_detection.get_exchange_rate", _fx)

    # Leg A arrives first (sequential upload of Statement A), then Leg B arrives on Statement B.
    leg_a = await post_named_transfer_legs(
        db,
        user_id=uid,
        named=[NamedTransfer(transaction=txn_out, category="TRANSFER", score=92)],
        base_currency="SGD",
        fx_rate_provider=_fx,
    )
    assert len(leg_a) == 1
    assert await get_processing_balance(db, uid, currency="SGD") == Decimal("1350.00")

    leg_b = await post_named_transfer_legs(
        db,
        user_id=uid,
        named=[NamedTransfer(transaction=txn_in, category="TRANSFER", score=92)],
        base_currency="SGD",
        fx_rate_provider=_fx,
    )
    assert len(leg_b) == 1
    assert await get_processing_balance(db, uid, currency="SGD") == Decimal("0.00")
    assert await _count(db, ReconciliationTransferPair.id) == 1
    assert await verify_accounting_equation(db, user_id=uid, base_currency="SGD") is True

    # Idempotency check: re-running find_transfer_pairs returns empty after settlement.
    assert await find_transfer_pairs(db, uid, currency="SGD", description_scorer=score_description) == []

    # Superseding one leg of a settled FX pair must void its FX settlement & unmask the surviving leg.
    from src.ledger import get_unpaired_transfers
    from src.reconciliation.extension.review_queue import supersede_transaction_transfer_legs

    s_usd2, _ = await _stmt(db, uid, "sup_usd2", account_name="USD Supersede", currency="USD")
    s_sgd2, _ = await _stmt(db, uid, "sup_sgd2", account_name="SGD Supersede", currency="SGD")
    t_out2 = await add_txn(
        db, s_usd2, txn_date=date(2025, 4, 1), description="OUT USD", amount=Decimal("100.00"), direction="OUT"
    )
    t_in2 = await add_txn(
        db, s_sgd2, txn_date=date(2025, 4, 2), description="IN SGD", amount=Decimal("138.00"), direction="IN"
    )
    in2_matches = await post_named_transfer_legs(
        db,
        user_id=uid,
        named=[
            NamedTransfer(transaction=t_out2, category="TRANSFER", score=92),
            NamedTransfer(transaction=t_in2, category="TRANSFER", score=92),
        ],
        base_currency="SGD",
        fx_rate_provider=_fx,
    )
    assert len(in2_matches) == 2 and await get_processing_balance(db, uid, currency="SGD") == Decimal("0.00")
    await supersede_transaction_transfer_legs(
        db, user_id=uid, transaction_id=t_out2.id, reason="Reclassified away from transfer"
    )
    assert await get_processing_balance(db, uid, currency="SGD") == Decimal("-138.00")
    unpaired_after = await get_unpaired_transfers(db, uid, currency="SGD")
    assert [str(item["entry_id"]) for item in unpaired_after] == in2_matches[1].journal_entry_ids

    # Retiring all four statements voids all legs & linked FX settlements, cleaning 1199 back to 0.00.
    deps = compose_statement_posting_dependencies()
    for stmt_to_retire in (stmt_a, stmt_b, s_usd2, s_sgd2):
        await retire_statement(
            db,
            RetireStatementCommand(statement_id=stmt_to_retire.id, user_id=uid),
            dependencies=deps,
            base_currency="SGD",
        )
    assert await get_processing_balance(db, uid, currency="SGD") == Decimal("0.00")
    assert await verify_accounting_equation(db, user_id=uid, base_currency="SGD") is True
