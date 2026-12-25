"""Execute a classify run: put a proven file into the books and ask what its payers are.

The final transaction of an extract run creates the `classify` run (`statement_parsing.py`); the same task claims it
here. While it is active, setting the account answers 409. The file is put into the books first. Then the model is asked what
the payers are, and the books are worked out again. The run stays active until the asking ends. The model call has no
session. A timeout, an error or the reaper fails the run. Then the pictures are looked at (``statement_look_run``).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from enum import StrEnum
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.extraction.extension.ai_settings import classification_enabled
from src.extraction.extension.statement_look_run import look_at_pictures
from src.extraction.extension.statement_posting import StatementPostingDependencies, book_read_statement
from src.extraction.extension.statement_runs import StaleRun, claim_run, fail_run, finish_run
from src.extraction.extension.tenant_statistics import request_tenant_statistics_refresh
from src.llm import ModelFailureKind
from src.observability import get_logger

logger = get_logger(__name__)

#: The longest that a run waits for the answers of the model. It is shorter than the stale threshold of the reaper.
CLASSIFY_DEADLINE_SECONDS = 180.0


class ClassifyFailure(StrEnum):
    TIMED_OUT = "timed_out"  # past the deadline: what is written stays
    FAILED = "failed"  # an error, or every model call failed


#: The run error code and message of the two failures. The message holds no row text.
_FAILURES = {
    ClassifyFailure.TIMED_OUT: ("classification_timeout", "The classification ran past its deadline."),
    ClassifyFailure.FAILED: ("classification_failed", "The classification failed."),
}


async def judge_new_payers(
    session_maker: async_sessionmaker[AsyncSession], user_id: UUID, dependencies: StatementPostingDependencies
) -> tuple[bool, Mapping[str, int]]:
    """Ask what the payers are that nobody judged yet, unless the user turned the AI off, and work the books out again.

    Returns whether the model answered a call, and how many calls failed of each kind.
    """
    async with session_maker() as session:
        may_ask = await classification_enabled(session, user_id)
    if not may_ask:
        return False, {}
    answered, failures = await dependencies.ask_payers(session_maker, user_id)
    if answered:
        async with session_maker() as session:
            await dependencies.rebuild_book(session, user_id)
            await session.commit()
    return answered, failures


async def execute_classify_run(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    run_id: UUID,
    posting_dependencies: StatementPostingDependencies,
) -> None:
    """Claim and execute one classify run.

    This call never raises, except for a cancellation. A run that the worker cannot claim changes nothing.
    """
    try:
        async with session_maker() as session:
            run = await claim_run(session, run_id)
            statement_id, user_id = run.statement_id, run.user_id
            await session.commit()
    except StaleRun:
        logger.warning("statement.classification.claim_stale", run_id=str(run_id))
        return
    except Exception as exc:  # noqa: BLE001 - an error of this code must not leave the run requested for 5 minutes
        logger.warning("statement.classification.claim_failed", run_id=str(run_id), error_type=type(exc).__name__)
        await _fail(session_maker, run_id, ClassifyFailure.FAILED)
        return

    phase_deadline_at = time.monotonic() + CLASSIFY_DEADLINE_SECONDS
    # A file is in the reports at once, as "to confirm". The answers of the model make it more right.
    await _book(session_maker, run_id, statement_id, user_id, posting_dependencies)
    failed: ClassifyFailure | None = None
    summary: dict = {}
    try:
        answered, failures = await asyncio.wait_for(
            judge_new_payers(session_maker, user_id, posting_dependencies), CLASSIFY_DEADLINE_SECONDS
        )
        if failures:
            summary = {"model_failures": dict(failures)}
            # Calls that all fail fail the run. With no model configured it is a model that is off.
            if not answered and set(failures) != {ModelFailureKind.NOT_CONFIGURED.value}:
                failed = ClassifyFailure.FAILED
    except Exception as exc:  # noqa: BLE001 - the books stay as they are, and the run says what happened
        timed_out = isinstance(exc, TimeoutError) and time.monotonic() >= phase_deadline_at
        failed = ClassifyFailure.TIMED_OUT if timed_out else ClassifyFailure.FAILED
        logger.warning("statement.classification.payers_failed", run_id=str(run_id), error_type=type(exc).__name__)
    await _finish(session_maker, run_id, summary, failed)
    await look_at_pictures(session_maker, user_id, posting_dependencies)


async def _finish(
    session_maker: async_sessionmaker[AsyncSession],
    run_id: UUID,
    summary: dict,
    failed: ClassifyFailure | None,
) -> None:
    """Move the run to succeeded, or to failed with the code and the message of `failed`."""
    async with session_maker() as session:
        if failed is None:
            await finish_run(session, run_id, result_summary=summary)
        else:
            code, message = _FAILURES[failed]
            message += _failure_detail(summary)
            await fail_run(session, run_id, error_code=code, error_message=message, result_summary=summary)
        await session.commit()


def _failure_detail(summary: Mapping[str, object]) -> str:
    """Return the sentence of a run in which every model call failed: the kinds and their counts, never row text."""
    kinds = summary.get("model_failures")
    if not isinstance(kinds, Mapping) or not kinds:
        return ""
    return " Every model call failed: " + ", ".join(f"{kind} x{count}" for kind, count in sorted(kinds.items())) + "."


async def _fail(session_maker: async_sessionmaker[AsyncSession], run_id: UUID, outcome: ClassifyFailure) -> None:
    """End the run as failed."""
    code, message = _FAILURES[outcome]
    try:
        async with session_maker() as session:
            await fail_run(session, run_id, error_code=code, error_message=message)
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - a StaleRun means the reaper failed the run; the reaper fails a run that stays active
        logger.warning("statement.classification.fail_not_written", run_id=str(run_id), error_type=type(exc).__name__)


async def _book(
    session_maker: async_sessionmaker[AsyncSession],
    run_id: UUID,
    statement_id: UUID,
    user_id: UUID,
    posting_dependencies: StatementPostingDependencies,
) -> None:
    """Put the file into the books while its run goes on. If that fails with an error, the statement stays PARSED."""
    try:
        async with session_maker() as session:
            await book_read_statement(
                session, statement_id, user_id, dependencies=posting_dependencies, ignore_run_id=run_id
            )
            await session.commit()
            request_tenant_statistics_refresh(session)
    except Exception as exc:  # noqa: BLE001 - the statement stays PARSED, and the next start tries again
        logger.warning("statement.book.failed", statement_id=str(statement_id), error_type=type(exc).__name__)
