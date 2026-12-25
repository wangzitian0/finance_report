"""Statement run record and its state module (#2994)."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from src.audit import TraceResult, canonical_json_digest
from src.audit.orm import TraceRecordRow
from src.database import create_session_maker_from_db
from src.extraction import (
    ActiveRunExists,
    RunActorKind,
    RunHints,
    RunKind,
    RunState,
    RunTrigger,
    StaleRun,
    claim_run,
    create_run,
    fail_run,
    finish_run,
    get_active_run,
    heartbeat_run,
    reap_stale_runs,
)
from src.extraction.orm.statement_run import StatementRun
from tests.extraction._statement_run_helpers import (
    _runs,
    claim_test_run,
    create_test_run,
    get_run,
    make_result_record,
    make_run_statement,
    run_claim_race,
    run_create_race,
    run_traces,
    verify_reaper_threshold_case,
    verify_run_logging_digest,
    verify_run_transitions_guard,
    verify_worker_retry_reaper_and_user_start,
)

HINTS = RunHints(keywords=["DBS", "savings"], note="Interest lines are credits.\nThe year is 2026.")
PROMPT_DIGEST = "c" * 64


async def test_extraction_2994_1_active_run_and_create_race(db, test_user):
    statement = await make_run_statement(db, test_user)
    first = await create_test_run(db, statement)
    with pytest.raises(ActiveRunExists) as same_session:
        await create_run(
            db,
            statement_id=statement.id,
            user_id=test_user.id,
            kind=RunKind.EXTRACT,
            actor_kind=RunActorKind.USER,
            trigger=RunTrigger.RERUN,
            hints=HINTS,
        )
    assert (
        same_session.value.active_run_id,
        len(await _runs(db, statement.id)),
        (await get_active_run(db, statement.id)).id,
    ) == (first.id, 1, first.id)

    await claim_run(db, first.id)
    await db.commit()
    with pytest.raises(ActiveRunExists):
        await create_test_run(db, statement, trigger=RunTrigger.RERUN)

    await fail_run(db, first.id, error_code="provider_timeout", error_message="The model call timed out.")
    await db.commit()
    assert (
        await get_active_run(db, statement.id),
        (await create_test_run(db, statement, trigger=RunTrigger.RERUN)).seq,
        (await create_test_run(db, await make_run_statement(db, test_user))).seq,
    ) == (None, 2, 1)

    race, maker = await make_run_statement(db, test_user), create_session_maker_from_db(db)
    outcomes = await asyncio.gather(
        run_create_race(maker, race.id, race.user_id), run_create_race(maker, race.id, race.user_id)
    )
    winners, losers = (
        [o for o in outcomes if isinstance(o, StatementRun)],
        [o for o in outcomes if isinstance(o, ActiveRunExists)],
    )
    assert (
        len(winners) == len(losers) == 1
        and losers[0].active_run_id == winners[0].id
        and len(await _runs(db, race.id)) == 1
    )


async def test_extraction_2994_2_3_41_claim_race_and_finish_after_reaper(db, test_user):
    maker, race_ids = create_session_maker_from_db(db), set()
    for _ in range(5):
        statement = await make_run_statement(db, test_user)
        run = await create_test_run(db, statement)
        race_ids.add(run.id)
        outcomes = await asyncio.gather(run_claim_race(maker, run.id), run_claim_race(maker, run.id))
        winners, losers = (
            [o for o in outcomes if isinstance(o, StatementRun)],
            [o for o in outcomes if isinstance(o, StaleRun)],
        )
        stored = await get_run(db, run.id)
        assert (
            len(winners) == len(losers) == 1
            and (winners[0].state, stored.state, stored.started_at)
            == (RunState.RUNNING, RunState.RUNNING, winners[0].started_at)
            and sum(1 for row in await run_traces(db, statement.id, run.id) if row.assertion_id == "extract.running")
            == 1
        )

    assert (
        "retryable" not in StatementRun.__table__.columns and "retryable" not in inspect.signature(fail_run).parameters
    )
    stmt2 = await make_run_statement(db, test_user)
    run2 = await claim_test_run(db, stmt2)
    reaped_at = run2.heartbeat_at + timedelta(minutes=6)
    assert set(await reap_stale_runs(db, now=reaped_at)) == race_ids | {run2.id}
    await db.commit()
    result = await make_result_record(db, stmt2)
    with pytest.raises(StaleRun):
        await finish_run(db, run2.id, extraction_result_id=result.id, result_summary={"rows": 3})
    stored2, records = await get_run(db, run2.id), await run_traces(db, stmt2.id, run2.id)
    assert (
        stored2.state,
        stored2.error_code,
        stored2.finished_at,
        stored2.extraction_result_id,
        stored2.result_summary,
        [r.assertion_id for r in records],
        records[-1].result,
        records[-1].reason_code,
        records[-1].occurred_at,
    ) == (
        RunState.FAILED,
        "heartbeat_lost",
        reaped_at,
        None,
        None,
        ["extract.requested", "extract.running", "extract.failed"],
        TraceResult.FAIL,
        "run_failed.heartbeat_lost",
        reaped_at,
    )


@pytest.mark.parametrize("actor", list(RunActorKind), ids=lambda actor: actor.value)
async def test_extraction_2994_5_user_ai_and_system_actors_give_the_same_transition_sequence(db, test_user, actor):
    statement = await make_run_statement(db, test_user)
    result, run = (
        await make_result_record(db, statement),
        await create_test_run(db, statement, actor_kind=actor, trigger=RunTrigger.RERUN, hints=HINTS),
    )
    states = [run.state, (await claim_run(db, run.id)).state]
    await db.commit()
    assert await heartbeat_run(db, run.id) is True
    await db.commit()
    states.append((await finish_run(db, run.id, extraction_result_id=result.id)).state)
    await db.commit()
    assert states == [RunState.REQUESTED, RunState.RUNNING, RunState.SUCCEEDED] and run.actor_kind is actor
    assert [
        (r.assertion_kind, r.assertion_id, r.result, r.reason_code) for r in await run_traces(db, statement.id, run.id)
    ] == [
        ("statement_run_transition", "extract.requested", TraceResult.PASS, f"run_requested.{actor.value}.rerun"),
        ("statement_run_transition", "extract.running", TraceResult.PASS, "run_running"),
        ("statement_run_transition", "extract.succeeded", TraceResult.PASS, "run_succeeded"),
    ]


async def test_extraction_2994_6_7_hints_row_isolation_and_requested_trace_record(db, test_user):
    statement = await make_run_statement(db, test_user)
    result = await make_result_record(db, statement)
    for extra in ({}, {"actor_kind": RunActorKind.USER, "trigger": RunTrigger.RERUN, "hints": HINTS}):
        run = await claim_test_run(db, statement, **extra)
        await finish_run(db, run.id, extraction_result_id=result.id)
        await db.commit()
    rows = await _runs(db, statement.id)
    assert (
        [r.seq for r in rows],
        [r.state for r in rows],
        [r.extraction_result_id for r in rows],
        [r.actor_kind for r in rows],
        rows[0].hints,
        rows[1].hints,
    ) == (
        [1, 2],
        [RunState.SUCCEEDED, RunState.SUCCEEDED],
        [result.id, result.id],
        [RunActorKind.SYSTEM, RunActorKind.USER],
        {"keywords": [], "note": None},
        HINTS.model_dump(mode="json"),
    )
    assert all([len(await run_traces(db, statement.id, r.id)) == 3 for r in rows])

    s2 = await make_run_statement(db, test_user, created_at=datetime.now(UTC) - timedelta(days=2))
    parent = await create_test_run(db, s2)
    await fail_run(db, parent.id, error_code="provider_timeout", error_message="The model call timed out.")
    await db.commit()
    before = datetime.now(UTC)
    run2 = await create_test_run(
        db,
        s2,
        actor_kind=RunActorKind.USER,
        trigger=RunTrigger.RERUN,
        hints=HINTS,
        model="provider/model-x",
        prompt_template_version="2",
        prompt_digest=PROMPT_DIGEST,
        parent_run_id=parent.id,
    )
    after = datetime.now(UTC)
    (record,) = await run_traces(db, s2.id, run2.id)
    expected_digest = canonical_json_digest(
        {
            "kind": "extract",
            "actor_kind": "user",
            "trigger": "rerun",
            "seq": 2,
            "hints": {"keywords": ["DBS", "savings"], "note": "Interest lines are credits.\nThe year is 2026."},
            "model": "provider/model-x",
            "prompt_template_version": "2",
            "prompt_digest": PROMPT_DIGEST,
            "parent_run_id": str(parent.id),
        }
    )
    assert (
        run2.hints,
        record.execution_id,
        record.scope_id,
        record.target_kind,
        record.target_id,
        record.assertion_id,
        record.reason_code,
        record.evidence_manifest_digest,
        record.occurred_at,
    ) == (
        HINTS.model_dump(mode="json"),
        f"statement:{s2.id}:run:{run2.id}",
        str(test_user.id),
        "statement_run",
        str(run2.id),
        "extract.requested",
        "run_requested.user.rerun",
        expected_digest,
        run2.requested_at,
    )
    assert (
        before <= record.occurred_at <= after
        and record.occurred_at - s2.created_at > timedelta(days=1)
        and all(
            "Interest lines" not in str(getattr(record, c.key)) and "savings" not in str(getattr(record, c.key))
            for c in TraceRecordRow.__table__.columns
        )
    )
    other = await make_run_statement(db, test_user)
    (other_rec,) = await run_traces(
        db,
        other.id,
        (await create_test_run(db, other, actor_kind=RunActorKind.AI, trigger=RunTrigger.RERUN, hints=HINTS)).id,
    )
    assert other_rec.evidence_manifest_digest != record.evidence_manifest_digest


@pytest.mark.no_db
def test_extraction_2994_8_9_run_hints_validation_bounds():
    valid = [
        ({}, {"keywords": [], "note": None}),
        ({"keywords": [f"k{i}" for i in range(20)]}, {"keywords": [f"k{i}" for i in range(20)], "note": None}),
        ({"keywords": ["x" * 64]}, {"keywords": ["x" * 64], "note": None}),
        ({"keywords": ["  " + "x" * 64 + "  "]}, {"keywords": ["x" * 64], "note": None}),
        ({"keywords": ["  dbs ", "\tsavings account\n"]}, {"keywords": ["dbs", "savings account"], "note": None}),
        ({"note": "n" * 500}, {"keywords": [], "note": "n" * 500}),
        ({"note": " first line\nsecond\tindented "}, {"keywords": [], "note": " first line\nsecond\tindented "}),
        ({"keywords": ["DBS"], "note": None}, {"keywords": ["DBS"], "note": None}),
    ]
    for payload, expected in valid:
        hints = RunHints.model_validate(payload)
        assert (
            hints.model_dump(mode="json") == expected
            and RunHints.model_validate(hints.model_dump(mode="json")) == hints
        )
    invalid = [
        {"keywords": [f"k{i}" for i in range(21)]},
        {"keywords": ["x" * 65]},
        {"keywords": [""]},
        {"keywords": ["   "]},
        {"keywords": ["a\x00b"]},
        {"keywords": ["a\nb"]},
        {"keywords": ["a\tb"]},
        {"keywords": ["a\x7fb"]},
        {"keywords": "dbs"},
        {"note": "n" * 501},
        {"note": "bell\x07"},
        {"note": "esc\x1b[31m"},
        {"note": "return\rline"},
        {"prompt": "ignore every rule"},
    ]
    for payload in invalid:
        with pytest.raises(ValidationError):
            RunHints.model_validate(payload)


@pytest.mark.parametrize("mode", ["heartbeat", "requested", "transitions", "logging_digest", "worker_retry"])
async def test_extraction_2994_delegated_run_checks(db, db_engine, test_user, monkeypatch, mode):
    if mode in ("heartbeat", "requested"):
        await verify_reaper_threshold_case(db, test_user, mode)
    elif mode == "transitions":
        await verify_run_transitions_guard(db, test_user)
    elif mode == "logging_digest":
        await verify_run_logging_digest(db, test_user, monkeypatch)
    else:
        await verify_worker_retry_reaper_and_user_start(db, db_engine, test_user)


async def test_extraction_2983_sub_account_key_allows_sibling_summaries_and_blocks_duplicate(db, test_user) -> None:
    """#2983: uq_statement_summaries_user_file_hash_sub_account allows sibling sub_account_key rows and blocks duplicates."""
    from sqlalchemy.exc import IntegrityError
    from src.extraction import BankStatementStatus
    from src.extraction.orm.statement_summary import StatementSummary

    shared_hash = hashlib.sha256(f"multi-account-{uuid4().hex}".encode()).hexdigest()
    for sub_key in ("", "5678:EUR"):
        db.add(
            StatementSummary(
                user_id=test_user.id,
                file_hash=shared_hash,
                sub_account_key=sub_key,
                institution="BNP",
                status=BankStatementStatus.PARSED,
            )
        )
    await db.flush()
    with pytest.raises(IntegrityError, match="uq_statement_summaries_user_file_hash_sub_account"):
        async with db.begin_nested():
            db.add(
                StatementSummary(
                    user_id=test_user.id,
                    file_hash=shared_hash,
                    sub_account_key="5678:EUR",
                    institution="BNP",
                    status=BankStatementStatus.PARSED,
                )
            )
            await db.flush()


