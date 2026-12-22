"""Permanent L3 invariant-core seam suite solidifying S1-S5 against real PostgreSQL (#3329)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.composition import compose_statement_posting_dependencies
from src.extraction import (
    BankStatementStatus,
    DispositionContext,
    DispositionPolicy,
    DispositionStatus,
    EconomicIntent,
    IntentProposal,
    IntentProposalOrigin,
    RetireStatementCommand,
    StatementTransaction,
    TransactionDirection,
)
from src.extraction.base.caliber_reconciler import check_brokerage_positions, splice_targeted_page_rows
from src.extraction.base.types import StatementPostingStatus
from src.extraction.extension.source_lifecycle import retire_statement
from src.extraction.extension.statement_posting import auto_create_posted_entries_for_statement
from src.extraction.extension.statement_validation import approve_statement_with_transactions
from src.extraction.orm.layer2 import AtomicPosition, AtomicTransaction
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
    account_service,
    create_transfer_in_entry,
    create_transfer_out_entry,
    find_transfer_pairs,
    get_processing_balance,
    initialize_opening_positions,
    post_journal_entry,
    submit_system_journal_entry,
    verify_accounting_equation,
)
from src.ledger.extension.account_service import (
    UNEXPLAINED_GAP_EQUITY_CODE,
    get_or_create_unexplained_gap_equity_account,
)
from src.ledger.extension.processing import get_unpaired_transfers, settle_fx_transfer_pair
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry
from src.portfolio import InvestmentAccountingService, PortfolioService, PositionService, TradeAccounts, TradeOrder
from src.portfolio.orm.portfolio import ManagedPosition
from src.reconciliation import ClassificationStatus, RuleType
from src.reconciliation.extension.auto_fill import auto_fill_default_statement_dispositions
from src.reconciliation.extension.correction_service import lookup_exact_correction_priors
from src.reconciliation.orm.classification import ClassificationRule, TransactionClassification
from src.reconciliation.orm.correction import CorrectionLog
from src.reporting import (
    PackageAssembler,
    PersonalReportingFrameworkId,
    generate_balance_sheet,
    generate_cash_flow,
    generate_income_statement,
    verify_three_statement_articulation,
)
from src.reporting.base.balance_sheet_calculator import absorb_translation_rounding
from src.pricing import PricingError
from src.pricing.extension.fx import get_exchange_rate
from src.pricing.orm.market_data import FxRate
from tests.api._statement_router_fixtures import add_txn, create_statement_with_bank
from tests.factories import AccountFactory, AtomicTransactionFactory, UserFactory
from tests.ledger._ledger_helpers import create_anchored_test_journal_entry as create_journal_entry
from tests.reporting._report_fixtures import post_lines, seed_accounts
from tests.statement_ingestion import posting_dependencies

pytestmark = pytest.mark.integration


@pytest.mark.uc("UC-27")
@pytest.mark.known_invariant_gap(
    "processing_not_cleared: 100.00 SGD is still in transit",
    "statement_unavailable: cash flow answered 400: No FX rate available for USD/SGD",
    "articulation: balance sheet is not balanced (delta 1350.00)",
    reason="The journey ends with one transfer leg that no other leg pairs. It books a USD line with no market rate: "
    "the cash flow refuses the period, and the balance sheet answers with the USD account as 0.00, unbalanced, with a warning",
)
async def test_s1_review_required_unclassified_card_and_sequential_transfer_clearing(
    db: AsyncSession, test_user
) -> None:
    """S1/S2: REVIEW_REQUIRED atomicity, UNCLASSIFIED auto-fill block, card LIABILITY, and ±2d FX clearing."""
    uid = test_user.id

    # (a) Unconfirmed transfer blocks statement posting atomically (0 posted JournalEntry rows).
    stmt, _bank = await create_statement_with_bank(db, uid, "seam_s1_review_req", closing="75.00", confidence=90)
    txn_transfer = await add_txn(
        db,
        stmt,
        txn_date=date(2026, 2, 10),
        description="WIRE TO BROKERAGE",
        amount=Decimal("25.00"),
        direction="OUT",
    )
    rule = ClassificationRule(
        user_id=uid,
        created_by=uid,
        rule_name=f"seam-s1-rule-{uuid4()}",
        version_number=1,
        effective_date=date(2026, 1, 1),
        rule_type=RuleType.ML_MODEL,
        rule_config={},
    )
    db.add(rule)
    await db.flush()
    db.add(
        TransactionClassification(
            atomic_txn_id=txn_transfer.id,
            rule_version_id=rule.id,
            account_id=None,
            confidence_score=95,
            status=ClassificationStatus.DRAFT,
            tags={"category": "TRANSFER"},
        )
    )
    await db.flush()
    approved_stmt, approved_txns = await approve_statement_with_transactions(db, stmt.id, uid)

    async def _no_exclusions(_db, _ids):
        return set()

    from dataclasses import replace

    outcome = await auto_create_posted_entries_for_statement(
        db,
        approved_stmt,
        uid,
        dependencies=replace(posting_dependencies(), transfer_exclusions=_no_exclusions),
        transactions=approved_txns,
    )
    assert (outcome.status, outcome.created_count) == (StatementPostingStatus.REVIEW_REQUIRED, 0)
    assert list((await db.execute(select(JournalEntry.id).where(JournalEntry.user_id == uid))).scalars()) == []

    # (b) DispositionPolicy blocks UNCLASSIFIED/confidence=0 machine proposals, and non-PnL TRANSFER never leaks to Expense.
    zero_policy = DispositionPolicy(version="disposition-v1-accept-any-score", authoritative_threshold=Decimal("0"))
    policy_txn = StatementTransaction(
        transaction_id=uuid4(),
        transaction_date=date(2026, 2, 12),
        amount=Decimal("100.00"),
        currency="SGD",
        direction=TransactionDirection.OUT,
        description="OPAQUE MERCHANT",
    )
    for bad_proposal in (
        IntentProposal(
            schema_version="1",
            policy_version="economic-intent-v1",
            intent=EconomicIntent.EXPENSE,
            category="UNCLASSIFIED",
            origin=IntentProposalOrigin.LIVE_LLM,
            confidence=Decimal("0.95"),
            evidence=("recorded-description",),
        ),
        IntentProposal(
            schema_version="1",
            policy_version="economic-intent-v1",
            intent=EconomicIntent.EXPENSE,
            category="DINING",
            origin=IntentProposalOrigin.LIVE_LLM,
            confidence=Decimal("0"),
            evidence=("recorded-description",),
        ),
    ):
        dec = zero_policy.decide(
            policy_txn,
            proposal=bad_proposal,
            context=DispositionContext(counter_account_id=uuid4()),
        )
        assert dec.status is DispositionStatus.REVIEW and dec.command is None

    stmt_uncls, _ = await create_statement_with_bank(db, uid, "seam_s1_uncls", closing="0.00", confidence=90)
    txn_uncls = await add_txn(
        db,
        stmt_uncls,
        txn_date=date(2026, 2, 12),
        description="MYSTERY TRANSFER OUT",
        amount=Decimal("100.00"),
        direction="OUT",
    )
    db.add(
        TransactionClassification(
            atomic_txn_id=txn_uncls.id,
            rule_version_id=rule.id,
            account_id=None,
            confidence_score=90,
            status=ClassificationStatus.DRAFT,
            tags={"category": "TRANSFER"},
        )
    )
    await db.flush()
    await auto_fill_default_statement_dispositions(db, stmt_uncls, uid)
    is_before_card = await generate_income_statement(
        db, uid, start_date=date(2026, 2, 1), end_date=date(2026, 2, 28), currency="SGD"
    )
    assert is_before_card["net_income"] == Decimal("0.00")

    # (c) Credit card LIABILITY statement increases Liabilities/Expenses, keeping Cash Asset = 0.00.
    card_liab = await AccountFactory.create_async(
        db, user_id=uid, name="Citi Visa", code="2100", type=AccountType.LIABILITY
    )
    opening_eq = await AccountFactory.create_async(
        db, user_id=uid, name="Opening Eq", code="3199", type=AccountType.EQUITY
    )
    dining_exp = await AccountFactory.create_async(
        db, user_id=uid, name="Dining", code="5200", type=AccountType.EXPENSE
    )
    for debit_acc, credit_acc, amt in (
        (opening_eq, card_liab, Decimal("500.00")),
        (dining_exp, card_liab, Decimal("120.00")),
    ):
        je = await create_journal_entry(
            db=db,
            user_id=uid,
            entry_date=date(2026, 2, 15),
            memo="Card liability booking",
            lines_data=[
                {"account_id": debit_acc.id, "direction": "DEBIT", "amount": amt, "currency": "SGD"},
                {"account_id": credit_acc.id, "direction": "CREDIT", "amount": amt, "currency": "SGD"},
            ],
            source_type=JournalEntrySourceType.MANUAL,
        )
        await post_journal_entry(db, je.id, uid)
    await db.flush()
    bs_card = await generate_balance_sheet(db, uid, as_of_date=date(2026, 2, 28), currency="SGD")
    assert bs_card["is_balanced"] is True
    assert bs_card["equation_delta"] == Decimal("0.00")
    assert bs_card["total_liabilities"] == Decimal("620.00")
    assert bs_card["net_income"] == Decimal("-120.00")

    # (d) Sequential Bank A (USD, day 20) -> 1199 -> Bank B (SGD, day 22, different description) pairs & clears 1199.
    fx_user = await UserFactory.create_async(db)
    fx_uid = fx_user.id
    usd_bank = await AccountFactory.create_async(
        db, user_id=fx_uid, name="USD Bank", code="1111", type=AccountType.ASSET, currency="USD"
    )
    sgd_bank = await AccountFactory.create_async(
        db, user_id=fx_uid, name="SGD Bank", code="1110", type=AccountType.ASSET, currency="SGD"
    )
    await db.flush()
    out_je = await create_transfer_out_entry(
        db,
        user_id=fx_uid,
        source_account_id=usd_bank.id,
        amount=Decimal("1000.00"),
        txn_date=date(2026, 2, 20),
        description="OUTBOUND USD WIRE",
        currency="USD",
        base_currency="SGD",
        fx_rate=Decimal("1.350000"),
        source_id=uuid4(),
    )
    assert await get_processing_balance(db, fx_uid, currency="SGD") == Decimal("1350.00")
    in_je = await create_transfer_in_entry(
        db,
        user_id=fx_uid,
        dest_account_id=sgd_bank.id,
        amount=Decimal("1365.00"),
        txn_date=date(2026, 2, 22),
        description="FAST DEPOSIT DBS",
        currency="SGD",
        base_currency="SGD",
        source_id=uuid4(),
    )
    pairs = await find_transfer_pairs(db, fx_uid, currency="SGD", description_scorer=lambda _a, _b: 0.0, threshold=85)
    assert [(p.out_entry.id, p.in_entry.id) for p in pairs] == [(out_je.id, in_je.id)]
    await settle_fx_transfer_pair(db, user_id=fx_uid, out_entry_id=out_je.id, in_entry_id=in_je.id, base_currency="SGD")
    assert await get_processing_balance(db, fx_uid, currency="SGD") == Decimal("0.00")
    assert await get_unpaired_transfers(db, fx_uid, currency="SGD") == []
    assert await verify_accounting_equation(db, user_id=fx_uid, base_currency="SGD") is True


@pytest.mark.known_invariant_gap(
    "articulation: cash_flow_bridge_failed (delta 1350.00; unclassified cash 1350.00, discrepancy 0.00)",
    reason="A hand-typed entry that moves cash against equity has no cash-flow activity: the statement leaves it unclassified",
)
async def test_s2_multicurrency_cta_non_plugging_and_offline_missing_fx_block(db: AsyncSession, test_user) -> None:
    """S2/Phase1: non-base CTA accuracy, unrounded-only rounding absorption, and offline DB-inverse vs missing FX."""
    uid = test_user.id
    usd_bank, equity = await seed_accounts(
        db,
        uid,
        ("USD Brokerage Cash", AccountType.ASSET, "USD"),
        ("Opening Balance Equity", AccountType.EQUITY, "SGD"),
    )
    db.add_all(
        [
            FxRate(
                base_currency="USD",
                quote_currency="SGD",
                rate=Decimal("1.350000"),
                rate_date=date(2026, 1, 1),
                source="seam",
            ),
            FxRate(
                base_currency="USD",
                quote_currency="SGD",
                rate=Decimal("1.400000"),
                rate_date=date(2026, 1, 31),
                source="seam",
            ),
        ]
    )
    await db.flush()
    await post_lines(
        db,
        uid,
        date(2026, 1, 1),
        "Seed USD position",
        [
            (usd_bank, Direction.DEBIT, "1000.00", "USD", Decimal("1.350000")),
            (equity, Direction.CREDIT, "1350.00", "SGD", None),
        ],
    )
    await db.flush()

    bs_sgd = await generate_balance_sheet(db, uid, as_of_date=date(2026, 1, 31), currency="SGD")
    bs_usd = await generate_balance_sheet(db, uid, as_of_date=date(2026, 1, 31), currency="USD")
    assert (bs_sgd["is_balanced"], bs_sgd["equation_delta"]) == (True, Decimal("0.00"))
    assert (bs_usd["is_balanced"], bs_usd["equation_delta"]) == (True, Decimal("0.00"))

    # absorb_translation_rounding never swallows a real 0.01 imbalance when unrounded_delta != 0.
    assert absorb_translation_rounding(
        cta_adjustment=Decimal("5.00"),
        residual=Decimal("0.01"),
        rounded_figure_count=10,
        unrounded_delta=Decimal("0.01"),
    ) == Decimal("5.00")
    assert absorb_translation_rounding(
        cta_adjustment=Decimal("5.00"),
        residual=Decimal("0.01"),
        rounded_figure_count=10,
        unrounded_delta=Decimal("0.0002"),
    ) == Decimal("5.01")

    # Offline lazy_load=False, derive_stored=True resolves DB-stored pair & DB inverse without network, but fails closed on missing EUR/SGD.
    direct_rate = await get_exchange_rate(db, "USD", "SGD", date(2026, 1, 31), lazy_load=False, derive_stored=True)
    inv_rate = await get_exchange_rate(db, "SGD", "USD", date(2026, 1, 31), lazy_load=False, derive_stored=True)
    assert direct_rate == Decimal("1.400000")
    assert abs(inv_rate - (Decimal("1") / Decimal("1.400000"))) < Decimal("0.00001")
    with pytest.raises((ValueError, PricingError)):
        await get_exchange_rate(db, "EUR", "SGD", date(2026, 1, 31), lazy_load=False, derive_stored=True)

    # Missing FX rate triggers BLOCKED readiness in PackageAssembler.
    readiness = await PackageAssembler().evaluate_readiness(
        db,
        user_id=uid,
        framework_id=PersonalReportingFrameworkId.US_GAAP_LIKE,
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 31),
        as_of_date=date(2026, 1, 31),
        currency="EUR",
    )
    assert readiness.state.value == "blocked"
    assert any(b.code == "missing_fx_rates" for b in readiness.blockers)


@pytest.mark.known_invariant_gap(
    "articulation: cash_flow_bridge_failed (delta 100.00; unclassified cash 100.00, discrepancy 0.00)",
    reason="A hand-typed entry that moves cash against equity has no cash-flow activity: the statement leaves it unclassified",
)
async def test_s3_brokerage_custody_separation_and_point_in_time_holdings(db: AsyncSession, test_user) -> None:
    """S3/Phase2B: brokerage cash/custody split, 1-cent cost basis preservation, and historical point-in-time holdings."""
    uid = test_user.id
    june, sept = date(2026, 6, 30), date(2026, 9, 30)
    cash = Account(user_id=uid, name="Moomoo Cash", code="1110", type=AccountType.ASSET, currency="SGD")
    broker = Account(user_id=uid, name="Moomoo", code="1300", type=AccountType.ASSET, currency="SGD")
    pnl = Account(user_id=uid, name="Realized P&L", code="4200", type=AccountType.INCOME, currency="SGD")
    eq = Account(user_id=uid, name="Opening Equity", code="3199", type=AccountType.EQUITY, currency="SGD")
    db.add_all([cash, broker, pnl, eq])
    await db.flush()
    await post_lines(
        db,
        uid,
        date(2026, 6, 1),
        "Fund brokerage cash",
        [(cash, Direction.DEBIT, "100.00", "SGD", None), (eq, Direction.CREDIT, "100.00", "SGD", None)],
    )
    await InvestmentAccountingService().post_buy(
        db,
        user_id=uid,
        order=TradeOrder.create(
            transaction_date=date(2026, 6, 15),
            asset_identifier="VWRA",
            quantity=Decimal("10"),
            unit_price=Decimal("0.00"),
            currency="SGD",
            fees=Decimal("0.01"),
        ),
        accounts=TradeAccounts(cash=cash.id, investment=broker.id, realized_pnl=pnl.id),
    )
    db.add_all(
        [
            AtomicPosition(
                user_id=uid,
                snapshot_date=june,
                asset_identifier="VWRA",
                broker="Moomoo",
                quantity=Decimal("10"),
                market_value=Decimal("2000.00"),
                currency="SGD",
                dedup_hash=f"vwra_june_{uuid4().hex[:8]}",
                source_documents={},
            ),
            AtomicPosition(
                user_id=uid,
                snapshot_date=sept,
                asset_identifier="VWRA",
                broker="Moomoo",
                quantity=Decimal("10"),
                market_value=Decimal("2100.00"),
                currency="SGD",
                dedup_hash=f"vwra_sept_{uuid4().hex[:8]}",
                source_documents={},
            ),
        ]
    )
    await db.flush()
    await PositionService().reconcile_positions(db, uid)
    pos = (await db.execute(select(ManagedPosition).where(ManagedPosition.user_id == uid))).scalar_one()
    assert (pos.quantity, pos.cost_basis) == (Decimal("10"), Decimal("0.01"))

    holdings_service = PortfolioService()
    june_h = (await holdings_service.get_holdings(db, uid, as_of_date=june, base_currency="SGD"))[0]
    sept_h = (await holdings_service.get_holdings(db, uid, as_of_date=sept, base_currency="SGD"))[0]
    assert (june_h.market_value, sept_h.market_value) == (Decimal("2000.00"), Decimal("2100.00"))
    bs_june = await generate_balance_sheet(db, uid, as_of_date=june, currency="SGD")
    bs_sept = await generate_balance_sheet(db, uid, as_of_date=sept, currency="SGD")
    assert (bs_june["is_balanced"], bs_sept["is_balanced"]) == (True, True)
    assert bs_sept["total_assets"] - bs_june["total_assets"] == Decimal("100.00")


@pytest.mark.no_ledger_journey(reason="Parser arithmetic and correction lookup")
async def test_s4_s5_noncontiguous_splicing_brokerage_arithmetic_and_correction_prior(
    db: AsyncSession, test_user
) -> None:
    """S4/S5/Phase3: ascending non-contiguous page splicing, brokerage NAV arithmetic, and DB prior lookup."""
    uid = test_user.id
    base_rows = [{"date": "2026-01-01", "description": f"p{p}", "amount": "1.00", "page": p} for p in (1, 2, 3, 4, 5)]
    repl_rows = [
        {"date": "2026-01-02", "description": "p2-fixed", "amount": "2.00", "page": 2},
        {"date": "2026-01-05", "description": "p5-fixed", "amount": "5.00", "page": 5},
    ]
    spliced_payload, spliced_pages = splice_targeted_page_rows(
        {"transactions": base_rows},
        (1, 2, 3, 4, 5),
        targeted_payload={"transactions": repl_rows},
        targeted_pages=(5, 2),
    )
    assert [r["description"] for r in spliced_payload["transactions"]] == ["p1", "p2-fixed", "p3", "p4", "p5-fixed"]
    assert spliced_pages == (1, 2, 3, 4, 5)

    bad_ok, reasons, _ = check_brokerage_positions(
        [{"symbol": "AAPL", "quantity": "10", "unit_price": "50.00", "market_value": "999.00", "currency": "USD"}],
        {"total_nav": "500.00"},
        {"total_nav": "500.00"},
        total_pages=1,
        fallback_pages=(1,),
    )
    assert bad_ok is False and reasons

    good_ok, _, _ = check_brokerage_positions(
        [{"symbol": "AAPL", "quantity": "10", "unit_price": "50.00", "market_value": "500.00", "currency": "USD"}],
        {"total_nav": "500.00"},
        {"total_nav": "500.00"},
        total_pages=1,
        fallback_pages=(1,),
    )
    assert good_ok is True

    txn_prev = await AtomicTransactionFactory.create_async(
        db, user_id=uid, description="GRAB* SINGAPORE", direction="OUT", amount=Decimal("18.50")
    )
    await db.flush()
    db.add(
        CorrectionLog(
            user_id=uid,
            transaction_id=txn_prev.id,
            original_category="OTHER_EXPENSE",
            corrected_category="TRANSPORT",
            transaction_description="GRAB* SINGAPORE",
            created_at=datetime(2026, 2, 1, 9, 0, tzinfo=UTC),
        )
    )
    await db.flush()
    priors = await lookup_exact_correction_priors(db, user_id=uid, rows=[("grab*  singapore", "OUT")])
    assert priors[("grab* singapore", "OUT")].category == "TRANSPORT"


async def test_3198_gap_non_hiding_and_three_statement_articulation(db: AsyncSession, test_user) -> None:
    """Phase 1/Phase 4: 3198 gap routes to opening_stock_adjustment + BLOCKED readiness, and articulation fails closed."""
    uid = test_user.id
    bank = await AccountFactory.create_async(db, user_id=uid, name="OCBC Cash", code="1110", type=AccountType.ASSET)
    eq_3198 = await get_or_create_unexplained_gap_equity_account(db, uid, "SGD")
    await db.flush()

    await initialize_opening_positions(
        db,
        uid,
        entry_date=date(2026, 3, 1),
        balances={bank.id: Decimal("1000.00")},
        currency="SGD",
        base_currency="SGD",
    )
    await submit_system_journal_entry(
        db,
        user_id=uid,
        entry_date=date(2026, 3, 1),
        memo="3198 gap plug on period start_date",
        lines_data=[
            {
                "account_id": bank.id,
                "direction": Direction.DEBIT,
                "amount": Decimal("500.00"),
                "currency": "SGD",
                "event_type": account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE,
                "tags": {"gap_start": "2026-01-31", "gap_end": "2026-03-01"},
            },
            {
                "account_id": eq_3198.id,
                "direction": Direction.CREDIT,
                "amount": Decimal("500.00"),
                "currency": "SGD",
                "event_type": account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE,
                "tags": {"gap_start": "2026-01-31", "gap_end": "2026-03-01"},
            },
        ],
        base_currency="SGD",
        operation="seam-gap-plug",
    )
    await db.flush()

    cf = await generate_cash_flow(db, uid, start_date=date(2026, 3, 1), end_date=date(2026, 3, 31), currency="SGD")
    assert cf["summary"]["beginning_cash"] == Decimal("1000.00")
    assert cf["cash_bridge"]["opening_stock_adjustment"] == Decimal("500.00")
    assert cf["summary"]["ending_cash"] == Decimal("1500.00")

    readiness = await PackageAssembler().evaluate_readiness(
        db,
        user_id=uid,
        framework_id=PersonalReportingFrameworkId.US_GAAP_LIKE,
        start_date=date(2026, 3, 1),
        end_date=date(2026, 3, 31),
        as_of_date=date(2026, 3, 31),
        currency="SGD",
    )
    assert readiness.state.value == "blocked"
    assert any(b.code == "statement_continuity_gap" for b in readiness.blockers)

    broken = verify_three_statement_articulation(
        balance_sheet_is_balanced=True,
        balance_sheet_equation_delta=Decimal("0.00"),
        balance_sheet_net_income=Decimal("100.00"),
        cumulative_ledger_net_income=Decimal("100.00"),
        income_statement_net_income=Decimal("50.00"),
        period_ledger_net_income=Decimal("100.00"),
        income_statement_line_count=1,
        cash_flow_beginning_cash=Decimal("0.00"),
        cash_flow_ending_cash=Decimal("1500.00"),
        cash_flow_net_cash_flow=Decimal("0.00"),
        cash_flow_opening_adjustment=Decimal("1500.00"),
        balance_sheet_cash_total=Decimal("1400.00"),
    )
    codes = {f.code for f in broken.failures}
    assert "statement_net_income_mismatch" in codes
    assert "cash_flow_balance_sheet_mismatch" in codes


async def test_idempotent_replay_and_post_delete_exact_zero_residue(db: AsyncSession, test_user) -> None:
    """Layer 2: Statement approval + retire_statement returns BS, IS, CF, and journals to exact 0.00."""
    uid = test_user.id
    stmt, bank = await create_statement_with_bank(db, uid, "seam_zero_residue", closing="350.00", confidence=95)
    salary_acc = await AccountFactory.create_async(db, user_id=uid, name="Salary", code="4100", type=AccountType.INCOME)
    await db.flush()
    txn = await add_txn(
        db, stmt, txn_date=date(2026, 4, 5), description="ACME PAYROLL", amount=Decimal("250.00"), direction="IN"
    )
    je = await create_journal_entry(
        db=db,
        user_id=uid,
        entry_date=date(2026, 4, 5),
        memo="ACME PAYROLL",
        lines_data=[
            {"account_id": bank.id, "direction": "DEBIT", "amount": Decimal("250.00"), "currency": "SGD"},
            {"account_id": salary_acc.id, "direction": "CREDIT", "amount": Decimal("250.00"), "currency": "SGD"},
        ],
        source_type=JournalEntrySourceType.AUTO_PARSED,
        source_id=txn.id,
    )
    await post_journal_entry(db, je.id, uid)
    await db.flush()

    await retire_statement(
        db,
        RetireStatementCommand(statement_id=stmt.id, user_id=uid),
        dependencies=compose_statement_posting_dependencies(),
        base_currency="SGD",
    )
    await db.flush()

    bs = await generate_balance_sheet(db, uid, as_of_date=date(2026, 4, 30), currency="SGD")
    inc = await generate_income_statement(
        db, uid, start_date=date(2026, 4, 1), end_date=date(2026, 4, 30), currency="SGD"
    )
    cf = await generate_cash_flow(db, uid, start_date=date(2026, 4, 1), end_date=date(2026, 4, 30), currency="SGD")
    assert (bs["total_assets"], bs["total_liabilities"], bs["total_equity"], bs["net_income"], bs["is_balanced"]) == (
        Decimal("0.00"),
        Decimal("0.00"),
        Decimal("0.00"),
        Decimal("0.00"),
        True,
    )
    assert (inc["total_income"], inc["total_expenses"], inc["net_income"]) == (
        Decimal("0.00"),
        Decimal("0.00"),
        Decimal("0.00"),
    )
    assert (cf["summary"]["ending_cash"], cf["summary"]["net_cash_flow"]) == (Decimal("0.00"), Decimal("0.00"))
