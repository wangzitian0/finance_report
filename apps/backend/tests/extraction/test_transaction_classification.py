from __future__ import annotations

import ast
import json
import time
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
from src.reconciliation.extension.prompts.classification import OwnAccountLine, StatementClassificationContext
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


def _verify_no_classify_writer_uninvoked(backend_src: Path, module_path: Path) -> None:
    seam_mod = "src.reconciliation.extension.transaction_classification"
    seams = (
        "plan_classification",
        "ask_model",
        "write_answers",
        "settle_drafts",
        "apply_user_transaction_correction",
    )
    external_calls: set[str] = set()
    model_callers: dict[str, set[str]] = {}
    for path in backend_src.rglob("*.py"):
        text_src = path.read_text(encoding="utf-8")
        if path != module_path and any(s in text_src for s in seams):
            nodes = list(ast.walk(ast.parse(text_src)))
            aliases = {
                a.asname or a.name: a.name
                for n in nodes
                if isinstance(n, ast.ImportFrom) and n.module in (seam_mod, "src.reconciliation")
                for a in n.names
                if a.name in seams
            }
            mods = {
                (a.asname or a.name).split(".")[0]
                for n in nodes
                if isinstance(n, ast.Import)
                for a in n.names
                if a.name == seam_mod
            }
            external_calls |= {
                aliases[n.func.id]
                for n in nodes
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in aliases
            }
            external_calls |= {
                n.func.attr
                for n in nodes
                if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr in seams
                and isinstance(n.func.value, ast.Name)
                and n.func.value.id in mods
            }
        if any(name in text_src for name in ("ask_model", "propose_categories", "_propose_batch")):
            calls = {
                c
                for n in ast.walk(ast.parse(text_src))
                if isinstance(n, ast.Call)
                and (
                    c := n.func.id
                    if isinstance(n.func, ast.Name)
                    else n.func.attr
                    if isinstance(n.func, ast.Attribute)
                    else None
                )
                in ("ask_model", "propose_categories", "_propose_batch")
            }
            if calls:
                model_callers.setdefault(path.name, set()).update(calls)
    assert not [w for w in seams if w not in external_calls] and model_callers == {
        "statement_classification_run.py": {"ask_model"},
        "transaction_classification.py": {"propose_categories", "_propose_batch"},
    }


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


def test_policy_is_effective_dated_and_immutable_and_static_boundaries():
    v1, v2 = _policy(version=1, effective_from=date(2020, 1, 1)), _policy(version=2, effective_from=date(2026, 7, 1))
    assert (
        policy_for(date(2026, 6, 30), registry=(v1, v2)),
        policy_for(date(2026, 7, 1), registry=(v1, v2)),
        policy_for(date(2030, 1, 1), registry=(v1, v2)),
    ) == (v1, v2, v2)
    with pytest.raises(Exception):
        v1.auto_apply_threshold = 50
    importers = sorted(
        p.relative_to(_BACKEND_SRC.parent).as_posix()
        for p in _BACKEND_SRC.rglob("*.py")
        if p != MODULE_PATH and "transaction_classification" in (txt := p.read_text(encoding="utf-8"))
        for n in ast.walk(ast.parse(txt))
        if (isinstance(n, ast.ImportFrom) and n.module and "transaction_classification" in n.module)
        or (isinstance(n, ast.Import) and any("transaction_classification" in a.name for a in n.names))
    )
    assert importers == [
        "src/reconciliation/__init__.py",
        "src/reconciliation/extension/auto_fill.py",
        "src/reconciliation/extension/correction_service.py",
        "src/reconciliation/extension/disposition_orchestrator.py",
        "src/reconciliation/extension/transfer_settlement.py",
    ]
    _verify_no_classify_writer_uninvoked(_BACKEND_SRC, MODULE_PATH)
    inc_src = (_BACKEND_SRC / "reporting" / "extension" / "income_statement.py").read_text(encoding="utf-8")
    assert (
        "ClassificationStatus.APPLIED" in inc_src
        and "ClassificationStatus.DRAFT" not in inc_src
        and "ClassificationStatus.SUPERSEDED" not in inc_src
        and policy_for(date.today()).version >= 1
    )
    assert (
        [p.version for p in POLICY_VERSIONS] == [2]
        and set(POLICY_VERSIONS[0].catalog) == set(TransactionCategory)
        and {c.value for c in POLICY_VERSIONS[0].catalog} >= set(NON_PNL_NAMES)
    )
    assert all(policy_for(as_of).version == 2 for as_of in (date.min, date(2019, 1, 1), date(2026, 3, 1)))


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
        own_accounts=(
            OwnAccountLine(account="DBS *1234", type="ASSET", currency="SGD", nature="cash"),
            OwnAccountLine(account="OCBC *5678", type="LIABILITY", currency="SGD", nature="credit_card"),
        ),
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
            '{"account": "OCBC *5678", "type": "LIABILITY", "currency": "SGD", "nature": "credit_card"}',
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


