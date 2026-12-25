from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from src.audit import JournalEntrySourceType
from src.audit.orm.trace_record import TraceRecordRow
from src.composition import compose_statement_posting_dependencies
from src.config import settings
from src.extraction import BankStatementStatus
from src.reconciliation import ClassificationStatus, apply_suggestion_feedback
from src.reconciliation.extension import transaction_classification as tc
from src.extraction.extension.disposition_policy import (
    current_statement_disposition_policy_snapshot,
    statement_disposition_policy_for_user,
)
from src.extraction.extension.statement_posting import try_auto_approve_high_confidence_statement
from src.reconciliation.extension.transaction_classification import CategoryProposal
from src.reconciliation.orm.classification import TransactionClassification
from src.ledger import (
    PROCESSING_ACCOUNT_CODE,
    Direction,
    rows_to_confirm,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry
from src.reconciliation.orm.reconciliation import ReconciliationMatch, ReconciliationStatus
from tests.api._statement_router_fixtures import (
    add_txn,
    counter_account_names,
    create_statement_with_bank,
    leg_and_entry_for,
)
from tests._support.fake_llm import install_fake_model
from tests.statement_ingestion import classify_statement_rows, classify_transactions

pytestmark = pytest.mark.asyncio


class _Model:
    def __init__(self, answers: dict[str, tuple[str, int] | None], *, fail: bool = False):
        self.answers, self.fail, self.calls = answers, fail, 0

    def reply(self, prompt: str) -> str:
        self.calls += 1
        if self.fail:
            raise RuntimeError("provider down")
        rows = [json.loads(line) for line in prompt.splitlines() if line.startswith('{"index"')]
        items = [
            {"index": row["index"]}
            if self.answers[row["description"]] is None
            else {
                "index": row["index"],
                "category": self.answers[row["description"]][0],
                "confidence": self.answers[row["description"]][1],
                "reason": "test",
            }
            for row in rows
        ]
        return json.dumps(items)


@pytest.fixture(autouse=True)
def _automatic_path(monkeypatch):
    monkeypatch.setattr(settings, "enable_ai_classification", True)
    monkeypatch.setattr(settings, "auto_accept_ai_suggestions", True)
    monkeypatch.setattr(settings, "ai_api_key", "test-key")


async def _to_confirm(db, user_id) -> list[str]:
    return sorted(row.description for row in await rows_to_confirm(db, user_id))


async def _install_and_classify(db, monkeypatch, statement, answers, *, fail: bool = False):
    model = _Model(answers, fail=fail)
    install_fake_model(monkeypatch, model.reply)
    await classify_statement_rows(db, statement)
    await db.commit()
    return model


@pytest.mark.old_path
async def test_one_approval_posts_every_row_of_the_statement(client: AsyncClient, db, test_user, monkeypatch):
    statement, bank = await create_statement_with_bank(db, test_user.id, "auto_all", closing="550.00", confidence=70)
    txns = [
        await add_txn(db, statement, txn_date=date(2025, 1, d), description=desc, amount=Decimal(amt), direction=dir_)
        for d, desc, amt, dir_ in (
            (2, "Interest", "20.00", "IN"),
            (3, "PayNow from a friend", "450.00", "IN"),
            (4, "Lunch", "15.00", "OUT"),
            (5, "Opaque", "5.00", "OUT"),
        )
    ]
    await _install_and_classify(
        db,
        monkeypatch,
        statement,
        {
            "Interest": ("INTEREST", 92),
            "PayNow from a friend": ("OTHER_INCOME", 70),
            "Lunch": ("DINING", 66),
            "Opaque": ("DINING", 40),
        },
    )

    response = await client.post(f"/statements/{statement.id}/approvals")
    assert response.status_code == 200 and (
        response.json()["status"],
        response.json()["validation_error"],
        response.json()["journal_entries_created"],
    ) == (BankStatementStatus.APPROVED.value, None, 4)
    for txn, expected in zip(
        txns, ({"Income - Interest"}, {"Income - Other"}, {"Expense - Dining"}, {"General Expense (SGD)"}), strict=True
    ):
        assert await counter_account_names(db, txn, bank.id) == expected
    # The model answered 40 of 100, so nobody knows what the row is: the general account holds it, marked.
    assert await _to_confirm(db, test_user.id) == ["Opaque"]
    assert set(
        (await db.execute(select(JournalEntry.source_type).where(JournalEntry.source_id.is_not(None)))).scalars()
    ) == {JournalEntrySourceType.AUTO_PARSED}


@pytest.mark.old_path
@pytest.mark.uc("UC-19")
async def test_an_approval_while_the_model_is_down_books_the_row_and_marks_it(
    client: AsyncClient, db, test_user, monkeypatch
):
    statement, bank = await create_statement_with_bank(db, test_user.id, "auto_outage", closing="85.00", confidence=70)
    lunch = await add_txn(
        db, statement, txn_date=date(2025, 1, 4), description="Lunch", amount=Decimal("15.00"), direction="OUT"
    )
    model = await _install_and_classify(db, monkeypatch, statement, {}, fail=True)

    response = await client.post(f"/statements/{statement.id}/approvals")

    assert (response.status_code, response.json()["journal_entries_created"], model.calls) == (200, 1, 1)
    assert await counter_account_names(db, lunch, bank.id) == {"General Expense (SGD)"}
    assert await _to_confirm(db, test_user.id) == ["Lunch"]


@pytest.mark.old_path
@pytest.mark.uc("UC-19")
@pytest.mark.parametrize("case", ["setting_off", "observe"])
async def test_setting_off_and_observe_mode_do_not_post(client: AsyncClient, db, test_user, monkeypatch, case: str):
    if case == "setting_off":
        test_user.ai_settings = {"auto_accept_ai_suggestions": False}
    elif case == "observe":
        monkeypatch.setattr(settings, "statement_disposition_mode", "observe")
    statement, _ = await create_statement_with_bank(
        db, test_user.id, f"auto_{case}", closing="80.00" if case == "observe" else "85.00", confidence=70
    )
    desc, amt = ("Payment to GrabPay Wallet", Decimal("20.00")) if case == "observe" else ("Lunch", Decimal("15.00"))
    await add_txn(db, statement, txn_date=date(2025, 1, 4), description=desc, amount=amt, direction="OUT")
    await db.commit()
    answers = {"Payment to GrabPay Wallet": ("TRANSFER", 90)} if case == "observe" else {"Lunch": ("DINING", 66)}
    install_fake_model(monkeypatch, _Model(answers).reply)

    assert (err := await client.post(f"/statements/{statement.id}/approvals")).status_code == 409 and (
        await db.execute(select(JournalEntry.id).where(JournalEntry.source_id.is_not(None)))
    ).first() is None
    if case == "setting_off":
        assert err.json()["detail"] == "Economic review required: intent_missing"
    else:
        assert (await db.execute(select(ReconciliationMatch.id))).first() is None and (
            await db.execute(select(Account.id).where(Account.code == PROCESSING_ACCOUNT_CODE))
        ).first() is None


@pytest.mark.uc("UC-19")
async def test_policy_threshold_follows_the_setting(db, test_user, monkeypatch):
    monkeypatch.setattr(settings, "enable_ai_classification", True)
    on = await statement_disposition_policy_for_user(db, test_user.id)
    test_user.ai_settings = {"auto_accept_ai_suggestions": False, "enable_ai_classification": False}
    await db.flush()
    off = await statement_disposition_policy_for_user(db, test_user.id)
    assert (on.authoritative_threshold, off.authoritative_threshold) == (Decimal("0"), Decimal("0.85"))
    assert (
        current_statement_disposition_policy_snapshot(policy=on).live_llm_proposals_enabled,
        current_statement_disposition_policy_snapshot(policy=off).live_llm_proposals_enabled,
    ) == (True, False)


@pytest.mark.old_path
async def test_transfers_loans_and_trades_post_without_a_click(client: AsyncClient, db, test_user, monkeypatch):
    statement, bank = await create_statement_with_bank(
        db, test_user.id, "auto_balance_sheet", closing="330.00", confidence=70
    )
    statement.opening_balance = Decimal("1000.00")
    wallet, loan, trade = [
        await add_txn(db, statement, txn_date=date(2025, 1, d), description=desc, amount=Decimal(amt), direction="OUT")
        for d, desc, amt in (
            (5, "Payment to GrabPay Wallet", "120.00"),
            (6, "Loan repayment", "300.00"),
            (7, "Buy units", "250.00"),
        )
    ]
    await _install_and_classify(
        db,
        monkeypatch,
        statement,
        {
            "Payment to GrabPay Wallet": ("TRANSFER", 90),
            "Loan repayment": ("LOAN_PRINCIPAL", 80),
            "Buy units": ("INVESTMENT_TRADE", 75),
        },
    )

    assert (resp := await client.post(f"/statements/{statement.id}/approvals")).status_code == 200 and (
        resp.json()["status"],
        resp.json()["journal_entries_created"],
    ) == (BankStatementStatus.APPROVED.value, 3)
    assert await counter_account_names(db, loan, bank.id) == {"Loans Payable (SGD)"} and await counter_account_names(
        db, trade, bank.id
    ) == {"Investments (SGD)"}
    leg, entry = await leg_and_entry_for(db, wallet)
    draft = (
        await db.execute(select(TransactionClassification).where(TransactionClassification.atomic_txn_id == wallet.id))
    ).scalar_one()
    processing = (await db.execute(select(Account).where(Account.code == PROCESSING_ACCOUNT_CODE))).scalar_one()
    assert (
        leg.status is ReconciliationStatus.AUTO_ACCEPTED
        and draft.status is ClassificationStatus.APPLIED
        and draft.tags["auto_accepted"] is True
        and "accepted_by_user" not in draft.tags
    )
    assert {(line.account_id, line.direction) for line in entry.lines} == {
        (processing.id, Direction.DEBIT),
        (bank.id, Direction.CREDIT),
    }


@pytest.mark.old_path
async def test_weak_loan_posts_to_suspense_and_never_to_income_or_expense(
    client: AsyncClient, db, test_user, monkeypatch
):
    statement, bank = await create_statement_with_bank(
        db, test_user.id, "auto_weak_loan", closing="70.00", confidence=70
    )
    loan = await add_txn(
        db, statement, txn_date=date(2025, 1, 6), description="Loan repayment", amount=Decimal("30.00"), direction="OUT"
    )
    await _install_and_classify(db, monkeypatch, statement, {"Loan repayment": ("LOAN_PRINCIPAL", 55)})

    assert (resp := await client.post(f"/statements/{statement.id}/approvals")).status_code == 200 and (
        resp.json()["status"],
        resp.json()["journal_entries_created"],
    ) == (BankStatementStatus.APPROVED.value, 1)
    leg, entry = await leg_and_entry_for(db, loan)
    processing = (await db.execute(select(Account).where(Account.code == PROCESSING_ACCOUNT_CODE))).scalar_one()
    assert (leg.status, leg.match_score, leg.score_breakdown["ai_category"]) == (
        ReconciliationStatus.AUTO_ACCEPTED,
        55,
        "LOAN_PRINCIPAL",
    )
    assert {(line.account_id, line.direction) for line in entry.lines} == {
        (processing.id, Direction.DEBIT),
        (bank.id, Direction.CREDIT),
    }
    assert (await db.execute(select(Account.id).where(Account.name.like("General %")))).first() is None and (
        await db.execute(select(Account.id).where(Account.name.like("Loans Payable%")))
    ).first() is None


@pytest.mark.old_path
@pytest.mark.uc("UC-19")
async def test_high_confidence_statement_posts_when_parsed(db, test_user, monkeypatch):
    statement, bank = await create_statement_with_bank(
        db, test_user.id, "auto_parse_time", closing="85.00", confidence=95
    )
    statement.status, statement.balance_validated = BankStatementStatus.APPROVED, True
    lunch = await add_txn(
        db, statement, txn_date=date(2025, 1, 4), description="Lunch", amount=Decimal("15.00"), direction="OUT"
    )
    install_fake_model(monkeypatch, _Model({"Lunch": ("DINING", 66)}).reply)
    await classify_statement_rows(db, statement)

    assert (
        await try_auto_approve_high_confidence_statement(
            db, statement.id, test_user.id, dependencies=compose_statement_posting_dependencies()
        )
        == 1
    )
    await db.refresh(statement)
    assert (
        await counter_account_names(db, lunch, bank.id) == {"Expense - Dining"}
        and statement.status == BankStatementStatus.APPROVED
    )


@pytest.mark.old_path
async def test_a_row_without_an_answer_does_not_keep_the_transfer_out_of_the_books(
    client: AsyncClient, db, test_user, monkeypatch
):
    statement, bank = await create_statement_with_bank(
        db, test_user.id, "auto_leg_then_retry", closing="65.00", confidence=70
    )
    wallet = await add_txn(
        db,
        statement,
        txn_date=date(2025, 1, 5),
        description="Payment to GrabPay Wallet",
        amount=Decimal("20.00"),
        direction="OUT",
    )
    lunch = await add_txn(
        db, statement, txn_date=date(2025, 1, 6), description="Lunch", amount=Decimal("15.00"), direction="OUT"
    )
    await _install_and_classify(
        db, monkeypatch, statement, {"Payment to GrabPay Wallet": ("TRANSFER", 90), "Lunch": None}
    )

    answering = _Model({"Payment to GrabPay Wallet": ("TRANSFER", 90), "Lunch": ("DINING", 66)})
    install_fake_model(monkeypatch, answering.reply)
    response = await client.post(f"/statements/{statement.id}/approvals")
    assert response.status_code == 200 and (response.json()["status"], response.json()["journal_entries_created"]) == (
        BankStatementStatus.APPROVED.value,
        2,
    )
    assert answering.calls == 0 and (await db.execute(select(func.count(ReconciliationMatch.id)))).scalar_one() == 1
    posted = select(JournalEntry.source_id).where(JournalEntry.source_id.is_not(None))
    assert sorted((await db.execute(posted)).scalars().all()) == sorted([wallet.id, lunch.id])
    assert await counter_account_names(db, lunch, bank.id) == {"General Expense (SGD)"}
    assert await _to_confirm(db, test_user.id) == ["Lunch"]


@pytest.mark.old_path
async def test_corrected_suggestion_posts_as_manual_decision(client: AsyncClient, db, test_user, monkeypatch):
    statement, bank = await create_statement_with_bank(
        db, test_user.id, "auto_corrected", closing="85.00", confidence=70
    )
    lunch = await add_txn(
        db, statement, txn_date=date(2025, 1, 4), description="Lunch", amount=Decimal("15.00"), direction="OUT"
    )
    test_user.ai_settings = {"auto_accept_ai_suggestions": False}
    await db.flush()
    await classify_transactions(
        db,
        test_user.id,
        [lunch],
        policy=tc.POLICY_VERSIONS[-1],
        proposer=lambda txns, _p: _async_proposals(
            txns, CategoryProposal(category="DINING", confidence=70, reason="test")
        ),
    )
    await apply_suggestion_feedback(
        db,
        test_user.id,
        (await db.execute(select(TransactionClassification.id))).scalar_one(),
        "edit_accept",
        {"value": "groceries"},
    )
    await db.commit()

    assert (await client.post(f"/statements/{statement.id}/approvals")).status_code == 200
    entry = (await db.execute(select(JournalEntry).where(JournalEntry.source_id == lunch.id))).scalar_one()
    candidate = (
        await db.execute(
            select(TraceRecordRow).where(
                TraceRecordRow.target_id == str(lunch.id), TraceRecordRow.assertion_kind == "economic_intent"
            )
        )
    ).scalar_one()
    assert (
        await counter_account_names(db, lunch, bank.id) == {"Expense - Groceries"}
        and entry.source_type is JournalEntrySourceType.USER_CONFIRMED
        and candidate.provenance == "manual"
    )


async def _async_proposals(txns, proposal):
    return [proposal for _ in txns]


@pytest.mark.old_path
async def test_zero_confidence_and_generic_fallback_are_booked_and_marked(client: AsyncClient, db, test_user) -> None:
    statement, _bank = await create_statement_with_bank(
        db, test_user.id, "zero_conf_block", closing="85.00", confidence=80
    )
    txn_zero = await add_txn(
        db,
        statement,
        txn_date=date(2025, 1, 4),
        description="Zero Conf Coffee",
        amount=Decimal("10.00"),
        direction="OUT",
    )
    txn_gen = await add_txn(
        db, statement, txn_date=date(2025, 1, 5), description="Fallback Item", amount=Decimal("5.00"), direction="OUT"
    )
    expense_acc = Account(user_id=test_user.id, name="Expense - Dining", type="EXPENSE", currency="SGD")
    gen_acc = Account(user_id=test_user.id, name="General Expense (SGD)", type="EXPENSE", currency="SGD")
    rule = tc.ClassificationRule(
        user_id=test_user.id,
        rule_name="llm-category-policy",
        version_number=2,
        effective_date=date(2025, 1, 1),
        rule_type=tc.RuleType.ML_MODEL,
        rule_config={},
        is_active=True,
        created_by=test_user.id,
    )
    db.add_all([expense_acc, gen_acc, rule])
    await db.flush()
    db.add_all(
        [
            TransactionClassification(
                atomic_txn_id=txn_zero.id,
                rule_version_id=rule.id,
                account_id=expense_acc.id,
                confidence_score=0,
                tags={"category": "DINING", "auto_accepted": True},
                status=ClassificationStatus.APPLIED,
            ),
            TransactionClassification(
                atomic_txn_id=txn_gen.id,
                rule_version_id=rule.id,
                account_id=gen_acc.id,
                confidence_score=95,
                tags={"category": "UNCLASSIFIED", "auto_accepted": True},
                status=ClassificationStatus.APPLIED,
            ),
        ]
    )
    await db.commit()

    resp = await client.post(f"/statements/{statement.id}/approvals")
    assert (resp.status_code, resp.json()["journal_entries_created"]) == (200, 2)
    assert await _to_confirm(db, test_user.id) == ["Fallback Item", "Zero Conf Coffee"]


@pytest.mark.old_path
async def test_card_liability_custody_and_investment_trade_anchor(
    client: AsyncClient, db, test_user, monkeypatch
) -> None:
    from src.extraction.orm.statement_summary import StatementSummary
    from src.extraction.base.source_vocabulary import Stage1Status
    from src.ledger import AccountType
    from src.portfolio.base import TradeAccounts, TradeOrder
    from src.portfolio.extension.accounting import InvestmentAccountingService
    from src.portfolio.orm.portfolio import CostBasisMethod
    from src.reconciliation import auto_fill_default_statement_dispositions
    from src.reconciliation.orm.reconciliation import DispositionKind
    from tests.api._statement_router_fixtures import build_statement

    # 1. Credit card statement without account_id resolves LIABILITY (AUTO-CARD) custody in auto_fill.
    card_stmt = build_statement(test_user.id, "card_auto_fill", 90)
    card_stmt.institution = "DBS Visa Credit Card"
    card_stmt.account_last4 = "5678"
    card_stmt.opening_balance = Decimal("-200.00")
    card_stmt.closing_balance = Decimal("-220.00")
    card_stmt.status = BankStatementStatus.PARSED
    card_stmt.stage1_status = Stage1Status.PENDING_REVIEW
    card_stmt.balance_validated = True
    db.add(card_stmt)
    await db.flush()
    await add_txn(
        db, card_stmt, txn_date=date(2025, 3, 5), description="Card Latte", amount=Decimal("20.00"), direction="OUT"
    )
    resolved = await auto_fill_default_statement_dispositions(db, card_stmt, test_user.id)
    assert resolved == 1
    card_acc = await db.scalar(select(Account).where(Account.user_id == test_user.id, Account.code == "AUTO-CARD"))
    assert card_acc is not None and card_acc.type is AccountType.LIABILITY

    # 2. Investment trade statement row anchors posted InvestmentTransaction without duplicate clearing entry.
    broker_cash = Account(user_id=test_user.id, name="Broker Cash", type=AccountType.ASSET, currency="SGD")
    inv_asset = Account(user_id=test_user.id, name="Investments Asset", type=AccountType.ASSET, currency="SGD")
    db.add_all([broker_cash, inv_asset])
    await db.flush()
    trade_res = await InvestmentAccountingService().post_buy(
        db,
        user_id=test_user.id,
        order=TradeOrder.create(
            transaction_date=date(2025, 3, 10),
            asset_identifier="AAPL",
            quantity=Decimal("10"),
            unit_price=Decimal("25.00"),
            currency="SGD",
            fees=Decimal("0.00"),
            cost_basis_method=CostBasisMethod.FIFO.value,
        ),
        accounts=TradeAccounts(cash=broker_cash.id, investment=inv_asset.id),
    )

    trade_stmt, _ = await create_statement_with_bank(
        db, test_user.id, "inv_anchor_stmt", closing="750.00", confidence=85
    )
    trade_stmt.opening_balance = Decimal("1000.00")
    await db.flush()
    trade_txn = await add_txn(
        db,
        trade_stmt,
        txn_date=date(2025, 3, 10),
        description="Buy units",
        amount=Decimal("250.00"),
        direction="OUT",
    )
    await _install_and_classify(db, monkeypatch, trade_stmt, {"Buy units": ("INVESTMENT_TRADE", 85)})

    resp_trade = await client.post(f"/statements/{trade_stmt.id}/approvals")
    assert resp_trade.status_code == 200 and resp_trade.json()["journal_entries_created"] == 0
    assert (
        await db.execute(select(func.count(JournalEntry.id)).where(JournalEntry.source_id == trade_txn.id))
    ).scalar_one() == 0
    clearing_acc = await db.scalar(
        select(Account).where(Account.user_id == test_user.id, Account.name == "Investments (SGD)")
    )
    if clearing_acc is not None:
        from src.ledger.orm.journal import JournalLine

        assert (
            await db.execute(select(func.count(JournalLine.id)).where(JournalLine.account_id == clearing_acc.id))
        ).scalar_one() == 0

    anchor_match = (
        await db.execute(select(ReconciliationMatch).where(ReconciliationMatch.atomic_txn_id == trade_txn.id))
    ).scalar_one()
    assert anchor_match.disposition_kind is DispositionKind.JOURNAL_MATCH
    assert anchor_match.journal_entry_ids == [str(trade_res.journal_entry.id)]
    assert (
        await db.execute(select(StatementSummary.id).where(StatementSummary.id == trade_stmt.id))
    ).scalar_one() == trade_stmt.id
