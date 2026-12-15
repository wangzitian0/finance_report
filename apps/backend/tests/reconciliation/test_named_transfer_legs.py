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


async def _entry(db, entry_id: str) -> JournalEntry:
    return (
        await db.execute(
            select(JournalEntry).where(JournalEntry.id == UUID(entry_id)).options(selectinload(JournalEntry.lines))
        )
    ).scalar_one()


async def _count(db, col, *cond) -> int:
    return (await db.execute(select(func.count(col)).where(*cond))).scalar_one()


def _fail_ledger(monkeypatch) -> None:
    async def _fail(*_a, **_kw):
        raise AssertionError("ledger must not run")

    monkeypatch.setattr(named_transfers, "post_transfer_leg", _fail)


@pytest.mark.parametrize(
    ("direction", "desc", "amt", "cat", "score"),
    [
        ("OUT", "Credit Card Repayment", "1200.00", "CARD_REPAYMENT", 92),
        ("IN", "Wallet refund", "5000.00", "TRANSFER", 70),
    ],
)
async def test_reconciliation_named_transfer_legs_1_direction_posts_leg(
    db, test_user, direction, desc, amt, cat, score
):
    s, bank = await _stmt(db, test_user.id, f"named_leg_{direction}")
    txn = await add_txn(db, s, txn_date=date(2025, 1, 11), description=desc, amount=Decimal(amt), direction=direction)
    matches = await post_named_transfer_legs(
        db, user_id=test_user.id, named=[NamedTransfer(transaction=txn, category=cat, score=score)], base_currency="SGD"
    )
    m = matches[0]
    assert len(matches) == 1 and (
        m.atomic_txn_id,
        m.disposition_kind,
        m.status,
        m.match_score,
        m.score_breakdown["ai_category"],
        m.score_breakdown["ai_score"],
    ) == (txn.id, DispositionKind.TRANSFER_LEG, ReconciliationStatus.ACCEPTED, score, cat, float(score))
    proc, entry = (
        await get_or_create_processing_account(db, test_user.id, currency="SGD"),
        await _entry(db, m.journal_entry_ids[0]),
    )
    assert (entry.source_type, entry.source_id, entry.status) == (
        JournalEntrySourceType.SYSTEM,
        txn.id,
        JournalEntryStatus.RECONCILED,
    )
    expected_lines = (
        {(proc.id, Direction.DEBIT, Decimal(amt)), (bank.id, Direction.CREDIT, Decimal(amt))}
        if direction == "OUT"
        else {(bank.id, Direction.DEBIT, Decimal(amt)), (proc.id, Direction.CREDIT, Decimal(amt))}
    )
    assert {(item.account_id, item.direction, item.amount) for item in entry.lines} == expected_lines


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


@pytest.mark.parametrize("currency", ["CNY", "XXX", ""])
async def test_reconciliation_named_transfer_legs_2_currency_guards(db, test_user, currency, monkeypatch):
    _fail_ledger(monkeypatch)
    s, _ = await _stmt(db, test_user.id, f"foreign_{currency or 'blank'}")
    s.currency = currency or "SGD"
    t = await add_txn(db, s, txn_date=date(2025, 1, 11), description="Wallet", amount=Decimal("80.00"), direction="OUT")
    t.currency = currency

    async def _no_fx(*_a, **_kw):
        raise PricingError("offline no rate")

    assert (
        await post_named_transfer_legs(
            db,
            user_id=test_user.id,
            named=[NamedTransfer(transaction=t, category="TRANSFER", score=88)],
            base_currency="SGD",
            fx_rate_provider=_no_fx,
        )
        == []
    )
    assert (
        await _count(db, Account.id, Account.code == PROCESSING_ACCOUNT_CODE),
        await _count(db, JournalEntry.id),
    ) == (0, 0)

    if currency == "CNY":
        cny = await get_or_create_processing_account(db, test_user.id, currency="CNY")
        s_p, _ = await _stmt(db, test_user.id, "proc_cny")
        t_p = await add_txn(
            db, s_p, txn_date=date(2025, 1, 11), description="Wallet", amount=Decimal("80.00"), direction="OUT"
        )
        assert (
            await post_named_transfer_legs(
                db,
                user_id=test_user.id,
                named=[NamedTransfer(transaction=t_p, category="TRANSFER", score=88)],
                base_currency="SGD",
            )
            == []
        )
        assert (await db.get(Account, cny.id)).currency == "CNY" and await _count(db, JournalEntry.id) == 0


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


