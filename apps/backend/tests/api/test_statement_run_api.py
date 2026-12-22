"""POST and GET /statements/{id}/runs: run again with hints, and the audit list of attempts."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from src import schemas
from src.database import create_session_maker_from_db
from src.extraction import (
    BankStatementStatus,
    ParseJob,
    RunActorKind,
    RunHints,
    RunKind,
    RunTrigger,
    claim_run,
    create_run,
    fail_run,
    finish_run,
    hints_apply_to_file_type,
    list_runs,
)
from src.extraction.orm.statement_summary import StatementSummary
from src.extraction.extension import statement_pipeline
from src.extraction.extension.prompts.hints import run_prompt_digest
from src.extraction.extension.prompts.statement import PARSING_PROMPT_TEMPLATE_VERSION
from src.extraction.orm.statement_run import StatementRun
from src.main import app
from src.runtime import StorageError
from tests.api._statement_router_fixtures import (
    _compose_mock_ingestion,
    add_statement,
    create_statement_account,
    failing_storage,
    seed_uploaded_document,
)
from tests.factories import UserFactory

RUN_FIELDS = {
    "id",
    "seq",
    "kind",
    "state",
    "actor_kind",
    "trigger",
    "parent_run_id",
    "hints",
    "model",
    "prompt_template_version",
    "prompt_digest",
    "error_code",
    "error_message",
    "requested_at",
    "started_at",
    "finished_at",
    "outcome",
    "diagnostics",
}


def _capture_dispatch(monkeypatch) -> list[ParseJob]:
    jobs: list[ParseJob] = []

    async def capture(*, job, content):
        jobs.append(job)

    monkeypatch.setattr("src.composition.compose_statement_ingestion_use_case", _compose_mock_ingestion(capture))
    return jobs


async def _statement(db, user, *, status=BankStatementStatus.PARSED, name="run.pdf") -> StatementSummary:
    statement = await add_statement(db, user.id, f"hash-{uuid4()}", confidence=70, status=status)
    await seed_uploaded_document(db, statement, file_path=f"statements/{statement.file_hash}", original_filename=name)
    await db.commit()
    return statement


async def _runs(db, statement_id) -> list[StatementRun]:
    rows = await db.execute(
        select(StatementRun)
        .where(StatementRun.statement_id == statement_id)
        .order_by(StatementRun.seq)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars())


async def _failed_first_run(db, user, statement_id):
    first = await create_run(
        db,
        statement_id=statement_id,
        user_id=user.id,
        kind=RunKind.EXTRACT,
        actor_kind=RunActorKind.USER,
        trigger=RunTrigger.UPLOAD,
        hints=RunHints(),
    )
    await fail_run(db, first.id, error_code="extraction_error", error_message="The parse failed.")
    await db.commit()
    return first.id


@pytest.mark.uc("UC-10")
async def test_post_runs_starts_a_rerun_with_hints_and_digest(client, db, monkeypatch, storage_stub, test_user):
    statement = await _statement(db, test_user)
    first_id = await _failed_first_run(db, test_user, statement.id)
    jobs = _capture_dispatch(monkeypatch)
    hints = {"keywords": ["interest", "FX fee"], "note": 'Credits carry a "CR" suffix.\nYear is 2026.'}

    body = (
        response := await client.post(f"/statements/{statement.id}/runs", json={"kind": "extract", "hints": hints})
    ).json()
    assert response.status_code == 202 and set(body) == RUN_FIELDS and body["state"] in ("requested", "running")
    assert (
        body["seq"],
        body["kind"],
        body["actor_kind"],
        body["trigger"],
        body["parent_run_id"],
        body["hints"],
        body["model"],
        body["prompt_template_version"],
        body["prompt_digest"],
    ) == (
        2,
        "extract",
        "user",
        "rerun",
        str(first_id),
        hints,
        None,
        PARSING_PROMPT_TEMPLATE_VERSION,
        run_prompt_digest(PARSING_PROMPT_TEMPLATE_VERSION, None, RunHints(**hints)),
    )
    runs = await _runs(db, statement.id)
    assert ([r.seq for r in runs], str(runs[1].id), runs[1].hints, [j.run_id for j in jobs]) == (
        [1, 2],
        body["id"],
        hints,
        [runs[1].id],
    )
    assert (
        await db.scalar(
            select(StatementSummary)
            .where(StatementSummary.id == statement.id)
            .execution_options(populate_existing=True)
        )
    ).status is BankStatementStatus.PARSING


async def test_post_runs_of_a_csv_statement_with_hints_gives_400(client, db, monkeypatch, storage_stub, test_user):
    statement = await _statement(db, test_user, name="bank.csv")
    jobs = _capture_dispatch(monkeypatch)
    rejected = await client.post(f"/statements/{statement.id}/runs", json={"hints": {"keywords": ["x"]}})
    accepted = await client.post(f"/statements/{statement.id}/runs", json={})
    assert rejected.status_code == 400 and "PDF and image" in rejected.json()["detail"]
    assert accepted.status_code == 202 and len(jobs) == 1 and jobs[0].force_prefect is True


@pytest.mark.parametrize(("filename", "expected_note"), [("bank.csv", None), ("bank.pdf", "check the dates")])
async def test_reject_records_hints_only_for_prompt_file_types(
    client, db, monkeypatch, storage_stub, test_user, filename, expected_note
):
    statement = await _statement(db, test_user, name=filename)
    _capture_dispatch(monkeypatch)
    assert (
        await client.post(f"/statements/{statement.id}/rejections", json={"notes": "check the dates"})
    ).status_code == 200
    (run,) = await _runs(db, statement.id)
    assert run.hints == {"keywords": [], "note": expected_note}


async def test_classify_run_dispatch_failure_and_rejections_validation(client, db, monkeypatch, test_user):
    from unittest.mock import AsyncMock

    sid = (await _statement(db, test_user)).id
    monkeypatch.setattr(
        "src.routers.statements.submit_classify_run",
        AsyncMock(side_effect=RuntimeError("secret dispatch failure")),
    )
    assert (
        await client.post(
            f"/statements/{sid}/runs", json={"kind": "classify", "hints": {"keywords": ["Grab"], "note": "Check"}}
        )
    ).status_code == 503
    assert len(runs := await _runs(db, sid)) == 1 and runs[0].error_code == "dispatch_failed"
    assert (
        bad := await client.post(f"/statements/{sid}/rejections", json={"notes": "bell\x07"})
    ).status_code == 422 and {"loc", "msg", "type"} <= set(bad.json()["detail"][0])


async def _finished_run(db, user, statement_id, kind: RunKind, result_summary: dict):
    run = await create_run(
        db,
        statement_id=statement_id,
        user_id=user.id,
        kind=kind,
        actor_kind=RunActorKind.SYSTEM,
        trigger=RunTrigger.UPLOAD,
        hints=RunHints(),
    )
    await claim_run(db, run.id)
    await finish_run(db, run.id, result_summary=result_summary)
    await db.commit()
    return run.id


async def test_statement_api_exposes_issue_codes_and_typed_approval_error_ids(client, db, test_user) -> None:
    """GET statement/review/runs expose issue_codes & diagnostics; approval blockers emit typed error_id."""
    from datetime import date
    from decimal import Decimal
    from src.extraction.base.source_vocabulary import Stage1Status

    stmt = await _statement(db, test_user, status=BankStatementStatus.PARSED)
    stmt.institution = None
    stmt.currency = None
    stmt.balance_validated = False
    stmt.stage1_status = Stage1Status.PENDING_REVIEW
    stmt.validation_error = "Economic review required: intent_missing"
    await db.commit()

    listed = (await client.get("/statements")).json()["items"][0]
    detail = (await client.get(f"/statements/{stmt.id}")).json()
    review = (await client.get(f"/statements/{stmt.id}/review")).json()

    for payload in (listed, detail, review):
        assert "BALANCE_CHAIN_MISMATCH" in payload["issue_codes"]
        assert "CUSTODY_ACCOUNT_REQUIRED" in payload["issue_codes"]
        assert "ECONOMIC_DISPOSITION_REQUIRED" in payload["issue_codes"]
        assert "MISSING_INSTITUTION" in payload["issue_codes"]
        assert "MISSING_STATEMENT_CURRENCY" in payload["issue_codes"]

    # Approval missing account/currency returns typed custody/currency error_id rather than generic bad_request
    approve_resp = await client.post(
        f"/statements/{stmt.id}/approvals",
        json={"create_account_if_missing": True},
    )
    assert approve_resp.status_code == 400
    assert approve_resp.json()["error_id"] in {"custody_account_required", "missing_statement_currency"}

    # Finished run with diagnostics surfaces structured metrics via GET /runs
    diag = {
        "modality": "pdf_text",
        "page_count": 3,
        "batch_count": 1,
        "pass_durations_ms": [950],
        "expected_closing": "1000.00",
        "calculated_closing": "950.00",
        "balance_gap": "50.00",
        "suspect_row_indices": [2],
        "rows_not_in_text_indices": [],
        "issue_codes": ["BALANCE_CHAIN_MISMATCH"],
        "failure_code": None,
    }
    await _finished_run(
        db,
        test_user,
        stmt.id,
        RunKind.EXTRACT,
        {"auto_approve_candidate": False, "diagnostics": diag},
    )
    runs_items = (await client.get(f"/statements/{stmt.id}/runs")).json()["items"]
    assert runs_items[0]["diagnostics"] == diag

    # Economic review conflict uses error_id == "economic_disposition_required"
    from src.extraction import StatementPostingOutcome, StatementPostingStatus, posting_count_or_conflict
    from src.platform import ConflictError

    with pytest.raises(ConflictError) as conflict_exc:
        posting_count_or_conflict(
            StatementPostingOutcome(
                status=StatementPostingStatus.REVIEW_REQUIRED,
                created_count=0,
                review_reasons=("intent_missing",),
            )
        )
    assert conflict_exc.value.error_id == "economic_disposition_required"
