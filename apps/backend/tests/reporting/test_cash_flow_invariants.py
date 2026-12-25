from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import src.reporting.extension.cash_flow as cf_mod
from src.audit import Money, SqlTraceRecordRepository, TraceEmitter
from src.extraction import (
    BankStatementStatus,
    ExtractionMethod,
    SourceProvenance,
    StatementBalanceFact,
    StatementEvidenceType,
    StatementExtractionResult,
    StatementSourceType,
    extraction_trace_policy_registry,
    persist_statement_extraction_result,
)
from src.extraction.extension.extraction_trace import build_extraction_trace_records
from src.extraction.orm.statement_summary import StatementSummary
from src.identity.extension.sql import User
from src.ledger import (
    AccountType,
    Direction,
    Entry,
    account_service,
    calculate_account_balance,
    initialize_opening_positions,
    post_entry,
    submit_system_journal_entry,
)
from src.reporting import PersonalReportingFrameworkId, generate_balance_sheet, generate_cash_flow
from src.reporting.extension.package_document import PackageAssembler
from tests.reporting._report_fixtures import post_pair, seed_accounts, seed_fx_rates


@pytest.mark.uc("UC-45")
async def test_flow26_cash_flow_direct_method_invariants(db: AsyncSession, test_user: User) -> None:
    cash_hand, cash_bank, eq, rev, off, equip, inv, cap_gain, loan = await seed_accounts(
        db,
        test_user.id,
        ("Cash on Hand", AccountType.ASSET, "SGD", {"code": "1000"}),
        ("Bank Checking", AccountType.ASSET, "SGD", {"code": "1001"}),
        ("Opening Equity", AccountType.EQUITY, "SGD", {"code": "3000"}),
        ("Consulting", AccountType.INCOME, "SGD", {"code": "4000"}),
        ("Office Exp", AccountType.EXPENSE, "SGD", {"code": "5000"}),
        ("Equipment", AccountType.ASSET, "SGD", {"code": "1500"}),
        ("Securities", AccountType.ASSET, "SGD", {"code": "1200"}),
        ("Capital Gains", AccountType.INCOME, "SGD", {"code": "4100"}),
        ("Loan Payable", AccountType.LIABILITY, "SGD", {"code": "2100"}),
    )
    for dt, memo, op, entry in (
        (
            date(2025, 12, 31),
            "Init hand",
            "flow26-init-hand",
            Entry.transfer(debit=cash_hand.id, credit=eq.id, money=Money(Decimal("2000.00"), "SGD")),
        ),
        (
            date(2025, 12, 31),
            "Init bank",
            "flow26-init-bank",
            Entry.transfer(debit=cash_bank.id, credit=eq.id, money=Money(Decimal("8000.00"), "SGD")),
        ),
        (
            date(2025, 12, 31),
            "Init inv",
            "flow26-init-inv",
            Entry.transfer(debit=inv.id, credit=eq.id, money=Money(Decimal("5000.00"), "SGD")),
        ),
        (
            date(2026, 1, 5),
            "Retainer",
            "op-rev",
            Entry.transfer(debit=cash_bank.id, credit=rev.id, money=Money(Decimal("6000.00"), "SGD")),
        ),
        (
            date(2026, 1, 10),
            "Supplies",
            "op-exp",
            Entry.transfer(debit=off.id, credit=cash_bank.id, money=Money(Decimal("1800.00"), "SGD")),
        ),
        (
            date(2026, 1, 12),
            "Equip",
            "inv-buy",
            Entry.transfer(
                debit=equip.id, credit=cash_bank.id, money=Money(Decimal("3500.00"), "SGD"), event_type="investment_buy"
            ),
        ),
        (
            date(2026, 1, 15),
            "Sec sale",
            "inv-sale",
            Entry.of(
                Entry.transfer(
                    debit=cash_bank.id,
                    credit=inv.id,
                    money=Money(Decimal("2500.00"), "SGD"),
                    event_type="investment_sell",
                ).legs[0],
                Entry.transfer(
                    debit=cash_bank.id,
                    credit=inv.id,
                    money=Money(Decimal("2000.00"), "SGD"),
                    event_type="investment_sell",
                ).legs[1],
                Entry.transfer(
                    debit=cash_bank.id,
                    credit=cap_gain.id,
                    money=Money(Decimal("500.00"), "SGD"),
                    event_type="investment_realized_pnl",
                ).legs[1],
            ),
        ),
        (
            date(2026, 1, 18),
            "Drawdown",
            "fin-draw",
            Entry.transfer(
                debit=cash_bank.id,
                credit=loan.id,
                money=Money(Decimal("10000.00"), "SGD"),
                event_type="bank_txn",
                tags={"economic_category": "LOAN_PRINCIPAL"},
            ),
        ),
        (
            date(2026, 1, 25),
            "Repay",
            "fin-rep",
            Entry.transfer(
                debit=loan.id,
                credit=cash_bank.id,
                money=Money(Decimal("4000.00"), "SGD"),
                event_type="bank_txn",
                tags={"economic_category": "LOAN_PRINCIPAL"},
            ),
        ),
    ):
        await post_entry(
            db, user_id=test_user.id, entry_date=dt, memo=memo, entry=entry, base_currency="SGD", operation=op
        )
    await db.commit()

    cash_ids = frozenset((cash_hand.id, cash_bank.id))
    rep = await generate_cash_flow(
        db,
        test_user.id,
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 31),
        currency="SGD",
        cash_account_ids=cash_ids,
    )
    s, b = rep["summary"], rep["cash_bridge"]
    assert (
        s["operating_activities"],
        s["investing_activities"],
        s["financing_activities"],
        s["net_cash_flow"],
        s["beginning_cash"],
        s["ending_cash"],
    ) == (
        Decimal("4200.00"),
        Decimal("-1000.00"),
        Decimal("6000.00"),
        Decimal("9200.00"),
        Decimal("10000.00"),
        Decimal("19200.00"),
    )
    ledger_sum = sum([await calculate_account_balance(db, aid, test_user.id) for aid in cash_ids], Decimal("0.00"))
    assert s["ending_cash"] == ledger_sum
    assert (b["reconciles"], b["cash_delta"], b["unclassified_cash"], b["fx_effect"], b["discrepancy"]) == (
        True,
        Decimal("9200.00"),
        Decimal("0.00"),
        Decimal("0.00"),
        Decimal("0.00"),
    )
    assert all(len(rep[sec]) >= 2 for sec in ("operating", "investing", "financing"))
    assert (rep["proof_state"], rep["proof_reasons"]) == ("proven", [])