@pytest.mark.parametrize(("direction", "bank_dir"), [("OUT", Direction.CREDIT), ("IN", Direction.DEBIT)])
async def test_reconciliation_named_transfer_legs_3_two_identical_rows(db, test_user, direction, bank_dir):
    s, bank = await _stmt(db, test_user.id, f"identical_{direction}")
    rows = [
        await add_txn(
            db,
            s,
            txn_date=date(2025, 1, 5),
            description="Wallet transfer",
            amount=Decimal("50.00"),
            direction=direction,
        )
        for _ in range(2)
    ]
    matches = await post_named_transfer_legs(
        db,
        user_id=test_user.id,
        named=[NamedTransfer(transaction=r, category="TRANSFER", score=90) for r in rows],
        base_currency="SGD",
    )
    assert len(matches) == 2 and matches[0].journal_entry_ids != matches[1].journal_entry_ids
    entries = [await _entry(db, m.journal_entry_ids[0]) for m in matches]
    assert {e.source_id for e in entries} == {r.id for r in rows} and sum(
        item.amount for e in entries for item in e.lines if item.account_id == bank.id and item.direction is bank_dir
    ) == Decimal("100.00")


async def test_reconciliation_named_transfer_legs_4_to_6_pairing_memo_and_keywords(db, test_user, monkeypatch):
    uid = test_user.id
    s_usd, _ = await _stmt(db, uid, "kw_usd", account_name="Bank USD", currency="USD")
    t_usd = await add_txn(
        db,
        s_usd,
        txn_date=date(2025, 1, 11),
        description="Transfer to savings",
        amount=Decimal("80.00"),
        direction="OUT",
    )

    async def _no_fx(*_a, **_kw):
        raise PricingError("offline no rate")

    monkeypatch.setattr("src.reconciliation.extension.phases.transfer_detection.get_exchange_rate", _no_fx)
    assert (
        await run_transfer_detection_phase(
            db,
            transactions=[t_usd],
            matched_txn_ids=set(),
            repository=SqlReconciliationRepository(db),
            user_id=uid,
            base_currency="SGD",
        )
        == []
    )
    assert await _count(db, Account.id, Account.code == PROCESSING_ACCOUNT_CODE) == 0

    s_a, bank_a = await _stmt(db, uid, "pair_a", account_name="Bank A")
    s_b, _ = await _stmt(db, uid, "pair_b", account_name="Bank B")
    desc = "Funds moved between own accounts, reference NAMED20250110001"
    out_t, in_t = (
        await add_txn(db, s_a, txn_date=date(2025, 1, 10), description=desc, amount=Decimal("500.00"), direction="OUT"),
        await add_txn(db, s_b, txn_date=date(2025, 1, 11), description=desc, amount=Decimal("500.00"), direction="IN"),
    )
    matches = await post_named_transfer_legs(
        db,
        user_id=uid,
        named=[
            NamedTransfer(transaction=out_t, category="TRANSFER", score=90),
            NamedTransfer(transaction=in_t, category="TRANSFER", score=90),
        ],
        base_currency="SGD",
    )
    before = await _count(db, ReconciliationTransferPair.id)
    await persist_transfer_pairs(
        db, await find_transfer_pairs(db, uid, currency="SGD", description_scorer=score_description, threshold=85)
    )
    assert len(matches) == 2 and (before, await _count(db, ReconciliationTransferPair.id)) == (1, 1)
    assert (
        await db.scalar(select(Account).where(Account.user_id == uid, Account.is_system.is_(True)))
    ).type is AccountType.ASSET

    long_t = await add_txn(
        db, s_a, txn_date=date(2025, 1, 12), description="W" * 495, amount=Decimal("80.00"), direction="OUT"
    )
    long_m = await post_named_transfer_legs(
        db, user_id=uid, named=[NamedTransfer(transaction=long_t, category="TRANSFER", score=88)], base_currency="SGD"
    )
    entry = await _entry(db, long_m[0].journal_entry_ids[0])
    assert len(entry.memo) == 500 and entry.memo.startswith("Transfer OUT: WWW")
    assert (
        await create_transfer_out_entry(
            db,
            user_id=uid,
            source_account_id=bank_a.id,
            amount=long_t.amount,
            txn_date=long_t.txn_date,
            description=long_t.description,
            currency=long_t.currency,
            source_id=long_t.id,
        )
    ).id == entry.id

    kw_rows = [
        await add_txn(
            db, s_a, txn_date=date(2025, 1, 13), description="Transfer to savings", amount=Decimal("80.00"), direction=d
        )
        for d in ("OUT", "OUT", "IN", "IN")
    ]
    created = await run_transfer_detection_phase(
        db,
        transactions=kw_rows,
        matched_txn_ids=set(),
        repository=SqlReconciliationRepository(db),
        user_id=uid,
        base_currency="SGD",
    )
    await db.commit()
    assert (
        len(created) == 4
        and (await db.execute(select(Account).where(Account.code == PROCESSING_ACCOUNT_CODE))).scalar_one().currency
        == "SGD"
    )
    assert {r.id for r in kw_rows} <= set((await db.execute(select(JournalEntry.source_id))).scalars().all())


