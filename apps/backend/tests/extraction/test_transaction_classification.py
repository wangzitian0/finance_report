from __future__ import annotations

import ast
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from src.config import Settings, settings
from src.ledger import AccountType
from src.ledger.orm.account import Account
from src.llm import ModelCallFailed, ModelFailureKind
from src.reconciliation import ClassificationStatus, RuleType
from src.reconciliation.extension import transaction_classification as tc
from src.reconciliation.extension.prompts.classification import StatementClassificationContext
from src.reconciliation.extension.transaction_classification import (
    POLICY_VERSIONS,
    CategoryProposal,
    TransactionCategory,
    build_classification_prompt,
    classification_suggestions,
    policy_for,
    propose_categories,
)
from src.reconciliation.orm.classification import ClassificationRule, TransactionClassification
from tests._support.fake_llm import install_fake_model
from tests.extraction._statement_run_helpers import (
    _count,
    make_classification_policy as _policy,
    stub_proposer as _stub_proposer,
)
from tests.factories import AtomicTransactionFactory
from tests.statement_ingestion import classify_transactions

_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"
MODULE_PATH = _BACKEND_SRC / "reconciliation" / "extension" / "transaction_classification.py"
NON_PNL_NAMES = ("TRANSFER", "CARD_REPAYMENT", "LOAN_PRINCIPAL", "INVESTMENT_TRADE")


@pytest.fixture
def enabled_flag(monkeypatch):
    monkeypatch.setattr(settings, "enable_ai_classification", True)


def _rule(user_id, *, name: str, category: str) -> ClassificationRule:
    return ClassificationRule(
        user_id=user_id,
        created_by=user_id,
        rule_name=name,
        version_number=1,
        effective_date=date(2020, 1, 1),
        is_active=True,
        rule_type=RuleType.KEYWORD_MATCH,
        rule_config={"keywords": ["coffee"]},
        tag_mappings={"category": category},
    )


async def test_model_never_touches_money(db, test_user, enabled_flag):
    imported = {
        alias.name
        for node in ast.walk(ast.parse(MODULE_PATH.read_text(encoding="utf-8")))
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    assert not ({"amount", "value", "total", "price"} & set(CategoryProposal.model_fields)) and not (
        {"JournalEntry", "JournalLine"} & imported
    )
    txn = await AtomicTransactionFactory.create_async(
        db, user_id=test_user.id, description="ACME PAYROLL", amount=Decimal("1234.56")
    )
    await classify_transactions(
        db,
        test_user.id,
        [txn],
        policy=_policy(),
        proposer=_stub_proposer(
            {txn.description: CategoryProposal(category=TransactionCategory.SALARY.value, confidence=95)}
        ),
    )
    await db.refresh(txn)
    assert txn.amount == Decimal("1234.56") and isinstance(txn.amount, Decimal)


def test_statement_context_and_amount_date_in_prompt():
    txn = AtomicTransactionFactory.build(
        description="PAYNOW TRANSFER TO JANE",
        amount=Decimal("250.00"),
        txn_date=date(2026, 2, 14),
        currency="SGD",
    )
    ctx = StatementClassificationContext(
        institution="DBS",
        currency="SGD",
        account_last4="1234",
        period_start="2026-02-01",
        period_end="2026-02-28",
        custody_account_name="DBS ••1234",
        custody_account_type="ASSET",
        own_accounts=("DBS *1234 (ASSET, SGD)", "OCBC *5678 (LIABILITY, SGD)"),
    )
    prompt = build_classification_prompt(
        [txn],
        policy_for(date(2026, 6, 1)),
        statement_context=ctx,
    )
    assert all(
        token in prompt
        for token in (
            '"date": "2026-02-14"',
            '"amount": "250.00"',
            '"currency": "SGD"',
            '"institution": "DBS"',
            "OCBC *5678",
        )
    )


@pytest.mark.usefixtures("review_path")
async def test_no_keyword_rule_bypass_flag_off_and_idempotent_rerun(db, test_user, monkeypatch):
    monkeypatch.setattr(settings, "enable_ai_classification", True)
    unruled = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description="ACME PAYROLL")
    proposer = _stub_proposer(
        {
            unruled.description: CategoryProposal(category=TransactionCategory.SALARY.value, confidence=95),
            "COFFEE SHOP": CategoryProposal(category=TransactionCategory.DINING.value, confidence=95),
        }
    )
    asked: list[int] = []

    async def counting(transactions, policy_):
        asked.append(len(transactions))
        return await proposer(transactions, policy_)

    first = await classify_transactions(db, test_user.id, [unruled], policy=_policy(), proposer=counting)
    second = await classify_transactions(db, test_user.id, [unruled], policy=_policy(), proposer=counting)
    rows = (
        (
            await db.execute(
                select(TransactionClassification).where(TransactionClassification.atomic_txn_id == unruled.id)
            )
        )
        .scalars()
        .all()
    )
    assert (first[0].disposition, second[0].disposition, asked, len(rows)) == ("applied", "already_classified", [1], 1)

    # Even with a legacy KEYWORD_MATCH rule in DB, LLM bypass never happens when enabled, and flag_off leaves rows without proposals.
    proposer.calls.clear()
    db.add(_rule(test_user.id, name="reviewed-coffee-rule", category="DINING"))
    await db.flush()
    coffee = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description="COFFEE SHOP")
    by_on = {
        o.atomic_txn_id: o
        for o in await classify_transactions(db, test_user.id, [coffee], policy=_policy(), proposer=proposer)
    }
    assert by_on[coffee.id].disposition == "applied" and len(proposer.calls) == 1

    proposer.calls.clear()
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    unmatched = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description="OTHER SHOP")
    by_off = {
        o.atomic_txn_id: o
        for o in await classify_transactions(db, test_user.id, [unmatched], policy=_policy(), proposer=proposer)
    }
    assert (
        by_off[unmatched.id].disposition,
        proposer.calls,
        await _count(db, TransactionClassification),
    ) == ("no_proposal", [], 2)