async def test_flow26_cash_flow_bridge_exposes_discrepancy_when_imbalanced(
    db: AsyncSession, test_user: User, monkeypatch
) -> None:
    cash, rev = await seed_accounts(
        db,
        test_user.id,
        ("Checking Imbalance", AccountType.ASSET, "SGD", {"code": "1002"}),
        ("Sales Imbalance", AccountType.INCOME, "SGD", {"code": "4001"}),
    )
    await post_entry(
        db,
        user_id=test_user.id,
        entry_date=date(2026, 2, 10),
        memo="Inflow",
        entry=Entry.transfer(debit=cash.id, credit=rev.id, money=Money(Decimal("500.00"), "SGD")),
        base_currency="SGD",
        operation="cf-inflow-test",
    )
    await db.commit()
    kw = dict(
        start_date=date(2026, 2, 1), end_date=date(2026, 2, 28), currency="SGD", cash_account_ids=frozenset([cash.id])
    )
    ok = await generate_cash_flow(db, test_user.id, **kw)
    assert (ok["cash_bridge"]["fx_effect"], ok["cash_bridge"]["discrepancy"], ok["cash_bridge"]["reconciles"]) == (
        Decimal("0.00"),
        Decimal("0.00"),
        True,
    )
    monkeypatch.setattr(cf_mod, "_line_total", lambda _items: Decimal("0.00"))
    bad = await generate_cash_flow(db, test_user.id, **kw)
    assert (bad["cash_bridge"]["fx_effect"], bad["cash_bridge"]["discrepancy"], bad["cash_bridge"]["reconciles"]) == (
        Decimal("0.00"),
        Decimal("500.00"),
        False,
    )


