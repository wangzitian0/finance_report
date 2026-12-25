"""Approve of a statement whose rows have no model answer (#2994, slice S3 precondition tests)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from src.config import settings
from src.extraction import BankStatementStatus, TransactionDirection
from src.extraction.orm.statement_summary import StatementSummary
from src.reconciliation import ClassificationStatus, RuleType
from src.reconciliation.extension import transaction_classification
from src.extraction.orm.layer2 import AtomicTransaction
from src.reconciliation.orm.classification import ClassificationRule, TransactionClassification
from src.ledger import AccountType
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry
from tests.factories import seed_parsed_statement
from tests.statement_ingestion import classify_statement

ROWS = [
    {
        "description": "Salary Jan",
        "amount": Decimal("2500.00"),
        "direction": TransactionDirection.IN,
        "date": date(2026, 1, 5),
    },
    {
        "description": "Coffee Jan",
        "amount": Decimal("12.50"),
        "direction": TransactionDirection.OUT,
        "date": date(2026, 1, 6),
    },
]


class ForbiddenProposer:
    calls = 0

    async def __call__(self, transactions, _policy):
        self.calls += 1
        raise AssertionError("the model was asked")


@pytest.fixture
def model_off(monkeypatch):
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    proposer = ForbiddenProposer()
    monkeypatch.setattr(transaction_classification, "propose_categories", proposer)
    return proposer


async def _seed(db, user):
    seeded = await seed_parsed_statement(
        db,
        user.id,
        institution="DBS",
        original_filename="precondition.pdf",
        opening_balance=Decimal("1000.00"),
        transactions=ROWS,
    )
    seeded.statement.period_start, seeded.statement.period_end = ROWS[0]["date"], ROWS[-1]["date"]
    await db.commit()
    return seeded


async def _count(db, model) -> int:
    return int(await db.scalar(select(func.count()).select_from(model)) or 0)


@pytest.mark.old_path
async def test_extraction_2994_100_approve_of_rows_without_an_answer_goes_to_economic_review(
    client, db, test_user, model_off
):
    seeded = await _seed(db, test_user)
    resp = await client.post(f"/statements/{seeded.id}/approvals", json={"create_account_if_missing": True})
    refreshed = await db.scalar(
        select(StatementSummary).where(StatementSummary.id == seeded.id).execution_options(populate_existing=True)
    )
    assert resp.status_code == 409 and resp.json()["detail"].startswith("Economic review required:")
    assert (
        model_off.calls,
        await _count(db, JournalEntry),
        await _count(db, TransactionClassification),
        refreshed.status,
    ) == (0, 0, 0, BankStatementStatus.PARSED)


@pytest.mark.old_path
async def test_extraction_2994_100_the_classify_run_posts_user_confirmed_rows_without_a_model_call(
    client, db, test_user, model_off
):
    seeded = await _seed(db, test_user)
    exp = Account(user_id=test_user.id, name="Expense - Reviewed", type=AccountType.EXPENSE, currency="SGD")
    inc = Account(user_id=test_user.id, name="Income - Reviewed", type=AccountType.INCOME, currency="SGD")
    db.add_all([exp, inc])
    await db.flush()
    policy_rule = ClassificationRule(
        user_id=test_user.id,
        created_by=test_user.id,
        version_number=2,
        effective_date=date(2020, 1, 1),
        is_active=False,
        rule_name="llm-category-policy",
        rule_type=RuleType.ML_MODEL,
        rule_config={},
    )
    db.add(policy_rule)
    await db.flush()
    before = await client.post(f"/statements/{seeded.id}/approvals", json={"create_account_if_missing": True})

    txns = (
        (await db.execute(select(AtomicTransaction).where(AtomicTransaction.user_id == test_user.id))).scalars().all()
    )
    for txn in txns:
        is_in = "Salary" in txn.description
        db.add(
            TransactionClassification(
                atomic_txn_id=txn.id,
                rule_version_id=policy_rule.id,
                account_id=inc.id if is_in else exp.id,
                tags={"category": "SALARY" if is_in else "DINING", "accepted_by_user": True},
                confidence_score=99,
                status=ClassificationStatus.APPLIED,
            )
        )
    await db.commit()

    await classify_statement(db, seeded.id)
    after = await client.post(f"/statements/{seeded.id}/approvals", json={"create_account_if_missing": True})
    assert before.status_code == 409 and before.json()["detail"].startswith("Economic review required:")
    assert after.status_code == 200 and (
        after.json()["journal_entries_created"],
        model_off.calls,
        await _count(db, TransactionClassification),
    ) == (len(ROWS), 0, len(ROWS))
