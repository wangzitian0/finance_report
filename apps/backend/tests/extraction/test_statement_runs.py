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