async def test_multicurrency_cash_bridge_exposes_discrepancy_on_missing_activity(
    db: AsyncSession, test_user, monkeypatch
) -> None:
    p_start, p_end = date(2026, 1, 1), date(2026, 1, 31)
    usd_cash, usd_rev = await seed_accounts(
        db, test_user.id, ("USD Checking", AccountType.ASSET, "USD"), ("USD Consulting", AccountType.INCOME, "USD")
    )
    await seed_fx_rates(
        db,
        ("USD", "SGD", "1.30", p_start),
        ("USD", "SGD", "1.35", date(2026, 1, 15)),
        ("USD", "SGD", "1.40", p_end),
        commit=False,
    )
    await post_pair(
        db,
        test_user.id,
        date(2026, 1, 15),
        "Client USD",
        usd_cash,
        usd_rev,
        "100.00",
        currency="USD",
        fx_rate=Decimal("1.35"),
        commit=True,
    )

    rep = await generate_cash_flow(
        db, test_user.id, start_date=p_start, end_date=p_end, currency="SGD", cash_account_ids=frozenset([usd_cash.id])
    )
    assert rep["cash_bridge"] == {
        "classified_activity": Decimal("135.00"),
        "unclassified_cash": Decimal("0.00"),
        "opening_stock_adjustment": Decimal("0.00"),
        "fx_effect": Decimal("5.00"),
        "cash_delta": Decimal("140.00"),
        "discrepancy": Decimal("0.00"),
        "reconciles": True,
    }
    monkeypatch.setattr(cf_mod, "_line_total", lambda _items: Decimal("0.00"))
    bad = await generate_cash_flow(
        db, test_user.id, start_date=p_start, end_date=p_end, currency="SGD", cash_account_ids=frozenset([usd_cash.id])
    )
    assert (bad["cash_bridge"]["fx_effect"], bad["cash_bridge"]["discrepancy"], bad["cash_bridge"]["reconciles"]) == (
        Decimal("5.00"),
        Decimal("135.00"),
        False,
    )


async def test_multicurrency_cash_bridge_absorbs_per_line_fx_rounding_residue(db: AsyncSession, test_user) -> None:
    cny_cash, cny_exp = await seed_accounts(
        db,
        test_user.id,
        ("CNY Cash", AccountType.ASSET, "CNY", {"code": "1012"}),
        ("CNY Expense", AccountType.EXPENSE, "CNY", {"code": "5012"}),
    )
    await seed_fx_rates(
        db, ("CNY", "SGD", "0.188304", date(2024, 1, 15)), ("CNY", "SGD", "0.192490", date(2024, 2, 28)), commit=False
    )
    for idx in range(4):
        await post_pair(
            db,
            test_user.id,
            date(2024, 1, 15),
            f"CNY coffee {idx}",
            cny_exp,
            cny_cash,
            "10.00",
            currency="CNY",
            fx_rate=Decimal("0.188304"),
        )
    await db.commit()
    rep = await generate_cash_flow(
        db,
        test_user.id,
        start_date=date(2024, 1, 1),
        end_date=date(2024, 2, 28),
        currency="SGD",
        cash_account_ids=frozenset([cny_cash.id]),
    )
    assert rep["cash_bridge"] == {
        "classified_activity": Decimal("-7.52"),
        "unclassified_cash": Decimal("0.00"),
        "opening_stock_adjustment": Decimal("0.00"),
        "fx_effect": Decimal("-0.18"),
        "cash_delta": Decimal("-7.70"),
        "discrepancy": Decimal("0.00"),
        "reconciles": True,
    }


