from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.config import settings
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
)
from src.ledger.extension.posting import submit_manual_journal_entry
from src.ledger.extension.repository import EntryDraft, create_journal_entries, post_journal_entry
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalEntryAuthorityState, JournalLine
from src.old_tables import TraceRecordRow


async def create_test_journal_entry(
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
            lines_data=lines_data,
            base_currency=effective_base,
        )
    draft = EntryDraft(entry_date, memo, lines_data, source_type, source_id)
    [entry] = await create_journal_entries(db, user_id, [draft], base_currency=effective_base)
    return entry


async def post_entry(
    db: AsyncSession,
    *,
    user_id: UUID,
    entry_date: date,
    memo: str,
    lines_data: list[dict],
    base_currency: str,
    source_type: JournalEntrySourceType = JournalEntrySourceType.SYSTEM,
    source_id: UUID | None = None,
) -> JournalEntry:
    """A posted entry of any source, as the product leaves one behind."""
    draft = EntryDraft(entry_date, memo, lines_data, source_type, source_id)
    [entry] = await create_journal_entries(db, user_id, [draft], base_currency=base_currency)
    return await post_journal_entry(db, entry, user_id, base_currency=base_currency)


async def old_anchor(db: AsyncSession, user_id: UUID) -> dict:
    """What an entry of the old pipeline carries: the id of a record in the table that production still has."""
    record_id = uuid4()
    db.add(
        TraceRecordRow(
            id=record_id,
            scope_kind="TENANT",
            scope_id=str(user_id),
            schema_version="1",
            record_type="OBSERVATION",
            target_kind="journal_command",
            target_id=str(record_id),
            target_version="1",
            target_class="FINANCIAL",
            assertion_kind="check",
            assertion_id="old-entry",
            assertion_version="1",
            authority_package="ledger",
            authority_tier="CODE-ONLY",
            proof_kind="exact",
            provenance="deterministic",
            execution_stage="product.runtime",
            assertion_owner_digest="1" * 64,
            producer_version="1",
            execution_id=str(record_id),
            evidence_manifest_digest="2" * 64,
            occurred_at=datetime.now(UTC),
            reason_code="old_entry",
            result="PASS",
            parent_count=0,
            content_digest=record_id.hex * 2,
        )
    )
    await db.flush()
    return {"decision_authority_state": JournalEntryAuthorityState.ANCHORED, "decision_anchor_id": record_id}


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
