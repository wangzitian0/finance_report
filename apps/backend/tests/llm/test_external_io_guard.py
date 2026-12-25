"""The test guard refuses an LLM call while an application transaction is open (#3156, #3153).

The guard raises ``UnexpectedExternalIO``, a ``BaseException``: no ``except Exception`` of product code can turn it into
a fallback. It also records the violation, and the fixture that installs it fails the test at teardown when the test
does not acknowledge it, so a catch of ``BaseException`` does not hide it either.
"""

import asyncio

import pytest
from infra2_sdk.llm import DecodingSpec
from sqlalchemy import text

from src.database import get_session_maker
from src.llm.extension.agent import CallSite, complete_text, iterate_text
from tests._support.guards import (
    UnexpectedExternalIO,
    acknowledge_violations,
    fail_on_unacknowledged_violations,
    record_violation,
)

_GUARD_MESSAGE = "External I/O attempted while an application AsyncSession transaction is open"
_DECODING = DecodingSpec(decoding_version="test.v1", thinking=False, timeout=5.0)


def test_the_guard_error_is_not_an_exception() -> None:
    """`except Exception` does not catch it, as it does not catch `KeyboardInterrupt` or `pytest.fail`."""
    assert issubclass(UnexpectedExternalIO, BaseException) and not issubclass(UnexpectedExternalIO, Exception)


def test_the_teardown_check_fails_a_test_that_went_on_after_a_refusal() -> None:
    fail_on_unacknowledged_violations()  # nothing recorded: no failure
    record_violation("LLM call")
    with pytest.raises(pytest.fail.Exception, match="the test went on"):
        fail_on_unacknowledged_violations()
    fail_on_unacknowledged_violations()  # the failure took the record


async def test_a_model_call_through_the_entry_point_inside_an_open_app_transaction_raises(db_engine, fake_llm) -> None:
    """#3153: the SDK sends through httpx2 and a fake model sends nothing; the guard sits at the entry point."""
    sent = fake_llm("reply")
    async with get_session_maker()() as open_session:
        await open_session.execute(text("SELECT 1"))
        with pytest.raises(UnexpectedExternalIO, match=_GUARD_MESSAGE):
            await complete_text(CallSite.BOOK_PAYERS, "small", "ping", decoding=_DECODING)
        with pytest.raises(UnexpectedExternalIO, match=_GUARD_MESSAGE):
            await anext(iterate_text(CallSite.BOOK_PAYERS, "small", "ping", decoding=_DECODING))
        await open_session.rollback()
    assert sent == [] and len(acknowledge_violations()) == 2
    # The same calls pass once no transaction is open.
    assert await complete_text(CallSite.BOOK_PAYERS, "small", "ping", decoding=_DECODING) == "reply"


async def test_a_broad_catch_of_product_code_does_not_hide_a_violation(db_engine, fake_llm) -> None:
    """A violation that something swallows (`except BaseException`) is still recorded for the teardown of the fixture."""
    fake_llm("reply")
    async with get_session_maker()() as open_session:
        await open_session.execute(text("SELECT 1"))
        try:
            await complete_text(CallSite.BOOK_PAYERS, "small", "ping", decoding=_DECODING)
        except BaseException:  # noqa: BLE001  (this is the swallow that the recording must survive)
            pass
        await open_session.rollback()
    # The teardown of the guard fixture would fail the test here; the test takes the record itself.
    assert len(acknowledge_violations()) == 1


async def test_a_model_call_in_a_child_task_of_the_transaction_owner_is_refused(db_engine, fake_llm) -> None:
    """Review of #3194, round 4: a TaskGroup child of the task that owns the transaction is its owner too."""
    sent = fake_llm("reply")

    async def call() -> str:
        return await complete_text(CallSite.BOOK_PAYERS, "small", "ping", decoding=_DECODING)

    async def two_calls() -> list[str]:
        async with asyncio.TaskGroup() as tasks:
            made = [tasks.create_task(call()) for _ in range(2)]
        return [task.result() for task in made]

    async with get_session_maker()() as open_session:
        await open_session.execute(text("SELECT 1"))
        with pytest.raises(BaseExceptionGroup) as refused:
            await two_calls()
        assert refused.group_contains(UnexpectedExternalIO, match=_GUARD_MESSAGE)
        await open_session.rollback()
    assert sent == [] and len(acknowledge_violations()) >= 1
    # Once no transaction is open, the same calls reach the model.
    assert await two_calls() == ["reply", "reply"]


async def test_a_model_call_in_a_task_that_does_not_descend_from_the_owner_is_not_refused(db_engine, fake_llm) -> None:
    """The guard stays task-scoped: a task that began before the transaction, or is unrelated, is not the owner's."""
    fake_llm("reply")

    async def call() -> str:
        return await complete_text(CallSite.BOOK_PAYERS, "small", "ping", decoding=_DECODING)

    unrelated = asyncio.ensure_future(call())  # created before the transaction opens: its context has no owner
    await asyncio.sleep(0)
    async with get_session_maker()() as open_session:
        await open_session.execute(text("SELECT 1"))
        assert await unrelated == "reply"
        await open_session.rollback()
    assert acknowledge_violations() == []
