import os
from datetime import date
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration
from src.audit import JournalEntrySourceType
from src.identity import create_access_token
from src.identity.extension.sql import User
from src.ledger import AccountType, post_journal_entry
from src.main import app
from src.pricing import ManualValuationComponentType, ValuationService
from src.reporting import (
    PackageAssembler,
    PersonalReportingFrameworkId,
    generate_balance_sheet,
    generate_cash_flow,
    generate_income_statement,
)
from tests.factories import AccountFactory, UserFactory
from tests.ledger._ledger_helpers import create_anchored_test_journal_entry as create_journal_entry


async def _seed_user(db: AsyncSession, uid, prefix: str, cap: str, sal: str) -> None:
    bank = await AccountFactory.create_async(db, user_id=uid, name=f"{prefix} Bank", type=AccountType.ASSET)
    eq = await AccountFactory.create_async(db, user_id=uid, name=f"{prefix} Equity", type=AccountType.EQUITY)
    sal_acc = await AccountFactory.create_async(db, user_id=uid, name=f"{prefix} Salary", type=AccountType.INCOME)
    for credit, amt in ((eq, Decimal(cap)), (sal_acc, Decimal(sal))):
        entry = await create_journal_entry(
            db=db,
            user_id=uid,
            entry_date=date(2026, 3, 15),
            memo="iso",
            lines_data=[
                {"account_id": bank.id, "direction": "DEBIT", "amount": amt, "currency": "SGD"},
                {"account_id": credit.id, "direction": "CREDIT", "amount": amt, "currency": "SGD"},
            ],
            source_type=JournalEntrySourceType.MANUAL,
        )
        await post_journal_entry(db, entry.id, uid)