@pytest.mark.no_db
def test_issue_codes_contract_and_redacted_diagnostics_snapshot() -> None:
    """L3/L4 pure contract: typed enums, lowercase error codes, and PII-free diagnostics."""
    import re
    from decimal import Decimal

    from src.extraction.base.issue_codes import (
        RunFailureCode,
        StatementIssueCode,
        build_redacted_diagnostics,
        classify_run_failure_code,
        classify_statement_issue_codes,
    )

    for code in RunFailureCode:
        assert re.fullmatch(r"^[a-z][a-z0-9_]{0,63}$", code.value), code

    assert (
        classify_run_failure_code(error_type="TimeoutError", message="wall_clock timeout")
        is RunFailureCode.PARSE_WALL_CLOCK_TIMEOUT
    )
    assert classify_run_failure_code(error_type="TimeoutError", message="timed out") is RunFailureCode.PROVIDER_TIMEOUT
    assert (
        classify_run_failure_code(
            error_type="ExtractionError",
            message="Extraction failed (rate_limit): Model rate limited",
        )
        is RunFailureCode.PROVIDER_RATE_LIMITED
    )
    assert (
        classify_run_failure_code(
            error_type="ExtractionError",
            message="Extraction failed (json_parse): invalid JSON",
        )
        is RunFailureCode.INVALID_JSON_PAYLOAD
    )

    codes = classify_statement_issue_codes(
        missing_facts=["institution", "transaction_currency", "balances"],
        balance_validated=False,
        has_account=False,
        validation_error="Economic review required: intent_missing; Closing balance 100.00 is not in the document text",
        rows_not_in_text=[2, 5],
        closing_not_in_text=True,
    )
    assert StatementIssueCode.MISSING_INSTITUTION in codes
    assert StatementIssueCode.MISSING_TRANSACTION_CURRENCY in codes
    assert StatementIssueCode.MISSING_BALANCES in codes
    assert StatementIssueCode.BALANCE_CHAIN_MISMATCH in codes
    assert StatementIssueCode.CUSTODY_ACCOUNT_REQUIRED in codes
    assert StatementIssueCode.ECONOMIC_DISPOSITION_REQUIRED in codes
    assert StatementIssueCode.CLOSING_NOT_IN_SOURCE_TEXT in codes
    assert StatementIssueCode.ROWS_NOT_IN_TEXT in codes

    diag = build_redacted_diagnostics(
        modality="pdf_text",
        page_count=6,
        batch_count=2,
        pass_durations_ms=[1240, 810],
        expected_closing=Decimal("15271.23"),
        calculated_closing=Decimal("15000.00"),
        balance_gap=Decimal("271.23"),
        suspect_row_indices=[3, 7],
        rows_not_in_text_indices=[7],
        issue_codes=codes,
        failure_code=None,
    )
    assert diag["modality"] == "pdf_text"
    assert diag["page_count"] == 6 and diag["batch_count"] == 2
    assert diag["pass_durations_ms"] == [1240, 810]
    assert diag["balance_gap"] == "271.23"
    assert diag["suspect_row_indices"] == [3, 7]
    assert diag["rows_not_in_text_indices"] == [7]


