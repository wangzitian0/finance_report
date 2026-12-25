import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.audit import (
    SqlTraceRecordRepository,
    TraceEmitter,
    TraceRecord,
    TraceResult,
    TraceScope,
    TraceTargetClass,
    VersionedTraceRef,
)
from src.ledger import (
    JournalEntryStatus,
    ValidationError,
    get_opening_balance_readiness,
    initialize_opening_positions,
    ledger_trace_policy_registry,
    list_opening_positions,
    validate_journal_balance,
    void_journal_entry,
)
from src.ledger.extension.anchored_posting import SystemJournalCommandPolicy, submit_system_journal_entry
from src.ledger.extension.opening_positions import record_opening_position
from tests.factories import UserFactory
from tests.ledger._ledger_helpers import make_account


async def test_concurrent_opening_initialization(db_engine) -> None:
    sessions = async_sessionmaker(db_engine, expire_on_commit=False)
    async with sessions() as setup:
        user = await UserFactory.create_async(setup, email=f"opening-{uuid4()}@example.invalid")
        bank = await make_account(setup, user.id, "Starting account")
        uid, aid = user.id, bank.id
        await setup.commit()

    async def initialize():
        async with sessions() as session:
            entry = await initialize_opening_positions(
                session,
                uid,
                entry_date=date(2026, 1, 1),
                balances={aid: Decimal("1000")},
                currency="SGD",
                base_currency="SGD",
            )
            await session.commit()
            return entry.id

    results = await asyncio.gather(initialize(), initialize())
    assert results[0] == results[1]
    async with sessions() as session:
        positions = await list_opening_positions(session, user_id=uid, as_of=date(2026, 1, 31))
        assert len(positions) == 1 and positions[0].amount == Decimal("1000")


async def test_zero_projection_date_and_immutability(db, test_user) -> None:
    first = await make_account(db, test_user.id, "Initialized")
    second = await make_account(db, test_user.id, "Explicit zero")
    entry = await initialize_opening_positions(
        db,
        test_user.id,
        entry_date=date(2026, 1, 1),
        balances={first.id: Decimal("100"), second.id: Decimal("0")},
        currency="SGD",
        base_currency="SGD",
    )
    positions = await list_opening_positions(db, user_id=test_user.id, as_of=date(2026, 1, 1))
    by_acc = {p.account_id: p for p in positions}
    assert (
        by_acc[first.id].effective_date == entry.entry_date == date(2026, 1, 1)
        and by_acc[first.id].state == "authoritative"
    )
    assert (
        by_acc[second.id].amount == 0
        and by_acc[second.id].journal_entry_id is None
        and by_acc[second.id].decision is not None
    )
    assert (await get_opening_balance_readiness(db, test_user.id))["needs_opening_balance"] is False
    await db.commit()
    with pytest.raises(DBAPIError):
        async with db.begin_nested():
            await db.execute(
                text("UPDATE opening_position_records SET amount=999 WHERE account_id=:id"), {"id": first.id}
            )


async def test_foreign_opening_missing_rate_and_cent_rounding(db, test_user) -> None:
    first = await make_account(db, test_user.id, "First USD", currency="USD")
    second = await make_account(db, test_user.id, "Second USD", currency="USD")
    with pytest.raises(ValidationError, match="FX rate"):
        await initialize_opening_positions(
            db,
            test_user.id,
            entry_date=date(2026, 1, 1),
            balances={first.id: Decimal("100")},
            currency="USD",
            base_currency="SGD",
        )
    entry = await initialize_opening_positions(
        db,
        test_user.id,
        entry_date=date(2026, 1, 1),
        balances={first.id: Decimal("0.01"), second.id: Decimal("0.01")},
        currency="USD",
        base_currency="SGD",
        fx_rates={"USD": Decimal("0.5")},
    )
    await db.commit()
    await db.refresh(entry, ["lines"])
    validate_journal_balance(entry.lines, base_currency="SGD")
    assert sum((ln.amount for ln in entry.lines if ln.currency == "SGD"), Decimal("0")) == Decimal("0.01")
    assert len([ln for ln in entry.lines if ln.currency == "USD" and ln.fx_rate == Decimal("0.5")]) == 2


async def test_stale_authority_and_void_opening_behavior(db, test_user) -> None:
    bank = await make_account(db, test_user.id, "Starting account")
    old = await initialize_opening_positions(
        db,
        test_user.id,
        entry_date=date(2026, 1, 1),
        balances={bank.id: Decimal("100")},
        currency="SGD",
        base_currency="SGD",
    )
    newer = await submit_system_journal_entry(
        db,
        user_id=test_user.id,
        entry_date=date(2026, 1, 1),
        memo="Corrected stock",
        operation="opening-balance",
        base_currency="SGD",
        lines_data=[
            {"account_id": ln.account_id, "direction": ln.direction, "amount": Decimal("200"), "currency": "SGD"}
            for ln in old.lines
        ],
    )
    await record_opening_position(
        db,
        user_id=test_user.id,
        account_id=bank.id,
        effective_date=date(2026, 1, 1),
        amount=Decimal("200"),
        currency="SGD",
        fx_rate=None,
        journal_entry_id=newer.id,
    )
    assert (await list_opening_positions(db, user_id=test_user.id, as_of=date(2026, 1, 31)))[0].amount == Decimal("200")
    await void_journal_entry(db, newer.id, reason="Withdrawn", user_id=test_user.id, base_currency="SGD")
    assert (
        old.status == JournalEntryStatus.POSTED
        and await list_opening_positions(db, user_id=test_user.id, as_of=date(2026, 1, 31)) == ()
    )

    bank2 = await make_account(db, test_user.id, "Stale bank")
    entry = await initialize_opening_positions(
        db,
        test_user.id,
        entry_date=date(2026, 1, 1),
        balances={bank2.id: Decimal("100")},
        currency="SGD",
        base_currency="SGD",
    )
    repo = SqlTraceRecordRepository(db, ledger_trace_policy_registry())
    scope = TraceScope.tenant(test_user.id)
    prev = await repo.get(scope, entry.decision_anchor_id)
    policy = SystemJournalCommandPolicy()
    now = datetime.now(UTC)
    obs = TraceRecord.observation(
        scope=scope,
        target=prev.target,
        target_class=TraceTargetClass.FINANCIAL,
        assertion=VersionedTraceRef("ledger_system_input", "opening-balance", "1"),
        authority=policy.authority,
        result=TraceResult.FAIL,
        execution_id="revoked-opening",
        evidence_manifest_digest=prev.target.version,
        occurred_at=now,
        reason_code="revoked",
        score=None,
    )
    revoked = TraceRecord.decision(
        scope=scope,
        target=prev.target,
        policy=policy,
        execution_id=obs.execution_id,
        occurred_at=now,
        parents=(obs,),
        supersedes_id=prev.record_id,
    )
    await TraceEmitter(repo).emit_many((obs, revoked))
    pos = await list_opening_positions(db, user_id=test_user.id, as_of=date(2026, 1, 31))
    assert len(pos) == 1 and pos[0].state == "unproven" and pos[0].decision is None
