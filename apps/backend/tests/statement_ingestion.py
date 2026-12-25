from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import patch
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.audit import TraceEmitter, TraceRecord
from src.composition import compose_statement_ingestion_use_case, compose_statement_posting_dependencies
from src.database import create_session_maker_from_db
from src.extraction import (
    DispositionContext,
    DispositionDecision,
    DispositionMode,
    DispositionPolicy,
    DocumentSource,
    EconomicIntent,
    IntentProposal,
    IntentProposalOrigin,
    ParseJob,
    StatementExtractionResult,
    StatementIngestionOutcome,
    StatementPostingDependencies,
    StatementTransaction,
)
from src.extraction.extension.disposition_trace import emit_disposition_trace_records
from src.extraction.extension.service import ExtractionService
from src.extraction.extension.statement_validation import resolve_statement_transactions
from src.extraction.orm.layer2 import AtomicTransaction
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import AccountType
from src.ledger.orm.account import Account
from src.llm import ModelCallFailed


async def _no_sleep(_delay: float) -> None:
    return None


async def execute_statement_ingestion(
    job: ParseJob, *, content: bytes, session_maker: async_sessionmaker[AsyncSession]
) -> StatementIngestionOutcome:
    return await replace(compose_statement_ingestion_use_case(session_maker=session_maker), sleep=_no_sleep).execute(
        job, content=content
    )


posting_dependencies = lambda: compose_statement_posting_dependencies()


async def parse_and_load_statement_projection(
    service: ExtractionService,
    *,
    db: AsyncSession,
    user_id,
    source: DocumentSource,
    institution: str | None,
    file_type: str = "pdf",
    account_id=None,
) -> tuple[StatementExtractionResult, StatementSummary, list[AtomicTransaction]]:
    result = await service.parse_document(
        source, institution=institution, user_id=user_id, file_type=file_type, account_id=account_id, db=db
    )
    statement = (
        await db.execute(
            select(StatementSummary)
            .where(StatementSummary.user_id == user_id)
            .where(StatementSummary.file_hash == result.source_content_digest)
        )
    ).scalar_one()
    transactions = await resolve_statement_transactions(db, statement)
    return (result, statement, transactions)


async def run_for(db: AsyncSession, statement_id) -> UUID:
    """Create and commit the requested extract run that a ParseJob of an existing statement names (#2994)."""
    from src.extraction import RunActorKind, RunHints, RunKind, RunTrigger, create_run

    user_id = await db.scalar(select(StatementSummary.user_id).where(StatementSummary.id == statement_id))
    run = await create_run(
        db,
        statement_id=statement_id,
        user_id=user_id,
        kind=RunKind.EXTRACT,
        actor_kind=RunActorKind.SYSTEM,
        trigger=RunTrigger.UPLOAD,
        hints=RunHints(),
    )
    run_id = run.id
    await db.commit()
    return run_id


async def classify_run_for(db: AsyncSession, statement_id, *, parent_run_id=None) -> UUID:
    """Create and commit the requested classify run that the worker creates after an extract run (#2994, S3)."""
    from src.extraction import RunActorKind, RunHints, RunKind, RunTrigger, create_run

    user_id = await db.scalar(select(StatementSummary.user_id).where(StatementSummary.id == statement_id))
    run = await create_run(
        db,
        statement_id=statement_id,
        user_id=user_id,
        kind=RunKind.CLASSIFY,
        actor_kind=RunActorKind.SYSTEM,
        trigger=RunTrigger.AUTO_CLASSIFY,
        hints=RunHints(),
        parent_run_id=parent_run_id,
    )
    run_id = run.id
    await db.commit()
    return run_id


async def classify_statement(db: AsyncSession, statement_id, **options) -> UUID:
    """Create a classify run for a seeded statement and execute it as the worker does. Return the run id."""
    from src.extraction.extension.statement_classification_run import execute_classify_run

    run_id = await classify_run_for(db, statement_id)
    await execute_classify_run(
        create_session_maker_from_db(db),
        run_id=run_id,
        posting_dependencies=compose_statement_posting_dependencies(),
        **options,
    )
    return run_id
