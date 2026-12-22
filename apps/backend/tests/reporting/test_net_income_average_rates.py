from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.ledger import AccountType
from src.reporting import ReportError
from src.reporting.extension._core import _aggregate_net_income_sql
from tests.reporting._report_fixtures import post_pair, seed_accounts, seed_fx_rates


async def test_aggregate_net_income_raises_on_missing_fx_rate(db: AsyncSession, test_user) -> None:
    cash, sales = await seed_accounts(
        db, test_user.id, ("Cash", AccountType.ASSET, "EUR"), ("Sales", AccountType.INCOME, "EUR")
    )
    await post_pair(
        db,
        test_user.id,
        date(2025, 6, 1),
        "Sales",
        cash,
        sales,
        "100",
        currency="EUR",
        fx_rate=Decimal("1.00"),
        commit=True,
    )
    with pytest.raises(ReportError, match="No FX rate available"):
        await _aggregate_net_income_sql(db, test_user.id, "SGD", date(2025, 6, 30))
