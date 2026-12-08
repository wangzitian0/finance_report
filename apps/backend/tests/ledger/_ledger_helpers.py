from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import (
    JournalEntrySourceType,
    TraceAuthorityProfile,
    TraceCausality,
    TraceDecisionOutcome,
    TraceRecord,
    TraceResult,
    TraceScope,
    TraceTargetClass,
    VersionedTraceRef,
)
from src.config import settings
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.ledger.extension.anchored_posting import submit_manual_journal_entry, submit_system_journal_entry


async def create_anchored_test_journal_entry(
    db: AsyncSession,
    user_id: UUID,
    entry_date: date,
    memo: str,
    lines_data: list[dict],
    source_type: JournalEntrySourceType = JournalEntrySourceType.MANUAL,
    source_id: UUID | None = None,
    *,
    base_currency: str | None = None,
) -> JournalEntry:
    effective_base = base_currency or settings.base_currency
    if source_type == JournalEntrySourceType.MANUAL:
        return await submit_manual_journal_entry(
            db,
            user_id=user_id,
            entry_date=entry_date,
            memo=memo,
            rationale="Test manual entry",
            lines_data=lines_data,
            base_currency=effective_base,
        )
    return await submit_system_journal_entry(
        db,
        user_id=user_id,
        entry_date=entry_date,
        memo=memo,
        lines_data=lines_data,
        base_currency=effective_base,
        operation=f"test-{uuid4().hex[:8]}",
        source_id=source_id,
        source_type=source_type,
        post_immediately=False,
    )


async def make_account(
    db: AsyncSession,
    user_id: UUID,
    name: str = "Cash",
    account_type: AccountType = AccountType.ASSET,
    currency: str = "SGD",
    *,
    commit: bool = False,
    **kwargs,
) -> Account:
    account = Account(user_id=user_id, name=name, type=account_type, currency=currency, **kwargs)
    db.add(account)
    await (db.commit() if commit else db.flush())
    if commit:
        await db.refresh(account)
    return account


async def make_entry(
    db: AsyncSession,
    user_id: UUID,
    lines_spec: list[tuple],
    *,
    entry_date: date | None = None,
    memo: str = "Test entry",
    status: JournalEntryStatus = JournalEntryStatus.POSTED,
    source_type: JournalEntrySourceType = JournalEntrySourceType.MANUAL,
    source_id: UUID | None = None,
    commit: bool = False,
    **kwargs,
) -> JournalEntry:
    entry = JournalEntry(
        user_id=user_id,
        entry_date=entry_date or date.today(),
        memo=memo,
        source_type=source_type,
        source_id=source_id,
        status=status,
        **kwargs,
    )
    db.add(entry)
    await db.flush()
    for spec in lines_spec:
        acc_id, direction, amount = spec[:3]
        currency = spec[3] if len(spec) > 3 else "SGD"
        fx_rate = spec[4] if len(spec) > 4 else None
        db.add(
            JournalLine(
                journal_entry_id=entry.id,
                account_id=acc_id,
                direction=direction,
                amount=Decimal(str(amount)),
                currency=currency,
                fx_rate=fx_rate,
            )
        )
    await (db.commit() if commit else db.flush())
    if commit:
        await db.refresh(entry)
    return entry


def make_line(
    direction: Direction = Direction.DEBIT,
    amount: str | Decimal = "100.00",
    currency: str | None = "SGD",
    fx_rate: Decimal | None = None,
) -> JournalLine:
    return JournalLine(
        id=uuid4(),
        journal_entry_id=uuid4(),
        account_id=uuid4(),
        direction=direction,
        amount=Decimal(str(amount)),
        currency=currency,
        fx_rate=fx_rate,
    )


def lines_pair(debit_id: UUID, credit_id: UUID, amount: str | Decimal = "100.00", currency: str = "SGD") -> list[dict]:
    amt = Decimal(str(amount))
    return [
        {"account_id": debit_id, "direction": Direction.DEBIT, "amount": amt, "currency": currency},
        {"account_id": credit_id, "direction": Direction.CREDIT, "amount": amt, "currency": currency},
    ]


