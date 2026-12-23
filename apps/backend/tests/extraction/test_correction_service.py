from __future__ import annotations

from uuid import uuid4

import pytest

from src.reconciliation import SuggestionCorrectionError
from src.reconciliation.extension import correction_service
from src.reconciliation.extension.correction_service import get_few_shot_examples, record_correction
from tests.factories import AccountFactory, AtomicTransactionFactory, UserFactory


async def test_record_correction_stores_and_guards(db, test_user):
    txn1 = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description="Grab taxi")
    txn2 = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description="Unknown merchant")
    other_user = await UserFactory.create_async(db)
    other_account = await AccountFactory.create_async(db, user_id=other_user.id, name="Other User Account")
    await db.commit()

    c1 = await record_correction(db, user_id=test_user.id, transaction_id=txn1.id, corrected_category="Transport")
    c2 = await record_correction(db, user_id=test_user.id, transaction_id=txn2.id, corrected_category="Entertainment")
    await db.commit()
    assert (
        c1.original_category,
        c1.corrected_category,
        c1.transaction_description,
        c1.user_id,
        c2.original_category,
        c2.corrected_category,
    ) == (None, "TRANSPORT", "Grab taxi", test_user.id, None, "ENTERTAINMENT")

    with pytest.raises(ValueError, match="not found"):
        await record_correction(db, user_id=test_user.id, transaction_id=uuid4(), corrected_category="Transport")
    with pytest.raises(ValueError, match="Account .* not found"):
        await record_correction(
            db,
            user_id=test_user.id,
            transaction_id=txn1.id,
            corrected_category="Transport",
            corrected_account_id=other_account.id,
        )
    with pytest.raises(SuggestionCorrectionError):
        await record_correction(db, user_id=test_user.id, transaction_id=txn1.id, corrected_category="Food & Dining")


async def test_few_shot_examples_reads_live_db_without_process_cache(db, test_user):
    assert not hasattr(correction_service, "_correction_cache")
    assert not hasattr(correction_service, "invalidate_correction_cache")
    assert not hasattr(correction_service, "clear_all_correction_cache")
    assert await get_few_shot_examples(db, user_id=test_user.id) == []
    txn = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description="Coffee at Starbucks")
    await db.flush()
    await record_correction(db, user_id=test_user.id, transaction_id=txn.id, corrected_category="Dining")
    await db.commit()
    examples = await get_few_shot_examples(db, user_id=test_user.id)
    assert len(examples) == 1 and (
        examples[0]["description"],
        examples[0]["original_category"],
        examples[0]["corrected_category"],
    ) == ("Coffee at Starbucks", "Other", "DINING")

    categories = [
        "DINING",
        "GROCERIES",
        "TRANSPORT",
        "HOUSING",
        "UTILITIES",
        "SHOPPING",
        "HEALTHCARE",
        "ENTERTAINMENT",
        "TRAVEL",
        "EDUCATION",
        "INSURANCE",
        "FEES",
    ]
    for i in range(12):
        t = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description=f"Txn {i}")
        await record_correction(
            db, user_id=test_user.id, transaction_id=t.id, corrected_category=categories[i % len(categories)]
        )
    await db.commit()
    latest = await get_few_shot_examples(db, user_id=test_user.id)
    assert len(latest) == 10 and await get_few_shot_examples(db, user_id=test_user.id) == latest


async def test_few_shot_examples_keeps_distinct_merchants_when_original_category_is_none(db, test_user):
    """#3279: distinct merchants corrected to the same category with original_category=None do not collapse."""
    t1 = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description="Grab Taxi")
    t2 = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description="ComfortDelGro")
    t3 = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description="GRAB   TAXI")
    await db.flush()
    for txn in (t1, t2, t3):
        await record_correction(db, user_id=test_user.id, transaction_id=txn.id, corrected_category="Transport")
    await db.commit()

    examples = await get_few_shot_examples(db, user_id=test_user.id)
    normalized = {" ".join(ex["description"].strip().casefold().split()) for ex in examples}
    assert len(examples) == 2 and normalized == {"grab taxi", "comfortdelgro"}