@pytest.mark.uc("UC-01")
@pytest.mark.known_invariant_gap(
    "articulation: cash_flow_bridge_failed (delta 1000.00; unclassified cash 1000.00, discrepancy 0.00)",
    "articulation: cash_flow_bridge_failed (delta 9999.00; unclassified cash 9999.00, discrepancy 0.00)",
    reason="A hand-typed entry that moves cash against equity has no cash-flow activity: the statement leaves it unclassified",
)
async def test_reports_exclude_other_users_entries(db: AsyncSession, test_user: User, test_database_url: str) -> None:
    user_a = test_user.id
    user_b = (await UserFactory.create_async(db)).id
    await _seed_user(db, user_a, "A", "1000.00", "500.00")
    await _seed_user(db, user_b, "B", "9999.00", "7777.00")
    await db.commit()

    p_start, p_end = date(2026, 1, 1), date(2026, 12, 31)
    a_bs = await generate_balance_sheet(db, user_a, as_of_date=p_end, currency="SGD")
    a_is = await generate_income_statement(db, user_a, start_date=p_start, end_date=p_end, currency="SGD")
    b_bs = await generate_balance_sheet(db, user_b, as_of_date=p_end, currency="SGD")
    assert (
        a_bs["total_assets"],
        a_bs["is_balanced"],
        a_is["total_income"],
        a_is["net_income"],
        b_bs["total_assets"],
    ) == (Decimal("1500.00"), True, Decimal("500.00"), Decimal("500.00"), Decimal("17776.00"))
    a_lines = {line["name"] for sec in ("assets", "liabilities", "equity") for line in a_bs[sec]}
    assert not any(name.startswith("B ") for name in a_lines), a_lines

    a_cf = await generate_cash_flow(db, user_a, start_date=p_start, end_date=p_end, currency="SGD")
    b_cf = await generate_cash_flow(db, user_b, start_date=p_start, end_date=p_end, currency="SGD")
    assert (
        a_cf["summary"]["operating_activities"],
        a_cf["summary"]["financing_activities"],
        a_cf["summary"]["ending_cash"],
    ) == (Decimal("500.00"), Decimal("0.00"), Decimal("1500.00"))
    assert b_cf["summary"]["ending_cash"] == Decimal("17776.00")
    assert not any(
        "B " in str(item.get("subcategory", ""))
        for sec in ("operating", "investing", "financing")
        for item in a_cf[sec]
    )

    service = ValuationService()
    await service.create_valuation_snapshot(
        db,
        user_id=user_a,
        value=Decimal("200000.00"),
        component_type=ManualValuationComponentType.PROPERTY_VALUE,
        as_of_date=p_end,
        currency="SGD",
        source="A appraisal",
    )
    await service.create_valuation_snapshot(
        db,
        user_id=user_b,
        value=Decimal("800000.00"),
        component_type=ManualValuationComponentType.PROPERTY_VALUE,
        as_of_date=p_end,
        currency="SGD",
        source="B appraisal",
    )
    await db.commit()
    assert (
        (await service.get_latest_valuation_components(db, user_a, as_of_date=p_end)).total_assets,
        (await service.get_latest_valuation_components(db, user_b, as_of_date=p_end)).total_assets,
    ) == (Decimal("200000.00"), Decimal("800000.00"))

    assembler = PackageAssembler()
    a_pkg = await assembler.assemble(
        db,
        user_id=user_a,
        framework_id=PersonalReportingFrameworkId.US_GAAP_LIKE,
        start_date=p_start,
        end_date=p_end,
        as_of_date=p_end,
        currency="SGD",
        include_restricted=True,
    )
    b_pkg = await assembler.assemble(
        db,
        user_id=user_b,
        framework_id=PersonalReportingFrameworkId.US_GAAP_LIKE,
        start_date=p_start,
        end_date=p_end,
        as_of_date=p_end,
        currency="SGD",
        include_restricted=True,
    )
    assert Decimal(str(a_pkg.sections.balance_sheet.total_assets)) == Decimal("201500.00")
    assert Decimal(str(b_pkg.sections.balance_sheet.total_assets)) == Decimal("817776.00")
    assert "B Bank" not in str(a_pkg.sections.model_dump())

    prev_db_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = test_database_url
    try:
        transport = ASGITransport(app=app)
        tok_a = create_access_token(data={"sub": str(user_a)})
        tok_b = create_access_token(data={"sub": str(user_b)})
        async with (
            AsyncClient(
                transport=transport, base_url="http://test", headers={"Authorization": f"Bearer {tok_a}"}
            ) as ca,
            AsyncClient(
                transport=transport, base_url="http://test", headers={"Authorization": f"Bearer {tok_b}"}
            ) as cb,
        ):
            nw_ts_a = await ca.get(
                "/reports/net-worth/timeseries",
                params={"from": "2026-03-01", "to": "2026-12-31", "granularity": "monthly"},
            )
            nw_alloc_a = await ca.get("/reports/net-worth/allocation", params={"as_of_date": "2026-12-31"})
            assert nw_ts_a.status_code == 200 and nw_alloc_a.status_code == 200
            assert Decimal(str(nw_ts_a.json()["points"][-1]["net_worth"])) == Decimal("201500.00")
            assert Decimal(str(nw_alloc_a.json()["net_worth"])) == Decimal("201500.00")

            nw_ts_b = await cb.get(
                "/reports/net-worth/timeseries",
                params={"from": "2026-03-01", "to": "2026-12-31", "granularity": "monthly"},
            )
            assert nw_ts_b.status_code == 200
            assert Decimal(str(nw_ts_b.json()["points"][-1]["net_worth"])) == Decimal("817776.00")

            assert (
                await ca.post(
                    "/portfolio/trades",
                    json={
                        "side": "BUY",
                        "transaction_date": "2026-03-10",
                        "asset_identifier": "AAPL",
                        "quantity": "10",
                        "unit_price": "100.00",
                        "currency": "SGD",
                        "fees": "0.00",
                        "cost_basis_method": "FIFO",
                    },
                )
            ).status_code == 201
            assert (
                await cb.post(
                    "/portfolio/trades",
                    json={
                        "side": "BUY",
                        "transaction_date": "2026-03-10",
                        "asset_identifier": "NVDA",
                        "quantity": "20",
                        "unit_price": "500.00",
                        "currency": "SGD",
                        "fees": "0.00",
                        "cost_basis_method": "FIFO",
                    },
                )
            ).status_code == 201

            hold_a = (await ca.get("/portfolio/holdings")).json()
            hold_b = (await cb.get("/portfolio/holdings")).json()
            sum_a = (await ca.get("/portfolio/summary")).json()
            sum_b = (await cb.get("/portfolio/summary")).json()
            assert [h["asset_identifier"] for h in hold_a["items"]] == ["AAPL"]
            assert [h["asset_identifier"] for h in hold_b["items"]] == ["NVDA"]
            assert Decimal(str(sum_a["total_cost_basis"])) == Decimal("1000.00")
            assert Decimal(str(sum_b["total_cost_basis"])) == Decimal("10000.00")
    finally:
        if prev_db_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_db_url
