from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.ledger import AccountType, Direction
from src.ledger.extension.accounting import initialize_opening_positions
from src.reporting import generate_balance_sheet
from src.reporting.extension._core import _aggregate_equity_translation_variance_sql
from src.reporting.extension.net_worth import get_net_worth_allocation_schedule
from src.schemas.reporting import BalanceSheetResponse, ReportLine
from tests.reporting._report_fixtures import post_lines, post_pair, seed_accounts, seed_fx_rates

AS_OF = date(2026, 4, 30)


async def test_opening_balance_gate_warning_and_clearing(db: AsyncSession, test_user) -> None:
    cash, income = await seed_accounts(db, test_user.id, ("Bank", AccountType.ASSET), ("Salary", AccountType.INCOME))
    await post_pair(
        db,
        test_user.id,
        date(2026, 3, 1),
        "confirmed",
        cash,
        income,
        "1000.00",
        source_type=JournalEntrySourceType.USER_CONFIRMED,
        commit=True,
    )
    bs_warn = await generate_balance_sheet(db, test_user.id, as_of_date=AS_OF, currency="SGD")
    assert any(w.get("type") == "missing_opening_balance" for w in bs_warn["opening_balance_warnings"])
    assert (await get_net_worth_allocation_schedule(db, test_user.id, as_of_date=AS_OF, currency="SGD"))[
        "opening_balance_warnings"
    ]

    await initialize_opening_positions(
        db,
        test_user.id,
        entry_date=date(2026, 1, 1),
        balances={cash.id: Decimal("500.00")},
        currency="SGD",
        base_currency="SGD",
        memo="Opening",
    )
    await db.commit()
    assert (await generate_balance_sheet(db, test_user.id, as_of_date=AS_OF, currency="SGD"))[
        "opening_balance_warnings"
    ] == []
