"""The files in the books, as the reports take them for their inputs."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction.base.contribution import ResolvedStatementContribution
from src.extraction.base.result import StatementEvidenceType, StatementExtractionResult, StatementSourceType
from src.extraction.base.source_vocabulary import BankStatementStatus
from src.extraction.orm.bank_custody_binding import BankCustodyBinding
from src.extraction.orm.reviewed_statement_envelope import StatementExtractionResultRecord
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import active_asset_account_ids_subquery


async def _load_asset_bindings_by_identity(
    db: AsyncSession, *, user_id: UUID
) -> dict[tuple[str, str], tuple[tuple[str, UUID], ...]]:
    rows = (
        await db.execute(
            select(
                BankCustodyBinding.institution,
                BankCustodyBinding.account_last4,
                BankCustodyBinding.currency,
                BankCustodyBinding.account_id,
            ).where(
                BankCustodyBinding.user_id == user_id,
                BankCustodyBinding.account_id.in_(active_asset_account_ids_subquery(user_id)),
            )
        )
    ).all()
    grouped: dict[tuple[str, str], list[tuple[str, UUID]]] = {}
    for institution, last4, ccy, account_id in rows:
        grouped.setdefault((institution, last4), []).append((ccy, account_id))
    return {key: tuple(items) for key, items in grouped.items()}


def _secondary_custody_account_ids(
    statement: StatementSummary,
    source_result: StatementExtractionResult,
    primary_account_id: UUID | None,
    bindings_by_identity: Mapping[tuple[str, str], tuple[tuple[str, UUID], ...]],
) -> tuple[UUID, ...]:
    if not statement.institution or not statement.account_last4:
        return ()
    if not (
        source_result.source_type is StatementSourceType.BANK
        or source_result.evidence_type is StatementEvidenceType.TRANSACTION_LEDGER
    ):
        return ()
    stmt_currencies = {b.currency for b in source_result.balances} | {
        t.currency for t in source_result.transactions if t.currency
    }
    if not stmt_currencies:
        return ()
    matches = bindings_by_identity.get((statement.institution, statement.account_last4), ())
    secondary = {aid for ccy, aid in matches if aid != primary_account_id and ccy in stmt_currencies}
    return tuple(sorted(secondary, key=str))


async def list_statement_contributions(
    db: AsyncSession, *, user_id: UUID, as_of: date
) -> tuple[ResolvedStatementContribution, ...]:
    """Each file in the books that ends by ``as_of``. A file is the source of its account because it is in the books."""
    found = (
        await db.execute(
            select(StatementSummary, StatementExtractionResultRecord)
            .join(
                StatementExtractionResultRecord,
                StatementExtractionResultRecord.id == StatementSummary.current_extraction_result_id,
            )
            .where(
                StatementSummary.user_id == user_id,
                StatementExtractionResultRecord.user_id == user_id,
                StatementSummary.status == BankStatementStatus.APPROVED,
                StatementSummary.period_end <= as_of,
            )
            .order_by(StatementSummary.id)
        )
    ).all()
    if not found:
        return ()
    bindings = await _load_asset_bindings_by_identity(db, user_id=user_id)
    contributions = []
    for statement, record in found:
        result = StatementExtractionResult.from_payload(record.payload)
        contributions.append(
            ResolvedStatementContribution(
                statement_id=statement.id,
                source_result_id=record.id,
                source_result=result,
                effective_period_start=statement.period_start,
                effective_period_end=statement.period_end,
                source_document_id=statement.uploaded_document_id,
                account_id=statement.account_id,
                secondary_account_ids=_secondary_custody_account_ids(statement, result, statement.account_id, bindings),
            )
        )
    return tuple(contributions)