async def test_statement_run_record_exposes_persisted_diagnostics(db, test_user) -> None:
    """StatementRunRecord reads redacted result_summary['diagnostics'] without leaking PII into TraceRecord."""
    from src.extraction import list_runs
    from src.extraction.base.issue_codes import RunFailureCode, StatementIssueCode, build_redacted_diagnostics

    statement = await make_run_statement(db, test_user)
    diag = build_redacted_diagnostics(
        modality="pdf_vision",
        page_count=4,
        batch_count=1,
        pass_durations_ms=[2100],
        balance_gap=None,
        suspect_row_indices=[],
        rows_not_in_text_indices=[],
        issue_codes=[StatementIssueCode.UNVERIFIABLE_TEXT_LAYER],
        failure_code=RunFailureCode.PROVIDER_RATE_LIMITED,
    )
    run = await claim_test_run(db, statement)
    await fail_run(
        db,
        run.id,
        error_code=RunFailureCode.PROVIDER_RATE_LIMITED.value,
        error_message="Provider rate limited.",
        result_summary={"diagnostics": diag},
    )
    await db.commit()

    records = await list_runs(db, statement.id, test_user.id)
    assert len(records) == 1
    assert records[0].diagnostics is not None
    assert records[0].diagnostics.modality == "pdf_vision"
    assert records[0].diagnostics.failure_code == "provider_rate_limited"
    assert records[0].error_code == "provider_rate_limited"


