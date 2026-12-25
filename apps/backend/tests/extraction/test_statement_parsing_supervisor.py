"""The supervisor reaps stale runs and rejects the statements that they leave parsing."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from src.database import create_session_maker_from_db
from src.extraction import BankStatementStatus, RunActorKind, RunHints, RunKind, RunTrigger, claim_run, create_run
from src.extraction.extension._base import PARSE_DEADLINE_CV
from src.extraction.extension.statement_parsing_supervisor import reap_stale_parsing_runs
from src.extraction.extension.statement_runs import DEFAULT_STALE_AFTER
from src.extraction.orm.statement_run import StatementRun
from tests.factories import StatementSummaryFactory


async def _running_statement(db, user, *, file_hash, heartbeat_age):
    statement = StatementSummaryFactory.build(
        user_id=user.id,
        account_id=None,
        file_hash=file_hash,
        institution="DBS",
        status=BankStatementStatus.PARSING,
        confidence_score=None,
        balance_validated=None,
    )
    db.add(statement)
    await db.flush()
    run = await create_run(
        db,
        statement_id=statement.id,
        user_id=user.id,
        kind=RunKind.EXTRACT,
        actor_kind=RunActorKind.SYSTEM,
        trigger=RunTrigger.UPLOAD,
        hints=RunHints(),
    )
    await claim_run(db, run.id)
    await db.execute(
        update(StatementRun).where(StatementRun.id == run.id).values(heartbeat_at=datetime.now(UTC) - heartbeat_age)
    )
    await db.commit()
    return statement


@pytest.mark.parametrize(
    ("file_hash", "age", "stale_after", "expected_count", "expected_status", "msg_sub"),
    [
        (
            "hash",
            DEFAULT_STALE_AFTER + timedelta(minutes=1),
            None,
            1,
            BankStatementStatus.REJECTED,
            "parsing timed out",
        ),
        ("hash-recent", timedelta(seconds=10), None, 0, BankStatementStatus.PARSING, None),
        ("hash-stuck", timedelta(seconds=200), timedelta(seconds=180), 1, BankStatementStatus.REJECTED, "timed out"),
        ("hash-fresh", timedelta(seconds=30), timedelta(seconds=180), 0, BankStatementStatus.PARSING, None),
    ],
)
async def test_reap_stale_parsing_runs_thresholds(
    db, test_user, file_hash, age, stale_after, expected_count, expected_status, msg_sub
):
    statement = await _running_statement(db, test_user, file_hash=file_hash, heartbeat_age=age)
    kw = {"stale_after": stale_after} if stale_after is not None else {}
    count = await reap_stale_parsing_runs(create_session_maker_from_db(db), **kw)
    await db.refresh(statement)
    assert (count, statement.status) == (expected_count, expected_status)
    if msg_sub is not None:
        assert (statement.confidence_score, statement.balance_validated) == (0, False) and msg_sub in (
            statement.validation_error or ""
        ).lower()


async def test_parsing_heartbeat_enforces_max_wall_clock_seconds(db, test_user):
    from src.extraction.base.issue_codes import RunFailureCode, classify_run_failure_code
    from src.extraction.extension.statement_parsing_supervisor import (
        ParseWallClockTimeoutError,
        parsing_heartbeat,
    )

    statement = await _running_statement(db, test_user, file_hash="wall-clock-hash", heartbeat_age=timedelta(seconds=0))
    run = (await db.execute(select(StatementRun).where(StatementRun.statement_id == statement.id))).scalar_one()
    with pytest.raises(ParseWallClockTimeoutError) as exc_info:
        async with parsing_heartbeat(
            run.id,
            create_session_maker_from_db(db),
            interval_seconds=0.01,
            max_wall_clock_seconds=0.04,
        ):
            await asyncio.sleep(5.0)
    assert (
        classify_run_failure_code(error_type=type(exc_info.value).__name__, message=str(exc_info.value))
        is RunFailureCode.PARSE_WALL_CLOCK_TIMEOUT
    )


async def test_parsing_heartbeat_publishes_the_deadline_of_the_parse_and_clears_it(db, test_user):
    """#3477: the extraction loop reads the instant the supervisor cancels the parse; it is not set outside the block."""
    from src.extraction.extension.statement_parsing_supervisor import parsing_heartbeat

    statement = await _running_statement(db, test_user, file_hash="deadline-hash", heartbeat_age=timedelta(seconds=0))
    run = (await db.execute(select(StatementRun).where(StatementRun.statement_id == statement.id))).scalar_one()
    before = time.monotonic()
    async with parsing_heartbeat(
        run.id, create_session_maker_from_db(db), interval_seconds=0.01, max_wall_clock_seconds=120
    ):
        inside = PARSE_DEADLINE_CV.get()
    assert inside is not None and before + 120 <= inside <= time.monotonic() + 120
    assert PARSE_DEADLINE_CV.get() is None


async def _heartbeat_row(db, user, *, status=BankStatementStatus.PARSING, claim=True, heartbeat_age=None):
    from uuid import uuid4

    age = DEFAULT_STALE_AFTER + timedelta(minutes=1) if heartbeat_age is None else heartbeat_age
    statement = StatementSummaryFactory.build(
        id=uuid4(),
        user_id=user.id,
        account_id=None,
        file_hash=f"heartbeat-{uuid4()}",
        institution="DBS",
        status=status,
        confidence_score=None,
        balance_validated=None,
    )
    db.add(statement)
    await db.flush()
    run = await create_run(
        db,
        statement_id=statement.id,
        user_id=user.id,
        kind=RunKind.EXTRACT,
        actor_kind=RunActorKind.SYSTEM,
        trigger=RunTrigger.UPLOAD,
        hints=RunHints(),
    )
    if claim:
        await claim_run(db, run.id)
        await db.execute(
            update(StatementRun).where(StatementRun.id == run.id).values(heartbeat_at=datetime.now(UTC) - age)
        )
    await db.commit()
    return statement, run.id


