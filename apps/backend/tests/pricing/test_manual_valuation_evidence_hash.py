"""Phase 3 tests for manual valuation evidence SHA-256, ManualValuationRecorded, and language-neutral scope."""

from datetime import date
from decimal import Decimal
import hashlib

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit.money import to_money
from src.ledger import Account, AccountType, JournalEntry, JournalLine
from src.platform.extension.sql import OutboxRecord
from src.pricing import (
    ManualValuationBasis,
    ManualValuationComponentType,
    ManualValuationLiquidityClass,
    build_manual_valuation_lines,
    record_manual_valuation,
)
from src.pricing.extension.valuation import ValuationComponentItem, split_net_worth_scope


async def test_record_manual_valuation_emits_event_and_links_evidence_sha256(db: AsyncSession, test_user) -> None:
    digest = hashlib.sha256(b"%PDF-1.4 property appraisal 950000 SGD").hexdigest()
    asset_account = Account(
        user_id=test_user.id,
        name="Investment Condo Valuation",
        type=AccountType.ASSET,
        currency="SGD",
        is_active=True,
    )
    db.add(asset_account)
    await db.flush()

    obs = await record_manual_valuation(
        db,
        test_user.id,
        component_type=ManualValuationComponentType.PROPERTY_VALUE,
        liquidity_class=ManualValuationLiquidityClass.ILLIQUID,
        as_of=date(2026, 6, 30),
        value=Decimal("950000.00"),
        currency="SGD",
        source="Marina Condo Appraisal",
        valuation_basis=ManualValuationBasis.MARKET_APPRAISAL,
        notes="Official bank valuation report",
        evidence_sha256=digest,
        target_account_id=asset_account.id,
        base_currency="SGD",
    )
    await db.flush()

    outbox_rows = (
        (
            await db.execute(
                select(OutboxRecord).where(
                    OutboxRecord.source_pkg == "pricing",
                    OutboxRecord.event_type == "pricing.ManualValuationRecorded",
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(outbox_rows) == 1
    assert outbox_rows[0].status == "pending"
    assert outbox_rows[0].payload["evidence_sha256"] == digest
    assert outbox_rows[0].payload["snapshot_id"] == str(obs.id)

    # Ledger delta entry created via BalancedPostingCommand (debit ASSET, credit EQUITY offset)
    entries = (
        (
            await db.execute(
                select(JournalEntry).where(
                    JournalEntry.user_id == test_user.id,
                    JournalEntry.source_id == obs.id,
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(entries) == 1
    lines = (await db.execute(select(JournalLine).where(JournalLine.journal_entry_id == entries[0].id))).scalars().all()
    assert len(lines) == 2
    assert sum(to_money(line.amount) for line in lines if line.direction.value == "DEBIT") == Decimal("950000.00")

    # Because this snapshot was already booked to the ledger, build_manual_valuation_lines must not double-count it
    assets, _liabs = await build_manual_valuation_lines(
        db, test_user.id, as_of_date=date(2026, 6, 30), target_currency="SGD", include_restricted=True
    )
    assert [line for line in assets if "Marina Condo Appraisal" in line["name"]] == []


def test_split_net_worth_scope_supports_non_english_paired_items_without_stem_affixes() -> None:
    from uuid import uuid4

    prop = ValuationComponentItem(
        id=uuid4(),
        component_type=ManualValuationComponentType.PROPERTY_VALUE.value,
        liquidity_class=ManualValuationLiquidityClass.ILLIQUID.value,
        as_of_date=date(2026, 6, 30),
        value=Decimal("2000000.00"),
        currency="CNY",
        source="上海静安住宅 估值 001",
        provenance="manual",
    )
    mort = ValuationComponentItem(
        id=uuid4(),
        component_type=ManualValuationComponentType.MORTGAGE_BALANCE.value,
        liquidity_class=ManualValuationLiquidityClass.LIABILITY.value,
        as_of_date=date(2026, 6, 30),
        value=Decimal("1000000.00"),
        currency="CNY",
        source="上海静安住宅 按揭 001",
        provenance="manual",
    )
    cash_tax = ValuationComponentItem(
        id=uuid4(),
        component_type=ManualValuationComponentType.TAX_PAYABLE.value,
        liquidity_class=ManualValuationLiquidityClass.LIABILITY.value,
        as_of_date=date(2026, 6, 30),
        value=Decimal("5000.00"),
        currency="CNY",
        source="个人所得税",
        provenance="manual",
    )
    included, excluded = split_net_worth_scope([prop, mort, cash_tax], include_restricted=False)
    assert [item.source for item in included] == ["个人所得税"]
    assert {item.source for item in excluded} == {"上海静安住宅 估值 001", "上海静安住宅 按揭 001"}