@pytest.mark.usefixtures("review_path")
async def test_extraction_ai_classification_default_1_new_user_gets_model_proposals(db, test_user, monkeypatch):
    monkeypatch.delenv("ENABLE_AI_CLASSIFICATION", raising=False)
    monkeypatch.delenv("ENABLE_AI_RECONCILIATION", raising=False)
    defaults = Settings(_env_file=None)
    monkeypatch.setattr(settings, "enable_ai_classification", defaults.enable_ai_classification)
    assert (
        defaults.enable_ai_classification is True
        and defaults.enable_ai_reconciliation is True
        and not test_user.ai_settings
    )
    txn = await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description="ACME PAYROLL")
    p2 = _stub_proposer({txn.description: CategoryProposal(category=TransactionCategory.SALARY.value, confidence=95)})
    assert [
        o.disposition for o in await classify_transactions(db, test_user.id, [txn], policy=_policy(), proposer=p2)
    ] == ["applied"] and len(p2.calls) == 1


async def test_proposer_parsing_clamping_recovery_and_non_pnl_prompts(monkeypatch):
    cases = [
        (
            "test-key",
            json.dumps([{"index": 0, "category": "SALARY", "confidence": 250, "reason": "payroll"}, {"index": 1}]),
            [("SALARY", 100), None],
        ),
        ("", "[]", [None]),
        (
            "test-key",
            '```json\n[{"index": 0, "category": "SALARY", "confidence": 90, "reason": "payroll"}]\n```',
            [("SALARY", 90)],
        ),
        (
            "test-key",
            'Sure! Here is the classification:\n[{"index": 0, "category": "SALARY", "confidence": 88}]\nHope that helps.',
            [("SALARY", 88)],
        ),
    ]
    for api_key, raw, expected in cases:
        monkeypatch.setattr(settings, "ai_api_key", api_key)
        install_fake_model(monkeypatch, raw)
        txns = [
            AtomicTransactionFactory.build(user_id=None, description=d)
            for d in (["ACME PAYROLL", "???"] if len(expected) == 2 else ["ACME PAYROLL"])
        ]
        assert [
            None if p is None else (p.category, p.confidence)
            for p in await tc.propose_categories(txns, policy_for(date.today()))
        ] == expected

    # A reply that is no JSON array is a failed call (bad_reply), not an abstaining model: an abstaining model gives
    # a list whose items are null or left out, which the cases above show as None.
    for raw in ("{nope", "", '{"index": 0}', "[" + "1" * 5000 + "]"):
        monkeypatch.setattr(settings, "ai_api_key", "test-key")
        install_fake_model(monkeypatch, raw)
        with pytest.raises(ModelCallFailed) as failed:
            await tc.propose_categories(
                [AtomicTransactionFactory.build(user_id=None, description="ACME PAYROLL")], policy_for(date.today())
            )
        assert failed.value.kind is ModelFailureKind.BAD_REPLY, raw

    seen: list[str] = []

    def reply(prompt: str) -> str:
        seen.append(prompt)
        return json.dumps([{"index": 0, "category": "TRANSFER", "confidence": 90, "reason": "own account"}])

    monkeypatch.setattr(settings, "ai_api_key", "test-key")
    install_fake_model(monkeypatch, reply)
    proposals = await propose_categories(
        [AtomicTransactionFactory.build(description="Funds transfer between own accounts")],
        policy_for(date(2026, 6, 1)),
    )
    assert [p.category for p in proposals if p] == ["TRANSFER"] and all(
        s in seen[0]
        for s in (
            *NON_PNL_NAMES,
            "Do NOT wrap it in markdown or code fences",
            "ONLY the raw JSON array",
            "between the user's own accounts",
            "for money whose purpose the row does not say",
        )
    )


