from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from src.extraction.extension import statement_posting, statement_validation
from src.ledger import (
    AccountType,
    JournalEntryStatus,
    account_service,
    calculate_account_balance,
    initialize_opening_positions,
    list_opening_positions,
    void_journal_entry,
)
from src.ledger.extension.account_service import (
    UNEXPLAINED_GAP_EQUITY_CODE,
    get_or_create_unexplained_gap_equity_account,
)
from src.reporting.extension.balance_sheet import generate_balance_sheet
from tests.extraction._statement_run_helpers import (
    make_account,
    verify_foreign_currency_opening_and_retire,
    verify_manual_override_and_lifecycle_guards,
    verify_reconcile_chain_retirement_and_fx,
)
from tests.factories import StatementSummaryFactory


async def test_void_equity_and_ssot_constants(db, test_user):
    account = await make_account(db, test_user.id, name="SGD Checking")
    entry = await initialize_opening_positions(
        db,
        test_user.id,
        entry_date=date(2026, 1, 1),
        balances={account.id: Decimal("500")},
        currency="SGD",
        base_currency="SGD",
    )
    assert await calculate_account_balance(db, account.id, test_user.id) == Decimal("500")
    await void_journal_entry(db, entry.id, "Test void", test_user.id)
    bs = await generate_balance_sheet(db, test_user.id, as_of_date=date(2026, 1, 31), currency="SGD")
    line = next((row for row in bs["assets"] if row["account_id"] == account.id), None)
    assert await calculate_account_balance(db, account.id, test_user.id) == Decimal("0") and (
        line is None or line["amount"] == Decimal("0")
    )

    g1, g2, g_usd = (
        await get_or_create_unexplained_gap_equity_account(db, test_user.id, "SGD"),
        await get_or_create_unexplained_gap_equity_account(db, test_user.id, "sgd"),
        await get_or_create_unexplained_gap_equity_account(db, test_user.id, "USD"),
    )
    assert g1.id == g2.id != g_usd.id and (g1.code, g1.type, g1.is_system, g1.currency, g_usd.currency) == (
        UNEXPLAINED_GAP_EQUITY_CODE,
        AccountType.EQUITY,
        True,
        "SGD",
        "USD",
    )

    jan_e = await initialize_opening_positions(
        db,
        test_user.id,
        entry_date=date(2025, 1, 1),
        balances={account.id: Decimal("1000.00")},
        currency="SGD",
        base_currency="SGD",
    )
    jun_e = await initialize_opening_positions(
        db,
        test_user.id,
        entry_date=date(2025, 6, 1),
        balances={account.id: Decimal("1500.00")},
        currency="SGD",
        base_currency="SGD",
        allow_supersede=True,
    )
    await db.refresh(jan_e)
    positions = await list_opening_positions(db, user_id=test_user.id, as_of=date.max)
    assert (
        jan_e.status,
        jun_e.status,
        len(positions),
        positions[0].effective_date,
        positions[0].amount,
        await calculate_account_balance(db, account.id, test_user.id),
    ) == (
        JournalEntryStatus.VOID,
        JournalEntryStatus.POSTED,
        1,
        date(2025, 6, 1),
        Decimal("1500.00"),
        Decimal("1500.00"),
    )

    stmt = StatementSummaryFactory.build(opening_balance=Decimal("100.00"), manual_opening_balance=None)
    assert not hasattr(statement_validation, "_get_opening_balance") and (
        account_service.OPENING_BALANCE_EQUITY_CODE,
        account_service.UNEXPLAINED_GAP_EQUITY_CODE,
        statement_posting.account_service.CROSS_PERIOD_GAP_PLUG_TOLERANCE,
        statement_posting.account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE,
        stmt.effective_opening_balance(),
    ) == ("3199", "3198", Decimal("0.10"), "cross_period_gap_plug", Decimal("100.00"))
    stmt.manual_opening_balance = Decimal("250.00")
    assert stmt.effective_opening_balance() == Decimal("250.00")


@pytest.mark.parametrize(
    "verify",
    [
        verify_reconcile_chain_retirement_and_fx,
        verify_manual_override_and_lifecycle_guards,
        verify_foreign_currency_opening_and_retire,
    ],
)
async def test_extraction_2832_reconcile_chain_helpers(db, test_user, verify):
    await verify(db, test_user)
