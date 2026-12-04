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