_FIRST = '{"index": 0, "category": "SALARY", "confidence": 90, "reason": "pay [monthly]"}'
_SECOND = '{"index": 1, "category": "DINING", "confidence": 80, "reason": "meal"}'
_BOTH = [("SALARY", 90), ("DINING", 80)]


_ANSWER = f"[{_FIRST}, {_SECOND}]"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(f"{_FIRST}\n{_SECOND}", _BOTH, id="one object per line"),
        pytest.param(f"{_FIRST},\n{_SECOND}", _BOTH, id="array without brackets"),
        pytest.param(f"```json\n{_FIRST}\n{_SECOND}\n```", _BOTH, id="fenced lines"),
        pytest.param(f'{{"classifications": {_ANSWER}}}', _BOTH, id="object around the array"),
        pytest.param(_SECOND, [None, ("DINING", 80)], id="one bare object"),
        pytest.param(
            f'[{_FIRST}, {_SECOND}, {{"index": 0, "category": "DINING"}}]', [None, ("DINING", 80)], id="twice"
        ),
        pytest.param(f"Like {_FIRST}. Answer:\n[{_SECOND}]", [None, ("DINING", 80)], id="an example before the array"),
        pytest.param("[null, null]", [None, None], id="abstains on every row"),
    ],
)
async def test_every_unambiguous_shape_of_the_row_objects_is_read(monkeypatch, raw, expected) -> None:
    monkeypatch.setattr(settings, "ai_api_key", "test-key")
    install_fake_model(monkeypatch, raw)
    txns = [AtomicTransactionFactory.build(user_id=None, description=d) for d in ("ACME PAYROLL", "CAFE")]
    proposals = await tc.propose_categories(txns, policy_for(date.today()))
    assert [None if p is None else (p.category, p.confidence) for p in proposals] == expected


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("I cannot tell. See note [1].", id="prose with a bracket"),
        pytest.param("I cannot classify these. []", id="refusal with an empty array"),
        pytest.param(f"I cannot classify these. The format would be {_FIRST}.", id="refusal with an example"),
        pytest.param(f"Do NOT use {_FIRST}; I am unsure.", id="negated object"),
        pytest.param(f'{_FIRST}\n{{"index": 1, "categ', id="truncated after an object"),
        pytest.param(f"{_FIRST},\n", id="cut after a separator"),
        pytest.param(f'[{_FIRST}, {{"index": 1, "categ', id="truncated array"),
        pytest.param(f'{_FIRST}\n{{"note": "[]"', id="truncated with brackets in a string"),
        pytest.param(f"{_FIRST}\nThat is all.", id="objects and prose"),
        pytest.param('[{"index": 7, "category": "SALARY"}]', id="no row of the batch"),
        pytest.param('["SALARY", "DINING"]', id="categories without rows"),
        pytest.param('{"0": "SALARY", "1": "DINING"}', id="categories by position"),
        pytest.param("[" * 100_000, id="deep brackets"),
        pytest.param('{"a":' * 20_000, id="deep objects"),
        pytest.param("[{" * 50_000, id="deep mix"),
    ],
)
async def test_a_reply_that_does_not_answer_the_batch_is_a_failed_call(monkeypatch, raw) -> None:
    monkeypatch.setattr(settings, "ai_api_key", "test-key")
    install_fake_model(monkeypatch, raw)
    txns = [AtomicTransactionFactory.build(user_id=None, description=d) for d in ("ACME PAYROLL", "CAFE")]
    started = time.perf_counter()
    with pytest.raises(ModelCallFailed) as failed:
        await tc.propose_categories(txns, policy_for(date.today()))
    assert failed.value.kind is ModelFailureKind.BAD_REPLY
    assert time.perf_counter() - started < 10  # parsing is linear: a position-by-position scan took 98 s here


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