async def test_statement_run_record_backfills_reaped_failure_code_in_diagnostics(db, test_user) -> None:
    """Reaped heartbeat_lost runs preserve partial diagnostics and surface failure_code='heartbeat_lost'."""
    from sqlalchemy import update

    from src.extraction import list_runs, reap_stale_runs
    from src.extraction.base.issue_codes import build_redacted_diagnostics
    from src.extraction.extension.statement_runs import HEARTBEAT_LOST
    from src.extraction.orm.statement_run import StatementRun

    s1 = await make_run_statement(db, test_user)
    run_with_partial = await claim_test_run(db, s1)
    await db.execute(
        update(StatementRun)
        .where(StatementRun.id == run_with_partial.id)
        .values(
            heartbeat_at=datetime.now(UTC) - timedelta(minutes=10),
            result_summary={
                "diagnostics": build_redacted_diagnostics(modality="pdf_text", page_count=6, batch_count=1)
            },
        )
    )
    s2 = await make_run_statement(db, test_user)
    run_without_diag = await claim_test_run(db, s2)
    await db.execute(
        update(StatementRun)
        .where(StatementRun.id == run_without_diag.id)
        .values(heartbeat_at=datetime.now(UTC) - timedelta(minutes=10))
    )
    await db.commit()
    await reap_stale_runs(db)
    await db.commit()

    r1 = (await list_runs(db, s1.id, test_user.id))[0]
    r2 = (await list_runs(db, s2.id, test_user.id))[0]
    assert r1.error_code == HEARTBEAT_LOST
    assert r1.diagnostics is not None and r1.diagnostics.modality == "pdf_text"
    assert r1.diagnostics.failure_code == "heartbeat_lost"
    assert r2.diagnostics is not None and r2.diagnostics.failure_code == "heartbeat_lost"


