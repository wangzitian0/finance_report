from __future__ import annotations

import hashlib
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit.money import to_money
from src.ledger import AccountType
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.platform.extension.sql import OutboxRecord
from src.portfolio.orm.portfolio import CostBasisMethod, ManagedPosition, PositionStatus
from src.pricing import (
    ManualValuationBasis,
    ManualValuationComponentType,
    ManualValuationLiquidityClass,
    build_manual_valuation_lines,
    record_manual_valuation,
    record_override,
)
from src.pricing.base.events import EVENT_TYPE, MANUAL_VALUATION_RECORDED_EVENT_TYPE
from src.pricing.base.observation import Authority, ObservationSource
from src.pricing.extension.repository import SqlObservationRepository
from src.pricing.extension.valuation import ValuationComponentItem, split_net_worth_scope
from src.pricing.orm.manual_valuation import ManualValuationSnapshot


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

    assets, _liabs = await build_manual_valuation_lines(
        db, test_user.id, as_of_date=date(2026, 6, 30), target_currency="SGD", include_restricted=True
    )
    assert [line for line in assets if "Marina Condo Appraisal" in line["name"]] == []