@pytest.mark.parametrize(
    ("status", "owned"),
    [
        (ReconciliationStatus.REJECTED, False),
        (ReconciliationStatus.SUPERSEDED, False),
        (ReconciliationStatus.PENDING_REVIEW, True),
        (ReconciliationStatus.ACCEPTED, True),
        (ReconciliationStatus.AUTO_ACCEPTED, True),
    ],
)
async def test_reconciliation_named_transfer_legs_2_existing_match_ownership(db, test_user, status, owned):
    s, _ = await _stmt(db, test_user.id, f"own_{status.value}")
    t = await add_txn(db, s, txn_date=date(2025, 1, 11), description="Wallet", amount=Decimal("80.00"), direction="OUT")
    db.add(
        ReconciliationMatch(
            atomic_txn_id=t.id,
            journal_entry_ids=[],
            match_score=70,
            score_breakdown={},
            status=status,
            disposition_kind=DispositionKind.REVIEWED_UNMATCHED,
        )
    )
    await db.flush()
    matches = await post_named_transfer_legs(
        db,
        user_id=test_user.id,
        named=[NamedTransfer(transaction=t, category="TRANSFER", score=88)],
        base_currency="SGD",
    )
    assert (
        (matches == [] and await _count(db, JournalEntry.id) == 0)
        if owned
        else (len(matches) == 1 and matches[0].disposition_kind is DispositionKind.TRANSFER_LEG)
    )


async def test_reconciliation_named_transfer_legs_2_claim_locks_row(db, test_user, db_engine):
    s, _ = await _stmt(db, test_user.id, "lock")
    t = await add_txn(db, s, txn_date=date(2025, 1, 11), description="Wallet", amount=Decimal("80.00"), direction="OUT")
    await db.commit()
    sessions = async_sessionmaker(db_engine, expire_on_commit=False)
    first, second = sessions(), sessions()
    try:
        assert await SqlReconciliationRepository(first).claim_transaction_for_decision(t.id) is None
        second_pid = await backend_pid(second)
        waiting = asyncio.create_task(SqlReconciliationRepository(second).claim_transaction_for_decision(t.id))
        assert await backend_waits_for_a_lock(db_engine, second_pid)
        await first.commit()
        assert await asyncio.wait_for(waiting, timeout=15) is None
    finally:
        await first.close()
        await second.close()