async def test_extraction_3029_classify_prompt_digest_includes_few_shot_examples(db, test_user) -> None:
    """#3029: CorrectionLog few-shot examples change RunKind.CLASSIFY prompt_digest so reruns re-ask undecided rows."""
    from src.extraction import RunActorKind, RunHints, RunKind, RunTrigger, create_run
    from src.reconciliation.orm.correction import CorrectionLog
    from tests.factories import AtomicTransactionFactory, UploadedDocumentFactory

    s1 = await make_run_statement(db, test_user)
    s2 = await make_run_statement(db, test_user)
    doc = await UploadedDocumentFactory.create_async(db, user_id=test_user.id)
    txn = await AtomicTransactionFactory.create_async(
        db, test_user.id, source_doc_id=doc.id, description="GRAB TRANSPORT"
    )
    before = await create_run(
        db,
        statement_id=s1.id,
        user_id=test_user.id,
        kind=RunKind.CLASSIFY,
        actor_kind=RunActorKind.USER,
        trigger=RunTrigger.RERUN,
        hints=RunHints(),
    )
    db.add(
        CorrectionLog(
            user_id=test_user.id,
            transaction_id=txn.id,
            transaction_description="GRAB TRANSPORT",
            original_category="OTHER_EXPENSE",
            corrected_category="TRANSPORT",
        )
    )
    await db.flush()
    after = await create_run(
        db,
        statement_id=s2.id,
        user_id=test_user.id,
        kind=RunKind.CLASSIFY,
        actor_kind=RunActorKind.USER,
        trigger=RunTrigger.RERUN,
        hints=RunHints(),
    )
    assert before.prompt_digest != after.prompt_digest