async def test_cash_flow_pre_period_fx_matches_prior_day_balance_sheet(db: AsyncSession, test_user: User) -> None:
    """Pre-period entries value beginning_cash at start_date - 1 to match BalanceSheet(as_of=start_date - 1)."""
    usd_cash, usd_rev = await seed_accounts(
        db,
        test_user.id,
        ("USD Checking Prior", AccountType.ASSET, "USD"),
        ("USD Sales Prior", AccountType.INCOME, "USD"),
    )
    await seed_fx_rates(
        db,
        ("USD", "SGD", "1.30", date(2026, 1, 15)),
        ("USD", "SGD", "1.30", date(2026, 1, 31)),
        ("USD", "SGD", "1.35", date(2026, 2, 1)),
        ("USD", "SGD", "1.40", date(2026, 2, 28)),
        commit=False,
    )
    await post_pair(
        db,
        test_user.id,
        date(2026, 1, 15),
        "Pre-period USD",
        usd_cash,
        usd_rev,
        "100.00",
        currency="USD",
        fx_rate=Decimal("1.30"),
        commit=True,
    )
    prior_bs = await generate_balance_sheet(db, test_user.id, as_of_date=date(2026, 1, 31), currency="SGD")
    cf = await generate_cash_flow(
        db,
        test_user.id,
        start_date=date(2026, 2, 1),
        end_date=date(2026, 2, 28),
        currency="SGD",
        cash_account_ids=frozenset([usd_cash.id]),
    )
    assert prior_bs["total_assets"] == Decimal("130.00")
    assert cf["summary"]["beginning_cash"] == Decimal("130.00")
    assert cf["summary"]["ending_cash"] == Decimal("140.00")
    assert cf["cash_bridge"]["fx_effect"] == Decimal("10.00")
    assert cf["cash_bridge"]["discrepancy"] == Decimal("0.00")
    assert cf["cash_bridge"]["reconciles"] is True


async def test_cash_flow_card_repayment_and_cash_fx_conversion_spread(db: AsyncSession, test_user: User) -> None:
    """CARD_REPAYMENT maps to Financing and cash-to-cash FX spreads stay in fx_effect cleanly."""
    sgd_cash, usd_cash, card, eq = await seed_accounts(
        db,
        test_user.id,
        ("SGD Bank", AccountType.ASSET, "SGD", {"code": "1015"}),
        ("USD Bank", AccountType.ASSET, "USD", {"code": "1016"}),
        ("Visa Card", AccountType.LIABILITY, "SGD", {"code": "2200"}),
        ("Opening Eq", AccountType.EQUITY, "SGD", {"code": "3001"}),
    )
    await seed_fx_rates(
        db,
        ("USD", "SGD", "1.35", date(2026, 1, 15)),
        ("USD", "SGD", "1.40", date(2026, 1, 31)),
        commit=False,
    )
    await initialize_opening_positions(
        db,
        test_user.id,
        entry_date=date(2026, 1, 1),
        balances={sgd_cash.id: Decimal("1000.00")},
        currency="SGD",
        base_currency="SGD",
    )
    await post_entry(
        db,
        user_id=test_user.id,
        entry_date=date(2026, 1, 1),
        memo="Card opening",
        entry=Entry.transfer(debit=eq.id, credit=card.id, money=Money(Decimal("200.00"), "SGD")),
        base_currency="SGD",
        operation="card-open",
    )
    await post_entry(
        db,
        user_id=test_user.id,
        entry_date=date(2026, 1, 15),
        memo="Pay Visa",
        entry=Entry.transfer(
            debit=card.id,
            credit=sgd_cash.id,
            money=Money(Decimal("150.00"), "SGD"),
            event_type="bank_txn",
            tags={"economic_category": "CARD_REPAYMENT"},
        ),
        base_currency="SGD",
        operation="card-repay",
    )
    await submit_system_journal_entry(
        db,
        user_id=test_user.id,
        entry_date=date(2026, 1, 15),
        memo="Convert SGD to USD",
        lines_data=[
            {
                "account_id": usd_cash.id,
                "direction": Direction.DEBIT,
                "amount": Decimal("100.00"),
                "currency": "USD",
                "fx_rate": Decimal("1.360000"),
            },
            {
                "account_id": sgd_cash.id,
                "direction": Direction.CREDIT,
                "amount": Decimal("136.00"),
                "currency": "SGD",
            },
        ],
        base_currency="SGD",
        operation="cash-fx-convert",
    )
    await db.commit()

    rep = await generate_cash_flow(
        db,
        test_user.id,
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 31),
        currency="SGD",
        cash_account_ids=frozenset([sgd_cash.id, usd_cash.id]),
    )
    assert rep["summary"]["financing_activities"] == Decimal("-150.00")
    assert rep["cash_bridge"]["unclassified_cash"] == Decimal("0.00")
    assert rep["cash_bridge"]["fx_effect"] == Decimal("4.00")
    assert rep["cash_bridge"]["discrepancy"] == Decimal("0.00")
    assert rep["cash_bridge"]["reconciles"] is True
    assert rep["proof_state"] == "proven"