async def test_few_shot_examples_latest_wins_and_prioritizes_current_descriptions(db, test_user):
    from datetime import UTC, datetime, timedelta

    base_ts = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    grab = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description="GRAB RIDE")
    other = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description="RANDOM CAFE")
    await db.flush()

    from src.reconciliation.orm.correction import CorrectionLog

    old_log = CorrectionLog(
        user_id=test_user.id,
        transaction_id=grab.id,
        original_category="OTHER_EXPENSE",
        corrected_category="DINING",
        transaction_description="GRAB RIDE",
        created_at=base_ts,
    )
    newer_log = CorrectionLog(
        user_id=test_user.id,
        transaction_id=grab.id,
        original_category="DINING",
        corrected_category="TRANSPORT",
        transaction_description="GRAB RIDE",
        created_at=base_ts + timedelta(hours=1),
    )
    other_log = CorrectionLog(
        user_id=test_user.id,
        transaction_id=other.id,
        original_category="OTHER_EXPENSE",
        corrected_category="DINING",
        transaction_description="RANDOM CAFE",
        created_at=base_ts + timedelta(hours=2),
    )
    db.add_all([old_log, newer_log, other_log])
    await db.commit()

    examples = await get_few_shot_examples(
        db, user_id=test_user.id, limit=1, current_descriptions=["GRAB PAYOUT RIDE 1234"]
    )
    assert len(examples) == 1
    assert examples[0]["corrected_category"] == "TRANSPORT"
    assert "GRAB" in examples[0]["description"]


async def test_few_shot_examples_includes_accepted_classification_and_rejected_feedback(db, test_user):
    from datetime import UTC, datetime, timedelta

    from src.reconciliation import ClassificationStatus, RuleType
    from src.reconciliation.extension.prompts.classification import few_shot_examples_block
    from src.reconciliation.orm.ai_feedback import AiFeedback
    from src.reconciliation.orm.classification import ClassificationRule, TransactionClassification

    base_ts = datetime(2026, 6, 2, 10, 0, tzinfo=UTC)
    market_txn = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description="FAIRPRICE FINEST")
    reject_txn = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description="AIA INSURANCE")
    policy_rule = ClassificationRule(
        user_id=test_user.id,
        version_number=1,
        effective_date=market_txn.txn_date,
        rule_name="llm-category-policy",
        rule_type=RuleType.ML_MODEL,
        rule_config={},
        is_active=False,
        created_by=test_user.id,
    )
    db.add(policy_rule)
    await db.flush()

    rejected_cls = TransactionClassification(
        atomic_txn_id=reject_txn.id,
        rule_version_id=policy_rule.id,
        tags={"category": "SHOPPING"},
        confidence_score=40,
        status=ClassificationStatus.SUPERSEDED,
        created_at=base_ts,
    )
    db.add(rejected_cls)
    await db.flush()

    db.add_all(
        [
            TransactionClassification(
                atomic_txn_id=market_txn.id,
                rule_version_id=policy_rule.id,
                tags={"category": "GROCERIES", "accepted_by_user": True},
                confidence_score=92,
                status=ClassificationStatus.APPLIED,
                created_at=base_ts,
            ),
            AiFeedback(
                user_id=test_user.id,
                suggestion_id=rejected_cls.id,
                action="reject",
                created_at=base_ts + timedelta(minutes=5),
            ),
        ]
    )
    await db.commit()

    examples = await get_few_shot_examples(db, user_id=test_user.id)
    by_desc = {ex["description"]: ex for ex in examples}
    assert by_desc["FAIRPRICE FINEST"]["corrected_category"] == "GROCERIES"
    assert by_desc["AIA INSURANCE"]["rejected_category"] == "SHOPPING"

    prompt_text = few_shot_examples_block(examples)
    assert '"corrected_category": "GROCERIES"' in prompt_text
    assert '"rejected_category": "SHOPPING"' in prompt_text