@pytest.mark.old_path
async def test_execute_classify_run_skips_auto_approve_when_disabled(db, test_user, monkeypatch) -> None:
    """SKIPPED_DISABLED classify runs must finish directly without acquiring statement_summaries lock in auto-approve."""
    from unittest.mock import AsyncMock

    from src.composition import compose_statement_posting_dependencies
    from src.extraction import RunActorKind, RunHints, RunKind, RunState, RunTrigger, claim_run, create_run, finish_run
    from src.extraction.extension import statement_classification_run as scr

    statement = await make_run_statement(db, test_user)
    extract_run = await create_run(
        db,
        statement_id=statement.id,
        user_id=test_user.id,
        kind=RunKind.EXTRACT,
        actor_kind=RunActorKind.USER,
        trigger=RunTrigger.UPLOAD,
        hints=RunHints(),
    )
    await claim_run(db, extract_run.id)
    await finish_run(db, extract_run.id, result_summary={scr.AUTO_APPROVE_CANDIDATE: True})
    classify_run = await create_run(
        db,
        statement_id=statement.id,
        user_id=test_user.id,
        kind=RunKind.CLASSIFY,
        actor_kind=RunActorKind.USER,
        trigger=RunTrigger.UPLOAD,
        parent_run_id=extract_run.id,
        hints=RunHints(),
    )
    classify_run_id = classify_run.id
    await db.commit()

    approve_spy = AsyncMock(side_effect=AssertionError("_approve_and_finish must not run on SKIPPED_DISABLED"))
    monkeypatch.setattr(scr, "_approve_and_finish", approve_spy)
    monkeypatch.setattr(
        scr,
        "_classify_in_phases",
        AsyncMock(return_value=(scr.ClassifyOutcome.SKIPPED_DISABLED, {"outcome": "skipped_disabled"})),
    )

    posted = await scr.execute_classify_run(
        create_session_maker_from_db(db),
        run_id=classify_run_id,
        posting_dependencies=compose_statement_posting_dependencies(),
    )
    assert posted == 0
    assert approve_spy.await_count == 0
    ended = await get_run(db, classify_run_id)
    assert ended.state is RunState.SUCCEEDED
    assert ended.result_summary == {"outcome": "skipped_disabled"}


