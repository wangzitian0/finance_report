"""Replay of a recorded model answer to the classification prompt that production sends (#3070, #3153).

Record again with: `LLM_API_KEY=<key> pytest --record-mode=rewrite tests/extraction/test_classification_replay.py`.
"""

import asyncio
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

import src.extraction.extension.statement_classification_run as run_mod
import src.reconciliation as reconciliation
from src.extraction.base.source_vocabulary import TransactionDirection
from src.extraction.base.types import RunHints
from src.extraction.orm.layer2 import AtomicTransaction
from src.ledger import AccountNature, AccountType
from src.llm import ModelCallFailed, ModelFailureKind
from src.reconciliation.extension.prompts.classification import StatementClassificationContext
from src.reconciliation.extension.transaction_classification import (
    CLASSIFICATION_BATCH_SIZE,
    POLICY_VERSIONS,
    RunAsk,
    TransactionCategory,
    _propose_batch,
    build_classification_prompt,
    policy_for,
)

pytestmark = pytest.mark.no_db

ROWS = (
    ("ACME PTE LTD SALARY JAN", TransactionDirection.IN, "4200.00"),
    ("NTUC FAIRPRICE 0412 SINGAPORE", TransactionDirection.OUT, "63.40"),
    ("GRAB* A-5TZ8 RIDE", TransactionDirection.OUT, "14.80"),
    ("TRANSFER TO OWN SAVINGS 8841", TransactionDirection.OUT, "1000.00"),
    ("UNKNOWN MERCHANT 99", TransactionDirection.OUT, "7.00"),
)


def _transactions() -> list[AtomicTransaction]:
    return [
        AtomicTransaction(
            id=UUID(int=index + 1),
            user_id=UUID(int=99),
            txn_date=date(2026, 1, 2),
            amount=Decimal(amount),
            direction=direction,
            description=description,
            currency="SGD",
            dedup_hash=f"{index:064d}",
            source_documents=[],
        )
        for index, (description, direction, amount) in enumerate(ROWS)
    ]


#: The accounts of the synthetic user: name, type and the nature that the user confirmed.
ACCOUNTS = (
    ("DBS Multiplier", AccountType.ASSET, AccountNature.CASH),
    ("Emergency Savings 8841", AccountType.ASSET, AccountNature.CASH),
    ("UOB One Card", AccountType.LIABILITY, AccountNature.CREDIT_CARD),
    ("Old account", AccountType.ASSET, None),
)


async def _context_of_a_classify_run(monkeypatch: pytest.MonkeyPatch) -> StatementClassificationContext:
    """The statement context that the code of a classify run builds; its database reads answer from ``ACCOUNTS``."""
    accounts = [
        SimpleNamespace(id=UUID(int=index + 1), name=name, type=kind, currency="SGD", nature=nature)
        for index, (name, kind, nature) in enumerate(ACCOUNTS)
    ]

    async def account_by_id(_session, _account_id):
        return accounts[0]

    async def own_accounts(_session, **_kwargs):
        return accounts

    class _Session:
        async def execute(self, _query):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))

    monkeypatch.setattr(run_mod, "get_account_by_id", account_by_id)
    monkeypatch.setattr(run_mod, "list_active_custody_accounts", own_accounts)
    statement = SimpleNamespace(
        institution="DBS",
        currency="SGD",
        account_last4="0021",
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
        account_id=accounts[0].id,
    )
    return await run_mod._build_statement_context(_Session(), statement, UUID(int=99))


async def test_the_prompt_of_the_recording_is_the_prompt_that_production_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The newest policy answers for every date; a classify run sends these rows with the user's accounts."""
    context = await _context_of_a_classify_run(monkeypatch)
    prompt = build_classification_prompt(_transactions(), policy_for(date(2026, 6, 1)), statement_context=context)
    assert policy_for(date(2026, 6, 1)) is POLICY_VERSIONS[-1]
    assert all(
        f'"index": {index}, "direction": "{direction.value}", "description": "{description}"' in prompt
        for index, (description, direction, _) in enumerate(ROWS)
    )
    assert '{"account": "UOB One Card", "type": "LIABILITY", "currency": "SGD", "nature": "credit_card"}' in prompt
    assert '{"account": "Old account", "type": "ASSET", "currency": "SGD"}' in prompt