@pytest.mark.usefixtures("review_path")
async def test_cjk_few_shot_matching_exact_prior_zero_llm_and_autofill_fx_transfer_guard(db, test_user):
    """#2964: CJK bigram matches find Chinese merchants, exact priors skip LLM, and non-P&L FX transfers avoid General Expense."""
    from datetime import date
    from decimal import Decimal

    from src.extraction import TransactionDirection
    from src.ledger import AccountType, account_service
    from src.reconciliation import TransactionCategory, plan_classification, policy_for
    from src.reconciliation.extension.auto_fill import auto_fill_default_statement_dispositions
    from src.reconciliation.orm.correction import CorrectionLog
    from tests.factories import StatementSummaryFactory, UploadedDocumentFactory
    from tests.statement_ingestion import classify_transactions

    doc = await UploadedDocumentFactory.create_async(db, user_id=test_user.id)
    prev_out = await AtomicTransactionFactory.create_async(
        db,
        user_id=test_user.id,
        source_doc_id=doc.id,
        description="星巴克咖啡",
        direction=TransactionDirection.OUT,
    )
    db.add(
        CorrectionLog(
            user_id=test_user.id,
            transaction_id=prev_out.id,
            original_category="OTHER_EXPENSE",
            corrected_category="DINING",
            transaction_description="星巴克咖啡",
        )
    )
    await db.flush()

    cjk_examples = await get_few_shot_examples(
        db, user_id=test_user.id, limit=1, current_descriptions=["星巴克外卖下单"]
    )
    assert len(cjk_examples) == 1 and cjk_examples[0]["description"] == "星巴克咖啡"

    # Exact (normalized_description, direction) resolves at 0 LLM calls; opposite direction still calls model
    new_out = await AtomicTransactionFactory.create_async(
        db,
        user_id=test_user.id,
        source_doc_id=doc.id,
        description="  星巴克咖啡 ",
        direction=TransactionDirection.OUT,
    )
    new_in = await AtomicTransactionFactory.create_async(
        db,
        user_id=test_user.id,
        source_doc_id=doc.id,
        description="星巴克咖啡",
        direction=TransactionDirection.IN,
    )
    await db.flush()

    policy = policy_for(date(2026, 6, 1))
    plan = await plan_classification(db, test_user.id, [new_out, new_in], policy)
    assert [t.id for t, _ in plan.prior_answers] == [new_out.id]
    assert [t.id for t in plan.to_propose] == [new_in.id]

    proposer_calls: list[list[str]] = []

    async def fake_proposer(rows, _policy, **_kwargs):
        proposer_calls.append([r.description for r in rows])
        from src.reconciliation import CategoryProposal

        return [
            CategoryProposal(category=TransactionCategory.REFUND.value, confidence=92, reason="refund") for _ in rows
        ]

    outcomes = await classify_transactions(db, test_user.id, [new_out], policy=policy, proposer=fake_proposer)
    assert proposer_calls == []
    assert outcomes[0].disposition in {"applied", "review"} and outcomes[0].category == "DINING"

    # Foreign-currency non-P&L TRANSFER falls back to Processing (1199), not General Expense
    from pathlib import Path
    from src.extraction import BankStatementStatus, DocumentSource
    from src.extraction.extension.service import ExtractionService
    from src.reconciliation.extension import auto_fill as auto_fill_mod
    from tests.reporting._report_fixtures import seed_fx_rates
    from tests.statement_ingestion import parse_and_load_statement_projection

    await seed_fx_rates(db, ("EUR", "SGD", "1.45", date(2026, 6, 5)), commit=False)
    eur_bank = await account_service.get_or_create_named_account(
        db,
        user_id=test_user.id,
        name="EUR Checking",
        account_type=AccountType.ASSET,
        currency="EUR",
        code="AUTO-BANK",
        nature=None,
    )
    _, stmt, txns = await parse_and_load_statement_projection(
        ExtractionService(),
        db=db,
        source=DocumentSource.resolve(
            path=Path("fx-transfer.csv"),
            content=b"Date,Description,Debit Amount,Credit Amount,Currency\n2026-06-05,WISE EUR TOPUP,250.00,,EUR\n",
        ),
        institution="DBS",
        user_id=test_user.id,
        file_type="csv",
        account_id=eur_bank.id,
    )
    stmt.currency = "EUR"
    stmt.period_start = date(2026, 6, 1)
    stmt.period_end = date(2026, 6, 30)
    stmt.opening_balance = Decimal("1000.00")
    stmt.closing_balance = Decimal("750.00")
    stmt.balance_validated = True
    stmt.status = BankStatementStatus.APPROVED
    eur_transfer = txns[0]
    eur_transfer.currency = "EUR"
    eur_transfer.currency_unresolved = False
    await db.flush()
    db.add(
        CorrectionLog(
            user_id=test_user.id,
            transaction_id=eur_transfer.id,
            original_category="OTHER_EXPENSE",
            corrected_category=TransactionCategory.LOAN_PRINCIPAL.value,
            transaction_description="WISE EUR TOPUP",
        )
    )
    await db.flush()
    await classify_transactions(db, test_user.id, [eur_transfer], policy=policy, proposer=fake_proposer)

    orig_disp = auto_fill_mod._balance_sheet_disposition_for

    async def _none_disp(*_a, **_kw):
        return None

    auto_fill_mod._balance_sheet_disposition_for = _none_disp
    try:
        posted_legs = await auto_fill_default_statement_dispositions(db, stmt, test_user.id)
    finally:
        auto_fill_mod._balance_sheet_disposition_for = orig_disp
    assert posted_legs >= 1
    from src.ledger import list_user_accounts

    expense_accounts = await list_user_accounts(db, test_user.id, account_types=(AccountType.EXPENSE,))
    assert not any(acct.name == "General Expense" for acct in expense_accounts)
    asset_accounts = await list_user_accounts(db, test_user.id, account_types=(AccountType.ASSET,))
    assert any(acct.code == "1199" for acct in asset_accounts)
