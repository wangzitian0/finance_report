"""The envelope confirmation refuses a statement that a rerun parses again (#2994, slice S2 review)."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from src.database import create_session_maker_from_db
from src.extraction import (
    ActiveRunExists,
    BankStatementStatus,
    RunActorKind,
    RunHints,
    RunKind,
    RunState,
    RunTrigger,
    Stage1Status,
    claim_run,
    create_run,
    finish_run,
)
from src.extraction.orm.statement_summary import StatementSummary
from src.extraction.extension.reviewed_statement_envelope import (
    ReviewedStatementEnvelopeConflict,
    current_reviewed_statement_envelope,
    persist_statement_extraction_result,
)
from src.extraction.orm.statement_run import StatementRun
from tests.extraction._envelope_helpers import _command, _confirm, _seed_statement_source_and_account

pytestmark = pytest.mark.asyncio


async def _commit_active_run(db, user_id, statement_id, kind: RunKind, *, running: bool = False, parsing: bool = False):
    async with create_session_maker_from_db(db)() as other_tab:
        run = await create_run(
            other_tab,
            statement_id=statement_id,
            user_id=user_id,
            kind=kind,
            actor_kind=RunActorKind.USER if kind is RunKind.EXTRACT else RunActorKind.SYSTEM,
            trigger=RunTrigger.RERUN
            if kind is RunKind.EXTRACT and parsing
            else (RunTrigger.AUTO_CLASSIFY if kind is RunKind.CLASSIFY else RunTrigger.AUTO_RETRY),
            hints=RunHints(),
        )
        if parsing:
            await other_tab.execute(
                update(StatementSummary)
                .where(StatementSummary.id == statement_id)
                .values(status=BankStatementStatus.PARSING)
            )
        if running:
            await claim_run(other_tab, run.id)
        await other_tab.commit()
    return run.id


async def test_extraction_2994_110_the_route_answers_200_during_a_classify_run_and_409_during_an_extract_run(
    client, db, test_user
):
    c_stmt, c_acct, c_res, _ = await _seed_statement_source_and_account(db, test_user, source_digest="5" * 64)
    e_stmt, e_acct, e_res, _ = await _seed_statement_source_and_account(db, test_user, source_digest="6" * 64)
    await _commit_active_run(db, test_user.id, c_stmt.id, RunKind.CLASSIFY)
    extract_run_id = await _commit_active_run(db, test_user.id, e_stmt.id, RunKind.EXTRACT)
    passed = await client.post(
        f"/statements/{c_stmt.id}/review-envelopes",
        json=json.loads(
            json.dumps(asdict(_command(account_id=c_acct.id, source_result_digest=c_res.content_digest)), default=str)
        ),
    )
    refused = await client.post(
        f"/statements/{e_stmt.id}/review-envelopes",
        json=json.loads(
            json.dumps(asdict(_command(account_id=e_acct.id, source_result_digest=e_res.content_digest)), default=str)
        ),
    )
    assert (passed.status_code, refused.status_code, refused.json()["active_run_id"]) == (200, 409, str(extract_run_id))
