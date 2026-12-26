"""Look runs: after the books have the files, look at the pictures in them, while the budget of the upload lasts.

``book`` says which files hold money that nobody knows the purpose of, the largest first. One run looks at one file,
once for each reading of it: it keeps what the pictures say beside the rows, asks what those payers are, and works the
books out again. A user has one look run at a time, and the next is requested in the transaction that ends one. A
failure fails the run and changes nothing in the books.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.extraction.base.pictures import Picture, match
from src.extraction.base.run_vocabulary import ACTIVE_RUN_STATES, RunActorKind, RunKind, RunState, RunTrigger
from src.extraction.base.source_vocabulary import BankStatementStatus
from src.extraction.base.types import RunHints
from src.extraction.extension.ai_settings import look_budget
from src.extraction.extension.pictures import read_pictures
from src.extraction.extension.source_rows import is_reading_statements
from src.extraction.extension.statement_parsing_supervisor import parsing_heartbeat
from src.extraction.extension.statement_posting import StatementPostingDependencies
from src.extraction.extension.statement_runs import (
    ActiveRunExists,
    StaleRun,
    claim_run,
    create_run,
    fail_run,
    finish_run,
)
from src.extraction.extension.statement_validation import lock_user_statements
from src.extraction.extension.uploaded_document_reads import resolve_uploaded_document
from src.extraction.orm.source_row import RowPicture, SourceRow
from src.extraction.orm.statement_run import StatementRun
from src.extraction.orm.statement_summary import StatementSummary
from src.llm.extension.agent import token_meter
from src.observability import get_logger

logger = get_logger(__name__)

#: The longest that one file is looked at. The run beats while it goes on, so the reaper leaves it alone.
LOOK_DEADLINE_SECONDS = 600.0


async def request_look(db: AsyncSession, user_id: UUID, dependencies: StatementPostingDependencies) -> UUID | None:
    """Request the run for the next file, when budget is left and a file could help. The caller commits."""
    await lock_user_statements(db, user_id)
    budget = await look_budget(db, user_id)
    of_user = StatementRun.user_id == user_id
    looks = (of_user, StatementRun.kind == RunKind.LOOK)
    if not budget or await is_reading_statements(db, user_id):
        return None
    if await db.scalar(select(exists().where(*looks, StatementRun.state.in_(ACTIVE_RUN_STATES)))):
        return None
    # The budget is of one upload: it starts again with each file that is read.
    uploaded = select(func.max(StatementRun.requested_at)).where(of_user, StatementRun.kind == RunKind.EXTRACT)
    spent = select(StatementRun.result_summary).where(
        *looks, StatementRun.requested_at >= func.coalesce(uploaded.scalar_subquery(), StatementRun.requested_at)
    )
    if sum((summary or {}).get("tokens", 0) for summary in await db.scalars(spent)) >= budget:
        return None
    for statement_id in await dependencies.files_to_look_at(db, user_id):
        statement = await db.get(StatementSummary, statement_id)
        # A file is looked at once for each time that it was read.
        read = select(func.max(StatementRun.requested_at)).where(
            of_user,
            StatementRun.statement_id == statement_id,
            StatementRun.kind == RunKind.EXTRACT,
            StatementRun.state == RunState.SUCCEEDED,
        )
        seen = select(StatementRun.id).where(
            *looks,
            StatementRun.statement_id == statement_id,
            StatementRun.requested_at >= func.coalesce(read.scalar_subquery(), StatementRun.requested_at),
        )
        if statement.current_extraction_result_id is None or await db.scalar(seen.limit(1)):
            continue
        document = await resolve_uploaded_document(db, statement, user_id)
        if document is None or not document.original_filename.lower().endswith(".pdf"):
            continue
        try:
            run = await create_run(
                db,
                statement_id=statement_id,
                user_id=user_id,
                kind=RunKind.LOOK,
                actor_kind=RunActorKind.SYSTEM,
                trigger=RunTrigger.AUTO_CLASSIFY,
                hints=RunHints(),
            )
        except ActiveRunExists:
            continue
        return run.id
    return None


async def _keep(db: AsyncSession, reading: UUID, pictures: list[list[Picture]]) -> int:
    """Keep what the pictures say beside the rows that they are of. Returns how many rows they named."""
    standing = select(StatementSummary.current_extraction_result_id).where(
        StatementSummary.current_extraction_result_id == reading,
        StatementSummary.status != BankStatementStatus.RETIRED,
    )
    rows = list(await db.scalars(select(SourceRow).where(SourceRow.result_id.in_(standing), SourceRow.amount > 0)))
    said = [
        {"row_id": row_id, "party": party, "memo": memo, "page": page}
        for row_id, (party, memo, page) in match(pictures, rows).items()
    ]
    if said:
        await db.execute(insert(RowPicture).values(said).on_conflict_do_nothing())
    return len(said)


async def _execute(
    session_maker: async_sessionmaker[AsyncSession], run_id: UUID, dependencies: StatementPostingDependencies
) -> UUID | None:
    """Claim and execute one look run. Returns the run of the next file, requested as this one ends."""
    try:
        async with session_maker() as db:
            run = await claim_run(db, run_id)
            user_id = run.user_id
            statement = await db.get(StatementSummary, run.statement_id)
            reading = statement.current_extraction_result_id
            document = await resolve_uploaded_document(db, statement, user_id)
            key = document.file_path
            await db.commit()
    except StaleRun:
        return None
    named, failed = 0, False
    with token_meter() as used:
        try:
            async with parsing_heartbeat(run_id, session_maker, max_wall_clock_seconds=LOOK_DEADLINE_SECONDS):
                pictures = await read_pictures(await dependencies.load_content(key))
                async with session_maker() as db:
                    named = await _keep(db, reading, pictures)
                    await db.commit()
                if named:
                    answered, failures = await dependencies.ask_payers(session_maker, user_id)
                    failed = bool(failures) and not answered
                    async with session_maker() as db:
                        await dependencies.rebuild_book(db, user_id)
                        await db.commit()
        except Exception as exc:  # noqa: BLE001 - the books stay as they are, and the run says what happened
            logger.warning("statement.look.failed", run_id=str(run_id), error_type=type(exc).__name__)
            failed = True
        summary = {"named": named, "tokens": used.total_tokens}
    async with session_maker() as db:
        try:
            if failed:
                await fail_run(
                    db,
                    run_id,
                    error_code="look_failed",
                    error_message="The pictures of the file could not be looked at.",
                    result_summary=summary,
                )
            else:
                await finish_run(db, run_id, extraction_result_id=reading, result_summary=summary)
        except StaleRun:
            return None
        following = await request_look(db, user_id, dependencies)
        await db.commit()
    return following


async def look_at_pictures(
    session_maker: async_sessionmaker[AsyncSession], user_id: UUID, dependencies: StatementPostingDependencies
) -> None:
    """Look at one file after another until the budget is spent or no file could help. Never raises."""
    try:
        async with session_maker() as db:
            run_id = await request_look(db, user_id, dependencies)
            await db.commit()
        while run_id is not None:
            run_id = await _execute(session_maker, run_id, dependencies)
    except Exception as exc:  # noqa: BLE001 - the books of the first pass stand; the reaper fails a run left active
        logger.warning("statement.look.stopped", error_type=type(exc).__name__)