@pytest.mark.parametrize("category", (*NON_PNL_NAMES, "OTHER_INCOME", "OTHER_EXPENSE"))
@pytest.mark.usefixtures("review_path")
async def test_extraction_non_pnl_and_other_categories_stay_draft(db, test_user, enabled_flag, category):
    txn = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description="MOVEMENT BETWEEN PRODUCTS")
    outcomes = await classify_transactions(
        db,
        test_user.id,
        [txn],
        policy=policy_for(date(2026, 6, 1)),
        proposer=_stub_proposer({txn.description: CategoryProposal(category=category, confidence=99)}),
    )
    rows = list((await db.execute(select(TransactionClassification))).scalars())
    if category in NON_PNL_NAMES:
        names = set((await db.execute(select(Account.name).where(Account.user_id == test_user.id))).scalars())
        assert (
            outcomes[0].disposition,
            outcomes[0].category,
            [(r.status, r.account_id, (r.tags or {}).get("category")) for r in rows],
        ) == ("non_pnl", category, [(ClassificationStatus.DRAFT, None, category)]) and not {
            n for n in names if n.startswith(("Income - ", "Expense - "))
        }
    else:
        assert (outcomes[0].disposition, [r.status for r in rows]) == ("review", [ClassificationStatus.DRAFT])


async def test_extraction_3029_promote_drafts_for_auto_accept(db, test_user):
    from src.reconciliation.extension.transaction_classification import promote_drafts_for_auto_accept
    from src.identity.extension.sql import User

    user = await db.get(User, test_user.id)
    user.auto_accept_ai_suggestions = True
    txn = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description="CAFE LATTE")
    await db.flush()
    await classify_transactions(
        db,
        test_user.id,
        [txn],
        policy=policy_for(date(2026, 6, 1)),
        proposer=_stub_proposer({"CAFE LATTE": CategoryProposal(category="DINING", confidence=75)}),
    )
    # Force one DRAFT row then promote via posting-time helper.
    draft_row = (
        await db.execute(select(TransactionClassification).where(TransactionClassification.atomic_txn_id == txn.id))
    ).scalar_one()
    draft_row.status = ClassificationStatus.DRAFT
    await db.flush()
    await promote_drafts_for_auto_accept(db, test_user.id, [txn])
    await db.refresh(draft_row)
    assert draft_row.status is ClassificationStatus.APPLIED