async def test_cash_flow_3198_plug_on_start_date_and_adjacent_gap_blocks_package(
    db: AsyncSession, test_user: User
) -> None:
    """3198 gap plug dated on start_date goes to opening_stock_adjustment and always blocks Package readiness."""
    test_user.base_currency = "SGD"
    [bank] = await seed_accounts(db, test_user.id, ("Continuity Bank", AccountType.ASSET, "SGD"))
    gap_eq = await account_service.get_or_create_unexplained_gap_equity_account(db, test_user.id, "SGD")
    digest = sha256(f"{test_user.id}:{bank.id}:adj".encode()).hexdigest()
    stmt = StatementSummary(
        user_id=test_user.id,
        file_hash=digest,
        institution="Continuity Bank",
        account_id=bank.id,
        currency="SGD",
        period_start=date(2026, 1, 1),
        period_end=date(2026, 2, 28),
        opening_balance=Decimal("100.00"),
        closing_balance=Decimal("150.00"),
        status=BankStatementStatus.APPROVED,
        confidence_score=99,
        balance_validated=True,
    )
    db.add(stmt)
    await db.flush()
    src_res = StatementExtractionResult.create(
        producer_version="test-3380",
        source_content_digest=digest,
        source_type=StatementSourceType.BANK,
        evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
        institution="Continuity Bank",
        account_last4="0001",
        period_start=date(2026, 1, 1),
        period_end=date(2026, 2, 28),
        balances=(StatementBalanceFact(currency="SGD", opening=Decimal("100.00"), closing=Decimal("150.00")),),
        transactions=(),
        positions=(),
        confidence=Decimal("0.99"),
        balance_validated=True,
        warnings=(),
        review_reasons=(),
        provenance=SourceProvenance(
            intake_mode="pdf", method=ExtractionMethod.DETERMINISTIC, provider="test", model="test@1"
        ),
        statement_currency="SGD",
    )
    traces = build_extraction_trace_records(
        src_res, user_id=test_user.id, execution_id=f"test-3380:{stmt.id}", occurred_at=datetime.now(UTC)
    )
    await TraceEmitter(SqlTraceRecordRepository(db, extraction_trace_policy_registry())).emit_many(traces)
    await persist_statement_extraction_result(
        db, statement=stmt, result=src_res, source_trace_record_id=traces[0].record_id
    )
    await initialize_opening_positions(
        db,
        test_user.id,
        entry_date=date(2026, 1, 1),
        balances={bank.id: Decimal("100.00")},
        currency="SGD",
        base_currency="SGD",
    )
    await submit_system_journal_entry(
        db,
        user_id=test_user.id,
        entry_date=date(2026, 2, 1),
        memo="Adjacent gap plug on period start_date",
        lines_data=[
            {
                "account_id": bank.id,
                "direction": Direction.DEBIT,
                "amount": Decimal("50.00"),
                "currency": "SGD",
                "event_type": account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE,
                "tags": {"gap_start": "2026-01-31", "gap_end": "2026-02-01"},
            },
            {
                "account_id": gap_eq.id,
                "direction": Direction.CREDIT,
                "amount": Decimal("50.00"),
                "currency": "SGD",
                "event_type": account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE,
                "tags": {"gap_start": "2026-01-31", "gap_end": "2026-02-01"},
            },
        ],
        base_currency="SGD",
        operation="adjacent-gap-plug",
    )
    await db.commit()

    cf = await generate_cash_flow(
        db,
        test_user.id,
        start_date=date(2026, 2, 1),
        end_date=date(2026, 2, 28),
        currency="SGD",
        cash_account_ids=frozenset([bank.id]),
    )
    assert cf["summary"]["beginning_cash"] == Decimal("100.00")
    assert cf["cash_bridge"]["opening_stock_adjustment"] == Decimal("50.00")
    assert "opening_gap_months" not in cf["cash_bridge"]
    assert cf["cash_bridge"]["reconciles"] is True

    readiness = await PackageAssembler().evaluate_readiness(
        db,
        user_id=test_user.id,
        framework_id=PersonalReportingFrameworkId.US_GAAP_LIKE,
        start_date=date(2026, 2, 1),
        end_date=date(2026, 2, 28),
        as_of_date=date(2026, 2, 28),
        currency="SGD",
    )
    assert readiness.state.value == "blocked"
    assert "statement_continuity_gap" in {b.code for b in readiness.blockers}