@pytest.mark.vcr
async def test_a_recorded_answer_parses_into_one_proposal_for_each_row(
    vcr_llm, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real answer of the model to the indexed prompt: each row gets a known category and a 0-100 score."""
    context = await _context_of_a_classify_run(monkeypatch)
    proposals = await _propose_batch(_transactions(), POLICY_VERSIONS[-1], statement_context=context)
    assert len(proposals) == len(ROWS) and all(proposal is not None for proposal in proposals)
    known = {category.value for category in TransactionCategory}
    assert all(
        proposal.category in known and 0 <= proposal.confidence <= 100 and bool(proposal.reason.strip())
        for proposal in proposals
    )
    # The recorded answer is fixed, so the categories of the rows are too: this pins the reader of the answer.
    assert [proposal.category for proposal in proposals] == [
        "SALARY",
        "GROCERIES",
        "TRANSPORT",
        "TRANSFER",
        "OTHER_EXPENSE",
    ]


class _DummySession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def commit(self) -> None:
        return None


async def test_classify_run_enforces_parallel_batch_concurrency_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """#3070: statement_classification_run caps concurrent provider calls at CLASSIFICATION_PARALLEL_BATCHES."""
    rows = [object() for _ in range(CLASSIFICATION_BATCH_SIZE * 8)]
    plan = SimpleNamespace(
        rows=rows,
        to_propose=rows,
        policy=POLICY_VERSIONS[-1],
        version=POLICY_VERSIONS[-1].version,
        base_outcomes=lambda: [],
    )
    in_flight = 0
    max_in_flight = 0
    calls = 0

    async def fake_plan(*_args, **_kwargs):
        return None, [plan], (), None

    async def fake_no_op(*_args, **_kwargs) -> None:
        return None

    async def fake_write_batch(_session_maker, _run_id, _plan, batch, _proposals, _progress) -> list:
        return [SimpleNamespace(disposition="fallback", wrote_row=False) for _ in batch]

    async def fake_ask_model(batch, *_args, **_kwargs):
        nonlocal in_flight, max_in_flight, calls
        calls += 1
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.02)
            return [None] * len(batch)
        finally:
            in_flight -= 1

    monkeypatch.setattr(run_mod, "_plan", fake_plan)
    monkeypatch.setattr(run_mod, "_beat", fake_no_op)
    monkeypatch.setattr(run_mod, "_write_batch", fake_write_batch)
    monkeypatch.setattr(reconciliation, "settle_drafts", fake_no_op)
    monkeypatch.setattr(reconciliation, "summarize_outcomes", lambda *_a, **_kw: {})
    monkeypatch.setattr(reconciliation, "ask_model", fake_ask_model)

    async def _covered(_session, _ids):
        return set()

    ask = RunAsk(run_id=uuid4(), statement_id=uuid4(), prompt_digest=None, reask=False, covered_by=_covered)
    outcome, _summary = await run_mod._classify_in_phases(_DummySession, uuid4(), uuid4(), uuid4(), RunHints(), ask)
    assert outcome is not None
    assert calls == 8
    assert 1 < max_in_flight <= reconciliation.CLASSIFICATION_PARALLEL_BATCHES


async def test_classify_run_retries_rate_limit_and_fails_fast_on_bad_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    """Transient RATE_LIMIT retries within deadline; non-rate-limit failures stop immediately without retrying."""
    rows = [object()]
    plan = SimpleNamespace(
        rows=rows,
        to_propose=rows,
        policy=POLICY_VERSIONS[-1],
        version=POLICY_VERSIONS[-1].version,
        base_outcomes=lambda: [],
    )

    async def fake_plan(*_args, **_kwargs):
        return None, [plan], (), None

    async def fake_no_op(*_args, **_kwargs) -> None:
        return None

    async def fake_write_batch(_session_maker, _run_id, _plan, batch, _proposals, _progress) -> list:
        return [SimpleNamespace(disposition="fallback", wrote_row=False) for _ in batch]

    async def _covered(_session, _ids):
        return set()

    monkeypatch.setattr(run_mod, "_RATE_LIMIT_RETRY_BACKOFFS", (0.0, 0.0))
    monkeypatch.setattr(run_mod, "_plan", fake_plan)
    monkeypatch.setattr(run_mod, "_beat", fake_no_op)
    monkeypatch.setattr(run_mod, "_write_batch", fake_write_batch)
    monkeypatch.setattr(reconciliation, "settle_drafts", fake_no_op)
    monkeypatch.setattr(reconciliation, "summarize_outcomes", lambda *_a, **_kw: {})

    rate_calls = 0

    async def flaky_rate_limit(batch, *_args, **_kwargs):
        nonlocal rate_calls
        rate_calls += 1
        if rate_calls == 1:
            raise ModelCallFailed(ModelFailureKind.RATE_LIMIT, "rate limited")
        return [None] * len(batch)

    monkeypatch.setattr(reconciliation, "ask_model", flaky_rate_limit)
    ask = RunAsk(run_id=uuid4(), statement_id=uuid4(), prompt_digest=None, reask=False, covered_by=_covered)
    outcome_ok, summary_ok = await run_mod._classify_in_phases(
        _DummySession, uuid4(), uuid4(), uuid4(), RunHints(), ask
    )
    assert rate_calls == 2
    assert outcome_ok is not run_mod.ClassifyOutcome.FAILED
    assert summary_ok.get("model_failures") is None

    bad_calls = 0

    async def always_bad_reply(_batch, *_args, **_kwargs):
        nonlocal bad_calls
        bad_calls += 1
        raise ModelCallFailed(ModelFailureKind.BAD_REPLY, "bad json")

    monkeypatch.setattr(reconciliation, "ask_model", always_bad_reply)
    outcome_bad, summary_bad = await run_mod._classify_in_phases(
        _DummySession, uuid4(), uuid4(), uuid4(), RunHints(), ask
    )
    assert bad_calls == 1
    assert outcome_bad is run_mod.ClassifyOutcome.FAILED
    assert summary_bad.get("model_failures") == {"bad_reply": 1}