@pytest.mark.parametrize(
    ("accepted_by", "decided_by_user", "expected"),
    [
        ("user", False, ReconciliationStatus.ACCEPTED),
        ("user", True, ReconciliationStatus.ACCEPTED),
        ("system", False, ReconciliationStatus.AUTO_ACCEPTED),
        ("system", True, ReconciliationStatus.ACCEPTED),
    ],
)
async def test_reconciliation_named_transfer_legs_1_the_status_names_who_decided(
    db, test_user, accepted_by, decided_by_user, expected
):
    s, _ = await _stmt(db, test_user.id, f"status_{accepted_by}_{decided_by_user}")
    t = await add_txn(db, s, txn_date=date(2025, 1, 11), description="Wallet", amount=Decimal("80.00"), direction="OUT")
    assert [
        m.status
        for m in await post_named_transfer_legs(
            db,
            user_id=test_user.id,
            named=[NamedTransfer(transaction=t, category="TRANSFER", score=80, decided_by_user=decided_by_user)],
            accepted_by=accepted_by,
            base_currency="SGD",
        )
    ] == [expected]


async def test_post_named_transfer_legs_o1_sql_query_count(db_engine) -> None:
    """#3395: post_named_transfer_legs executes O(1) SQL queries across 5 vs 25 legs."""
    sessions = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)

    async def _seed_and_run(txn_count: int) -> tuple[int, int]:
        async with sessions() as session:
            user = await UserFactory.create_async(session, email=f"named-legs-o1-{txn_count}-{uuid4()}@example.invalid")
            stmt, _bank = await _stmt(session, user.id, f"named_o1_{txn_count}_{uuid4().hex}")
            txns = [
                await add_txn(
                    session,
                    stmt,
                    txn_date=date(2025, 3, 1) + timedelta(days=idx),
                    description=f"Wallet topup {idx}",
                    amount=Decimal("25.00") + Decimal(idx),
                    direction="OUT",
                )
                for idx in range(txn_count)
            ]
            await session.commit()
            user_id = user.id
            txn_ids = [txn.id for txn in txns]

        async with sessions() as run_session:
            from src.extraction.orm.layer2 import AtomicTransaction

            loaded = list(
                (await run_session.execute(select(AtomicTransaction).where(AtomicTransaction.id.in_(txn_ids))))
                .scalars()
                .all()
            )
            named = [NamedTransfer(transaction=txn, category="TRANSFER", score=92) for txn in loaded]
            query_count = 0

            def _count_queries(*_args) -> None:
                nonlocal query_count
                query_count += 1

            sync_engine = db_engine.sync_engine
            event.listen(sync_engine, "before_cursor_execute", _count_queries)
            try:
                matches = await post_named_transfer_legs(
                    run_session,
                    user_id=user_id,
                    named=named,
                    base_currency="SGD",
                )
                await run_session.commit()
            finally:
                event.remove(sync_engine, "before_cursor_execute", _count_queries)
            assert len(matches) == txn_count
            assert await verify_accounting_equation(run_session, user_id=user_id, base_currency="SGD") is True
            return query_count, len(matches)

    q_5, count_5 = await _seed_and_run(5)
    q_25, count_25 = await _seed_and_run(25)
    assert (count_5, count_25) == (5, 25)
    assert abs(q_25 - q_5) <= 2, f"Expected O(1) SQL queries across 5 vs 25 legs, got {q_5} vs {q_25}"
    assert q_25 <= 40, f"Expected bounded batch query count, got {q_25}"