async def create_valid_posted_entry(
    db: AsyncSession,
    user_id: UUID,
    *,
    entry_date: date | None = None,
    memo: str = "Posted entry",
    amount: Decimal = Decimal("100.00"),
    source_type: JournalEntrySourceType = JournalEntrySourceType.MANUAL,
    source_id: UUID | None = None,
    debit_account_type: AccountType = AccountType.ASSET,
    credit_account_type: AccountType = AccountType.INCOME,
) -> JournalEntry:
    debit_acc = await make_account(db, user_id, f"{memo} cash", debit_account_type)
    credit_acc = await make_account(db, user_id, f"{memo} income", credit_account_type)
    return await make_entry(
        db,
        user_id,
        [(debit_acc.id, Direction.DEBIT, amount), (credit_acc.id, Direction.CREDIT, amount)],
        entry_date=entry_date,
        memo=memo,
        source_type=source_type,
        source_id=source_id,
        commit=True,
    )


async def create_valid_void_entry(
    db: AsyncSession,
    user_id: UUID,
    *,
    entry_date: date | None = None,
    memo: str = "Voided entry",
) -> JournalEntry:
    entry = await create_valid_posted_entry(db, user_id, entry_date=entry_date, memo=memo)
    entry_id = entry.id
    reversal = await create_valid_posted_entry(db, user_id, entry_date=entry_date, memo=f"{memo} reversal")
    entry = await db.get(JournalEntry, entry_id)
    assert entry is not None
    entry.status = JournalEntryStatus.VOID
    entry.void_reason = "test void"
    entry.void_reversal_entry_id = reversal.id
    await db.commit()
    await db.refresh(entry)
    return entry


@dataclass(frozen=True, slots=True)
class _Policy:
    assertion: VersionedTraceRef = VersionedTraceRef("ledger_policy", "test-authority", "2026-07-18")
    authority: TraceAuthorityProfile = TraceAuthorityProfile(
        package="ledger",
        tier="CODE-ONLY",
        proof_kind="exact",
        provenance="deterministic",
        execution_stage="product.runtime",
        assertion_owner_digest="1" * 64,
        producer_version="2026-07-18",
    )
    causality: TraceCausality = TraceCausality.DIRECT
    target_class: TraceTargetClass = TraceTargetClass.FINANCIAL

    def fold(self, parents: tuple[TraceRecord, ...]) -> TraceDecisionOutcome:
        return TraceDecisionOutcome(TraceResult.AUTHORITATIVE, "test_authority")


def _decision_records(
    *,
    user_id: UUID,
    target: VersionedTraceRef,
    result: TraceResult = TraceResult.AUTHORITATIVE,
    execution_id: str = "test-decision-anchor",
) -> tuple[TraceRecord, ...]:
    scope = TraceScope.tenant(user_id)
    obs = TraceRecord.observation(
        scope=scope,
        target=target,
        target_class=TraceTargetClass.FINANCIAL,
        assertion=VersionedTraceRef("ledger_observation", "test-input", "1"),
        authority=_Policy().authority,
        result=TraceResult.PASS,
        execution_id=execution_id,
        evidence_manifest_digest="2" * 64,
        occurred_at=datetime(2026, 7, 18, tzinfo=UTC),
        score=None,
        reason_code="test_input_valid",
    )
    if result is TraceResult.AUTHORITATIVE:
        return (
            obs,
            TraceRecord.decision(
                scope=scope,
                target=target,
                policy=_Policy(),
                execution_id=execution_id,
                occurred_at=datetime(2026, 7, 18, tzinfo=UTC),
                parents=(obs,),
            ),
        )
    return (
        TraceRecord.observation(
            scope=scope,
            target=target,
            target_class=TraceTargetClass.FINANCIAL,
            assertion=_Policy().assertion,
            authority=_Policy().authority,
            result=TraceResult.FAIL,
            execution_id="test-decision-anchor-rejected",
            evidence_manifest_digest="3" * 64,
            occurred_at=datetime(2026, 7, 18, tzinfo=UTC),
            score=None,
            reason_code="test_authority_rejected",
        ),
    )


class _TraceRepository:
    def __init__(self, records: tuple[TraceRecord, ...], *, current: TraceRecord | None = None) -> None:
        self._records = {record.record_id: record for record in records}
        self._current = current

    async def get(self, scope: TraceScope, record_id: UUID) -> TraceRecord | None:
        record = self._records.get(record_id)
        return record if record is not None and record.scope == scope else None

    async def current_decision(self, scope: TraceScope, _lineage) -> TraceRecord | None:
        return self._current if self._current is not None and self._current.scope == scope else None
