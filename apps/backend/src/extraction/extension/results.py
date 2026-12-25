"""Keep what one reading of a file said. A reading is added and never changed."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction.extension.result_contract import StatementExtractionResult
from src.extraction.base.source_vocabulary import StatementSourceType
from src.extraction.orm.reviewed_statement_envelope import StatementExtractionResultRecord
from src.extraction.orm.statement_summary import StatementSummary
from src.platform import ValidationFailedError


async def _load_owned_source_record(
    db: AsyncSession, statement: StatementSummary
) -> StatementExtractionResultRecord | None:
    if statement.current_extraction_result_id is None:
        return None
    rec = await db.get(StatementExtractionResultRecord, statement.current_extraction_result_id)
    if rec is None or rec.user_id != statement.user_id or rec.statement_id != statement.id:
        return None
    return rec


async def _insert_or_load_result_record(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    result: StatementExtractionResult,
    source_trace_record_id: UUID,
    run_id: UUID | None = None,
) -> StatementExtractionResultRecord:
    payload = result.to_payload()
    if StatementExtractionResult.from_payload(payload) != result:
        raise ValidationFailedError("statement extraction result failed typed persistence validation")

    candidate = StatementExtractionResultRecord(
        user_id=statement.user_id,
        statement_id=statement.id,
        content_digest=result.content_digest,
        source_content_digest=result.source_content_digest,
        schema_version=result.schema_version,
        producer_version=result.producer_version,
        payload=payload,
        caliber=result.caliber,
        run_id=run_id,
        page_numbers=list(result.page_numbers),
        source_trace_record_id=source_trace_record_id,
        created_at=datetime.now(UTC),
    )
    try:
        async with db.begin_nested():
            db.add(candidate)
            await db.flush()
        source_record = candidate
    except IntegrityError:
        found = (
            await db.execute(
                select(StatementExtractionResultRecord).where(
                    StatementExtractionResultRecord.user_id == statement.user_id,
                    StatementExtractionResultRecord.statement_id == statement.id,
                    StatementExtractionResultRecord.content_digest == result.content_digest,
                )
            )
        ).scalar_one_or_none()
        if found is None:
            raise RuntimeError("source-result conflict did not expose a canonical winner") from None
        source_record = found
    if source_record.payload != payload:
        raise ValidationFailedError("statement extraction result digest collision")
    return source_record


async def persist_caliber_observation_result(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    result: StatementExtractionResult,
    source_trace_record_id: UUID,
    run_id: UUID | None = None,
) -> StatementExtractionResultRecord:
    """Persist an immutable non-reconciled caliber observation without mutating statement.current_extraction_result_id."""
    return await _insert_or_load_result_record(
        db,
        statement=statement,
        result=result,
        source_trace_record_id=source_trace_record_id,
        run_id=run_id,
    )


async def persist_statement_extraction_result(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    result: StatementExtractionResult,
    source_trace_record_id: UUID,
    run_id: UUID | None = None,
) -> StatementExtractionResultRecord:
    source_record = await _insert_or_load_result_record(
        db,
        statement=statement,
        result=result,
        source_trace_record_id=source_trace_record_id,
        run_id=run_id,
    )

    statement.current_extraction_result_id = source_record.id
    if (
        isinstance(statement.extraction_metadata, dict)
        and "statement_extraction_result" in statement.extraction_metadata
    ):
        remaining = {k: v for k, v in statement.extraction_metadata.items() if k != "statement_extraction_result"}
        remaining.setdefault("is_brokerage", result.source_type is StatementSourceType.BROKERAGE)
        remaining.setdefault("result_id", str(result.result_id))
        statement.extraction_metadata = remaining
    await db.flush()
    return source_record


async def get_current_statement_extraction_result(
    db: AsyncSession,
    *,
    user_id: UUID,
    statement_id: UUID,
    statement: StatementSummary | None = None,
) -> StatementExtractionResult | None:
    if statement is None:
        statement = await db.get(StatementSummary, statement_id)
    if statement is None or statement.user_id != user_id:
        return None
    source_record = await _load_owned_source_record(db, statement)
    return None if source_record is None else StatementExtractionResult.from_payload(source_record.payload)
