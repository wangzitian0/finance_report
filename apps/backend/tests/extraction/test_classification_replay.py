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
from src.llm import ModelCallFailed, ModelFailureKind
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


class _DummySession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def commit(self) -> None:
        return None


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