async def test_align_indexed_items_partial_salvage_prompt_extras_and_bounded_high_escalation(monkeypatch):
    """#2964: Partial batch salvage preserves valid items, optional reference/balance_after inject cleanly, and hard-row escalation uses thinking='high'."""
    from unittest.mock import patch

    aligned = tc._align_indexed_items(
        [
            {"index": 0, "category": "DINING", "confidence": 92},
            {"index": 2, "category": "TRANSPORT", "confidence": 88},
        ],
        4,
    )
    assert aligned == [
        {"index": 0, "category": "DINING", "confidence": 92},
        None,
        {"index": 2, "category": "TRANSPORT", "confidence": 88},
        None,
    ]

    # Duplicate index clears only the collided slot without dropping other rows
    dup_aligned = tc._align_indexed_items(
        [
            {"index": 0, "category": "DINING", "confidence": 90},
            {"index": 0, "category": "GROCERIES", "confidence": 85},
            {"index": 1, "category": "TRANSPORT", "confidence": 91},
        ],
        2,
    )
    assert dup_aligned[0] is None and dup_aligned[1]["category"] == "TRANSPORT"

    # Prompt includes reference/balance_after when present and omits when absent
    plain_txn = AtomicTransactionFactory.build(user_id=None, description="COFFEE")
    rich_txn = AtomicTransactionFactory.build(
        user_id=None, description="WIRE", reference="REF-99", balance_after=Decimal("500.00")
    )
    p_plain = build_classification_prompt([plain_txn], policy_for(date(2026, 6, 1)))
    p_rich = build_classification_prompt([rich_txn], policy_for(date(2026, 6, 1)))
    assert "reference" not in p_plain and "balance_after" not in p_plain
    assert '"reference": "REF-99"' in p_rich and '"balance_after": "500.00"' in p_rich

    # Bounded hard-row escalation calls thinking='high' without temperature or do_sample
    txns = [
        AtomicTransactionFactory.build(user_id=None, description="EASY COFFEE", amount=Decimal("5.00")),
        AtomicTransactionFactory.build(user_id=None, description="AMBIGUOUS TRANSFER", amount=Decimal("2500.00")),
    ]
    recorded_calls: list[tuple[object, object, object, str]] = []

    async def fake_complete(call_site, role, prompt, *, decoding=None, extra_body=None, max_attempts=2, **kwargs):
        recorded_calls.append((decoding.thinking, decoding.temperature, extra_body, prompt))
        if decoding.thinking == "high":
            return json.dumps([{"index": 0, "category": "HOUSING", "confidence": 93, "reason": "rent wire"}])
        return json.dumps(
            [
                {"index": 0, "category": "DINING", "confidence": 95, "reason": "coffee"},
                {"index": 1, "category": "OTHER_EXPENSE", "confidence": 65, "reason": "unclear"},
            ]
        )

    monkeypatch.setattr(settings, "ai_api_key", "test-key")
    with patch("src.llm.extension.agent.complete_text", side_effect=fake_complete):
        proposals = await propose_categories(txns, policy_for(date(2026, 6, 1)), escalate_hard_rows=True)
    assert len(recorded_calls) == 2
    assert recorded_calls[0][:3] == (False, 0.0, {"do_sample": False})
    assert recorded_calls[1][:3] == ("high", None, None)
    assert "AMBIGUOUS TRANSFER" in recorded_calls[1][3] and "EASY COFFEE" not in recorded_calls[1][3]
    assert [p.category for p in proposals if p] == ["DINING", "HOUSING"]


@pytest.mark.no_db
async def test_propose_categories_preserves_usable_pass1_when_pass2_degrades(monkeypatch):
    """Pass-2 high-thinking regressions (direction mismatch or <review_threshold) must not overwrite usable Pass-1 rows."""
    from unittest.mock import patch

    from src.extraction import TransactionDirection

    txns = [
        AtomicTransactionFactory.build(
            user_id=None, direction=TransactionDirection.IN, description="ACME PAYROLL", amount=Decimal("100.00")
        ),
        AtomicTransactionFactory.build(
            user_id=None, direction=TransactionDirection.OUT, description="LUNCH BISTRO", amount=Decimal("12.00")
        ),
        AtomicTransactionFactory.build(
            user_id=None, direction=TransactionDirection.OUT, description="LANDLORD WIRE", amount=Decimal("2000.00")
        ),
        AtomicTransactionFactory.build(
            user_id=None, direction=TransactionDirection.OUT, description="MYSTERY SHOP", amount=Decimal("15.00")
        ),
    ]

    async def fake_complete(call_site, role, prompt, *, decoding=None, extra_body=None, max_attempts=2, **kwargs):
        if decoding.thinking == "high":
            return json.dumps(
                [
                    {"index": 0, "category": "DINING", "confidence": 95, "reason": "wrong direction"},
                    {"index": 1, "category": "DINING", "confidence": 40, "reason": "downgraded confidence"},
                    {"index": 2, "category": "HOUSING", "confidence": 92, "reason": "upgraded rent"},
                    {"index": 3, "category": "SHOPPING", "confidence": 55, "reason": "better guess"},
                ]
            )
        return json.dumps(
            [
                {"index": 0, "category": "SALARY", "confidence": 80, "reason": "payroll"},
                {"index": 1, "category": "DINING", "confidence": 75, "reason": "bistro"},
                {"index": 2, "category": "OTHER_EXPENSE", "confidence": 90, "reason": "wire"},
                {"index": 3, "category": "DINING", "confidence": 40, "reason": "unclear"},
            ]
        )

    monkeypatch.setattr(settings, "ai_api_key", "test-key")
    with patch("src.llm.extension.agent.complete_text", side_effect=fake_complete):
        proposals = await propose_categories(txns, policy_for(date(2026, 6, 1)), escalate_hard_rows=True)

    assert proposals[0] is not None and proposals[0].category == "SALARY" and proposals[0].confidence == 80
    assert proposals[1] is not None and proposals[1].category == "DINING" and proposals[1].confidence == 75
    assert proposals[2] is not None and proposals[2].category == "HOUSING" and proposals[2].confidence == 92
    assert proposals[3] is not None and proposals[3].category == "SHOPPING" and proposals[3].confidence == 55