async def _run_row(maker, run_id) -> StatementRun:
    async with maker() as session:
        return await session.get(StatementRun, run_id, populate_existing=True)


async def _wait_for_beat(maker, run_id, since: datetime, timeout: float = 20.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while (await _run_row(maker, run_id)).heartbeat_at <= since:
        assert asyncio.get_running_loop().time() < deadline, "no heartbeat landed"
        await asyncio.sleep(0.01)


async def test_extraction_2960_5_7_8_heartbeat_interval_protects_live_and_stops(db, test_user):
    from src.extraction.extension.statement_parsing_supervisor import (
        PARSING_HEARTBEAT_INTERVAL_SECONDS,
        parsing_heartbeat,
    )
    from src.extraction.orm.statement_summary import StatementSummary

    assert PARSING_HEARTBEAT_INTERVAL_SECONDS * 3 <= DEFAULT_STALE_AFTER.total_seconds()
    statement, run_id = await _heartbeat_row(db, test_user)
    maker = create_session_maker_from_db(db)
    before = (await _run_row(maker, run_id)).heartbeat_at
    async with maker() as s:
        statement_updated_at = (await s.get(StatementSummary, statement.id, populate_existing=True)).updated_at
    async with parsing_heartbeat(run_id, maker, interval_seconds=0.02):
        await _wait_for_beat(maker, run_id, before)
        count = await reap_stale_parsing_runs(maker)
    after_block = (await _run_row(maker, run_id)).heartbeat_at
    await asyncio.sleep(0.1)
    await db.refresh(statement)
    assert (count, statement.status, statement.updated_at, (await _run_row(maker, run_id)).heartbeat_at) == (
        0,
        BankStatementStatus.PARSING,
        statement_updated_at,
        after_block,
    )


async def test_extraction_2960_6_the_heartbeat_does_not_touch_a_row_that_left_parsing(db, test_user):
    from src.extraction import fail_run
    from src.extraction.extension.statement_parsing_supervisor import parsing_heartbeat
    from src.extraction.extension.statement_runs import StaleRun

    _, failed_run_id = await _heartbeat_row(db, test_user, status=BankStatementStatus.REJECTED)
    await fail_run(db, failed_run_id, error_code="heartbeat_lost", error_message="No heartbeat.")
    await db.commit()
    _, live_run_id = await _heartbeat_row(db, test_user)
    maker = create_session_maker_from_db(db)
    failed_before, live_before = (
        (await _run_row(maker, failed_run_id)).heartbeat_at,
        (await _run_row(maker, live_run_id)).heartbeat_at,
    )
    async with parsing_heartbeat(live_run_id, maker, interval_seconds=0.02):
        await _wait_for_beat(maker, live_run_id, live_before)
    with pytest.raises(StaleRun):
        async with parsing_heartbeat(failed_run_id, maker, interval_seconds=0.02):
            await asyncio.sleep(0.2)
    assert (await _run_row(maker, failed_run_id)).heartbeat_at == failed_before


async def test_extraction_2960_9_the_use_case_beats_while_parse_document_runs(db, test_user, monkeypatch):
    from src.composition import compose_statement_posting_dependencies
    from src.extraction import ParseJob, StatementIngestionUseCase
    from src.extraction.extension import statement_parsing_supervisor as supervisor
    from src.extraction.extension._base import ExtractionError
    from src.extraction.extension.service import ExtractionService

    statement, run_id = await _heartbeat_row(db, test_user, claim=False)
    maker = create_session_maker_from_db(db)
    seen: dict[str, datetime] = {}

    async def slow_parse(*_args, **_kwargs):
        started_at = (await _run_row(maker, run_id)).started_at
        await _wait_for_beat(maker, run_id, started_at)
        seen["during"], seen["started"] = (await _run_row(maker, run_id)).heartbeat_at, started_at
        raise ExtractionError("stop after the heartbeat was observed")

    service = ExtractionService()
    service.parse_documents = slow_parse
    monkeypatch.setattr(supervisor, "PARSING_HEARTBEAT_INTERVAL_SECONDS", 0.02)

    async def no_router(**_kwargs) -> None:
        return None

    use_case = StatementIngestionUseCase(
        session_maker=maker,
        content_loader=lambda _k: asyncio.sleep(0, result=b"content"),
        extraction_service_factory=lambda: service,
        posting_dependencies=compose_statement_posting_dependencies(),
        brokerage_router=no_router,
        trace_emitter_factory=lambda _db: None,
        clock=lambda: 0.0,
        sleep=lambda _d: asyncio.sleep(0),
    )
    await use_case.execute(
        ParseJob(
            statement_id=statement.id,
            run_id=run_id,
            filename="statement.pdf",
            institution="DBS",
            user_id=test_user.id,
            account_id=None,
            file_hash=statement.file_hash,
            storage_key="uploads/statement.pdf",
            request_id="req-2960",
        ),
        content=b"content",
    )
    assert seen["during"] > seen["started"]