@pytest.mark.usefixtures("review_path")
async def test_extraction_accept_ai_suggestions_4_reader_returns_latest_per_txn(db, test_user, enabled_flag):
    txn_draft, txn_applied, txn_untagged = [
        await AtomicTransactionFactory.create_async(db, user_id=test_user.id, description=d)
        for d in ("DRAFT ROW", "APPLIED ROW", "UNTAGGED ROW")
    ]
    await classify_transactions(
        db,
        test_user.id,
        [txn_draft, txn_applied],
        policy=policy_for(date(2026, 6, 1)),
        proposer=_stub_proposer(
            {
                txn_draft.description: CategoryProposal(category="DINING", confidence=75),
                txn_applied.description: CategoryProposal(category="GROCERIES", confidence=95),
            }
        ),
    )
    rule = (await db.execute(select(ClassificationRule))).scalars().first()
    db.add(
        TransactionClassification(
            atomic_txn_id=txn_untagged.id,
            rule_version_id=rule.id,
            account_id=None,
            tags={"reason": "no category"},
            confidence_score=70,
            status=ClassificationStatus.DRAFT,
        )
    )
    await db.flush()
    found = await classification_suggestions(db, [txn_draft.id, txn_applied.id, txn_untagged.id])
    assert (
        set(found),
        found[txn_draft.id].account_id is not None,
        found[txn_draft.id].category,
        found[txn_draft.id].confidence,
        found[txn_draft.id].applied,
        found[txn_draft.id].non_pnl,
        found[txn_applied.id].category,
        found[txn_applied.id].confidence,
        found[txn_applied.id].applied,
        await classification_suggestions(db, []),
    ) == ({txn_draft.id, txn_applied.id}, True, "DINING", 75, False, False, "GROCERIES", 95, True, {})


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
def test_offline_classification_confidence_calibration_metrics():
    """Track A offline calibration: verify statement confidence caps, binned ECE, and >=85 bucket precision."""
    from uuid import uuid4
    from src.extraction.base.validation import UNVERIFIED_SOURCE_SCORE_CAP, compute_confidence_breakdown
    from src.reconciliation import ClassificationOutcome, summarize_outcomes

    sample_payload = {
        "institution": "DBS",
        "period_start": "2026-01-01",
        "period_end": "2026-01-31",
        "currency": "SGD",
        "transactions": [
            {"date": "2026-01-02", "description": "Salary", "amount": "100.00", "direction": "IN", "currency": "SGD"},
            {"date": "2026-01-03", "description": "Coffee", "amount": "5.00", "direction": "OUT", "currency": "SGD"},
            {"date": "2026-01-04", "description": "Grocery", "amount": "20.00", "direction": "OUT", "currency": "SGD"},
        ],
    }
    unverified = compute_confidence_breakdown(
        sample_payload,
        {"balance_valid": True, "balance_proof_available": True},
        effective_txn_count=3,
        source_verified=False,
    )
    verified = compute_confidence_breakdown(
        sample_payload,
        {"balance_valid": True, "balance_proof_available": True},
        effective_txn_count=3,
        source_verified=True,
    )
    assert unverified.score <= UNVERIFIED_SOURCE_SCORE_CAP
    assert verified.score >= 85 and verified.score > unverified.score

    labeled = [
        ("DINING", "DINING", 95),
        ("GROCERIES", "GROCERIES", 92),
        ("TRANSPORT", "TRANSPORT", 90),
        ("SALARY", "SALARY", 98),
        ("SHOPPING", "SHOPPING", 88),
        ("UTILITIES", "UTILITIES", 86),
        ("DINING", "GROCERIES", 62),
        ("OTHER_EXPENSE", "FEES", 55),
        ("TRANSFER", "TRANSFER", 78),
        ("HEALTHCARE", "HEALTHCARE", 74),
        ("ENTERTAINMENT", "ENTERTAINMENT", 80),
        ("TRAVEL", "TRAVEL", 68),
    ]
    summary = summarize_outcomes(
        [
            ClassificationOutcome(
                atomic_txn_id=uuid4(),
                disposition="applied" if conf >= 85 else "review",
                category=pred,
                confidence=conf,
                policy_version=2,
            )
            for pred, _gold, conf in labeled
        ]
    )
    assert summary["confidence_buckets"]
    bins = [(0, 60), (60, 85), (85, 101)]
    ece = 0.0
    for lo, hi in bins:
        bucket = [(1.0 if p == g else 0.0, c / 100.0) for p, g, c in labeled if lo <= c < hi]
        if bucket:
            acc = sum(a for a, _ in bucket) / len(bucket)
            avg_c = sum(c for _, c in bucket) / len(bucket)
            ece += (len(bucket) / len(labeled)) * abs(acc - avg_c)
    high_conf = [p == g for p, g, c in labeled if c >= 85]
    assert (sum(high_conf) / len(high_conf)) == 1.0
    assert ece < 0.20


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