async def test_1199_card_repayment_liability_classifies_as_financing(db: AsyncSession, test_user: User) -> None:
    """Credit card repayment through 1199 Processing -> LIABILITY classifies as Financing, never Unclassified."""
    from src.ledger import calculate_account_balance, get_or_create_processing_account, submit_system_journal_entry

    bank, card = await seed_accounts(
        db,
        test_user.id,
        ("DBS Bank", AccountType.ASSET, "SGD"),
        ("DBS Visa", AccountType.LIABILITY, "SGD", {"code": "AUTO-CARD"}),
    )
    processing = await get_or_create_processing_account(db, test_user.id, currency="SGD")
    await initialize_opening_positions(
        db,
        test_user.id,
        entry_date=date(2026, 1, 1),
        balances={bank.id: Decimal("2000.00"), card.id: Decimal("500.00")},
        currency="SGD",
        base_currency="SGD",
    )
    for entry_date, memo, event_type, debit, credit in (
        (date(2026, 2, 5), "Credit card payment", "transfer_out", processing, bank),
        (date(2026, 2, 6), "Payment received", "transfer_in", card, processing),
    ):
        await submit_system_journal_entry(
            db,
            user_id=test_user.id,
            entry_date=entry_date,
            memo=memo,
            lines_data=[
                {
                    "account_id": account.id,
                    "direction": direction,
                    "amount": Decimal("500.00"),
                    "currency": "SGD",
                    "event_type": event_type,
                }
                for account, direction in ((debit, Direction.DEBIT), (credit, Direction.CREDIT))
            ],
            base_currency="SGD",
            operation="test-card-repayment",
            source_id=uuid4(),
        )
    await db.commit()

    assert await calculate_account_balance(db, processing.id, test_user.id) == Decimal("0.00")
    cf = await generate_cash_flow(
        db,
        test_user.id,
        start_date=date(2026, 2, 1),
        end_date=date(2026, 2, 28),
        currency="SGD",
        cash_account_ids=frozenset([bank.id, processing.id]),
    )
    assert cf["summary"]["beginning_cash"] == Decimal("2000.00")
    assert cf["summary"]["ending_cash"] == Decimal("1500.00")
    assert cf["summary"]["financing_activities"] == Decimal("-500.00")
    assert cf["cash_bridge"]["unclassified_cash"] == Decimal("0.00")
    assert cf["cash_bridge"]["reconciles"] is True