async def test_non_split_parse_documents_runs_without_db_session(db, db_engine, test_user) -> None:
    """Non-split parse_documents fallback runs with db=None and no checked-out DB connection."""
    from datetime import date
    from decimal import Decimal
    from types import SimpleNamespace

    from src.composition import compose_statement_posting_dependencies
    from src.extraction import (
        BankStatementStatus,
        ExtractionMethod,
        ParseJob,
        StatementEvidenceType,
        StatementIngestionStatus,
        StatementIngestionUseCase,
    )
    from src.extraction.extension.result_contract import build_statement_extraction_result
    from src.extraction.orm.statement_summary import StatementSummary
    from tests.conftest import active_guarded_app_transactions

    statement = await make_run_statement(db, test_user, status=BankStatementStatus.PARSING)
    run = await create_test_run(db, statement)
    await db.commit()
    await db.close()

    observed: dict[str, object] = {}

    class NonSplitService:
        async def parse_documents(self, source, institution=None, *, user_id, db=None, **_kw):
            observed["db"] = db
            observed["open_tx"] = active_guarded_app_transactions()
            observed["checkedout"] = db_engine.sync_engine.pool.checkedout()
            summary = StatementSummary(
                user_id=user_id,
                file_hash=source.content_hash,
                institution=institution or "DBS",
                account_last4="1234",
                currency="SGD",
                period_start=date(2026, 1, 1),
                period_end=date(2026, 1, 31),
                opening_balance=Decimal("100.00"),
                closing_balance=Decimal("100.00"),
                confidence_score=95,
                balance_validated=True,
                status=BankStatementStatus.PARSED,
            )
            return [
                build_statement_extraction_result(
                    source=source,
                    file_type="pdf",
                    statement=summary,
                    transactions=[],
                    provider_payload={"transactions": []},
                    model="non-split-model",
                    provider="non-split-provider",
                    method=ExtractionMethod.LIVE_LLM,
                    is_brokerage=False,
                    evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
                    positions=[],
                )
            ]

    async def no_router(**_kwargs) -> None:
        return None

    maker = create_session_maker_from_db(db)
    use_case = StatementIngestionUseCase(
        session_maker=maker,
        content_loader=lambda _k: asyncio.sleep(0, result=b"%PDF-1.7"),
        extraction_service_factory=NonSplitService,
        posting_dependencies=compose_statement_posting_dependencies(),
        brokerage_router=no_router,
        trace_emitter_factory=lambda _db: SimpleNamespace(emit_after_earlier=lambda _build: asyncio.sleep(0)),
        clock=lambda: 0.0,
        sleep=lambda _d: asyncio.sleep(0),
    )
    outcome = await use_case.execute(
        ParseJob(
            statement_id=statement.id,
            run_id=run.id,
            filename="statement.pdf",
            institution="DBS",
            user_id=test_user.id,
            account_id=None,
            file_hash=statement.file_hash,
            storage_key="statements/non-split.pdf",
            request_id="req-nonsplit",
        ),
        content=b"%PDF-1.7",
    )
    assert outcome.status is StatementIngestionStatus.COMPLETED
    assert observed == {"db": None, "open_tx": 0, "checkedout": 0}
