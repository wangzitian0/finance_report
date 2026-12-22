"""The test guard refuses an LLM call while an application transaction is open (#3156, #3153).

The guard raises ``UnexpectedExternalIO``, a ``BaseException``: no ``except Exception`` of product code can turn it into
a fallback. It also records the violation, and the fixture that installs it fails the test at teardown when the test
does not acknowledge it, so a catch of ``BaseException`` does not hide it either.
"""

from unittest.mock import MagicMock

import pytest
from infra2_sdk.llm import DecodingSpec
from sqlalchemy import text

from src.database import get_session_maker
from src.llm.extension.agent import CallSite, complete_text, iterate_text
from src.llm.extension.semantic_scoring import ai_semantic_score
from tests._support.guards import (
    UnexpectedExternalIO,
    acknowledge_violations,
    fail_on_unacknowledged_violations,
    record_violation,
)

_GUARD_MESSAGE = "External I/O attempted while an application AsyncSession transaction is open"
_DECODING = DecodingSpec(decoding_version="test.v1", thinking=False, timeout=5.0)


async def test_a_model_call_through_the_entry_point_inside_an_open_app_transaction_raises(db_engine, fake_llm) -> None:
    """#3153: the SDK sends through httpx2 and a fake model sends nothing; the guard sits at the entry point."""
    sent = fake_llm("reply")
    async with get_session_maker()() as open_session:
        await open_session.execute(text("SELECT 1"))
        with pytest.raises(UnexpectedExternalIO, match=_GUARD_MESSAGE):
            await complete_text(CallSite.RECONCILIATION_SEMANTIC_SCORE, "small", "ping", decoding=_DECODING)
        with pytest.raises(UnexpectedExternalIO, match=_GUARD_MESSAGE):
            await anext(iterate_text(CallSite.RECONCILIATION_SEMANTIC_SCORE, "small", "ping", decoding=_DECODING))
        await open_session.rollback()
    assert sent == [] and len(acknowledge_violations()) == 2
    # The same calls pass once no transaction is open.
    assert await complete_text(CallSite.RECONCILIATION_SEMANTIC_SCORE, "small", "ping", decoding=_DECODING) == "reply"


async def test_a_broad_catch_of_product_code_does_not_hide_a_violation(db_engine, fake_llm) -> None:
    """A violation that something swallows (`except BaseException`) is still recorded for the teardown of the fixture."""
    fake_llm("reply")
    async with get_session_maker()() as open_session:
        await open_session.execute(text("SELECT 1"))
        try:
            await complete_text(CallSite.RECONCILIATION_SEMANTIC_SCORE, "small", "ping", decoding=_DECODING)
        except BaseException:  # noqa: BLE001  (this is the swallow that the recording must survive)
            pass
        await open_session.rollback()
    # The teardown of the guard fixture would fail the test here; the test takes the record itself.
    assert len(acknowledge_violations()) == 1
