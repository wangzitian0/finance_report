from __future__ import annotations

import hashlib
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit.money import to_money
from src.ledger import AccountType
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.portfolio.orm.portfolio import CostBasisMethod, ManagedPosition, PositionStatus
from src.pricing import (
    ManualValuationBasis,
    ManualValuationComponentType,
    ManualValuationLiquidityClass,
    build_manual_valuation_lines,
    record_manual_valuation,
    record_override,
)
from src.pricing.base.observation import Authority, ObservationSource
from src.pricing.extension.repository import SqlObservationRepository
from src.pricing.extension.valuation import ValuationComponentItem, split_net_worth_scope
from src.pricing.orm.manual_valuation import ManualValuationSnapshot


async def test_record_manual_valuation_supersedes_the_prior_head(db: AsyncSession, test_user):
    first = await record_manual_valuation(
        db,
        test_user.id,
        component_type="property_value",
        liquidity_class="illiquid",
        as_of=date(2026, 6, 1),
        value=Decimal("500000"),
        currency="sgd",
        source="user-entry",
    )
    second = await record_manual_valuation(
        db,
        test_user.id,
        component_type="property_value",
        liquidity_class="illiquid",
        as_of=date(2026, 6, 1),
        value=Decimal("510000"),
        currency="SGD",
        source="user-entry",
    )
    await db.commit()
    heads = (
        (
            await db.execute(
                select(ManualValuationSnapshot).where(
                    ManualValuationSnapshot.user_id == test_user.id,
                    ManualValuationSnapshot.component_type == "property_value",
                    ManualValuationSnapshot.superseded_by_id.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    cands = await SqlObservationRepository(db).candidates(second.subject, date(2026, 6, 15), user_id=test_user.id)
    assert (
        (first.source, first.authority, first.value, first.currency),
        (second.value, len(heads), heads[0].value, {c.value for c in cands}),
    ) == (
        (ObservationSource.MANUAL, Authority.MANUAL, Decimal("500000.00"), "SGD"),
        (Decimal("510000.00"), 1, Decimal("510000.00"), {Decimal("500000.00"), Decimal("510000.00")}),
    )


async def test_record_manual_valuation_rollback_is_atomic(db: AsyncSession, test_user):
    user_id = test_user.id
    await record_manual_valuation(
        db,
        user_id,
        component_type="property_value",
        liquidity_class="illiquid",
        as_of=date(2026, 6, 1),
        value=Decimal("500000"),
        currency="SGD",
        source="user-entry",
    )
    await db.flush()
    await db.rollback()
    assert (
        await db.execute(select(ManualValuationSnapshot).where(ManualValuationSnapshot.user_id == user_id))
    ).scalars().all() == []


async def test_record_override_is_resolvable(db: AsyncSession, test_user):
    obs = await record_override(
        db, test_user.id, asset_identifier="AAPL", as_of=date(2026, 6, 1), price=Decimal("185.50"), currency="usd"
    )
    await db.commit()
    cands = await SqlObservationRepository(db).candidates(obs.subject, date(2026, 6, 15), user_id=test_user.id)
    assert (obs.source, obs.authority, obs.currency, len(cands), cands[0].value) == (
        ObservationSource.OVERRIDE,
        Authority.OVERRIDE,
        "USD",
        1,
        Decimal("185.50"),
    )


async def test_record_manual_valuation_links_evidence_sha256(db: AsyncSession, test_user) -> None:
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

    snapshot = await db.get(ManualValuationSnapshot, obs.id)
    assert snapshot.notes == f"Official bank valuation report [evidence_sha256:{digest}]"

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


@pytest.mark.no_db
def test_split_net_worth_scope_supports_non_english_paired_items_without_stem_affixes() -> None:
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


@pytest.fixture
async def position_for_override(db: AsyncSession, test_user):
    account = Account(user_id=test_user.id, name="Test Investment", type=AccountType.ASSET, currency="SGD")
    db.add(account)
    await db.flush()
    pos = ManagedPosition(
        user_id=test_user.id,
        account_id=account.id,
        asset_identifier="AAPL",
        quantity=Decimal("100"),
        cost_basis=Decimal("10000.00"),
        currency="SGD",
        acquisition_date=date.today() - timedelta(days=30),
        status=PositionStatus.ACTIVE,
        cost_basis_method=CostBasisMethod.FIFO,
    )
    db.add(pos)
    await db.commit()
    return pos


async def test_price_overrides_record_and_endpoint_batch_validation(
    client: AsyncClient, db: AsyncSession, test_user, position_for_override
):
    obs = await record_override(
        db, test_user.id, asset_identifier="AAPL", as_of=date.today(), price=Decimal("155.00"), currency="SGD"
    )
    db.add(
        ManagedPosition(
            user_id=test_user.id,
            account_id=position_for_override.account_id,
            asset_identifier="GOOGL",
            quantity=Decimal("10"),
            cost_basis=Decimal("1400.00"),
            currency="SGD",
            acquisition_date=date.today() - timedelta(days=30),
            status=PositionStatus.ACTIVE,
            cost_basis_method=CostBasisMethod.FIFO,
        )
    )
    await db.commit()
    today_iso = date.today().isoformat()
    mixed = await client.post(
        "/pricing/price-overrides",
        json={
            "updates": [
                {"asset_identifier": "AAPL", "price": "155.50", "currency": "SGD", "price_date": today_iso},
                {"asset_identifier": "NOPE", "price": "99.00", "currency": "SGD", "price_date": today_iso},
            ]
        },
    )
    batch = await client.post(
        "/pricing/price-overrides",
        json={
            "updates": [
                {"asset_identifier": "AAPL", "price": "155.50", "currency": "SGD", "price_date": today_iso},
                {"asset_identifier": "GOOGL", "price": "140.25", "currency": "SGD", "price_date": today_iso},
            ]
        },
    )
    invalid = await client.post("/pricing/price-overrides", json={"updates": [{"asset_identifier": "AAPL"}]})
    m_data = mixed.json()
    assert (
        (obs.value, obs.observed_at is not None),
        (
            mixed.status_code,
            m_data["updated_count"],
            m_data["results"][0]["success"],
            m_data["results"][0]["price"],
            m_data["results"][1]["success"],
            "not found" in m_data["results"][1]["message"],
        ),
        (batch.status_code, batch.json()["updated_count"], invalid.status_code),
    ) == ((Decimal("155.00"), True), (200, 2, True, "155.50", False, True), (200, 2, 422))
