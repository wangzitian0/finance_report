"""The files in the books, as the reports take them for their inputs."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import (
    SqlTraceRecordRepository,
    TraceDecisionRef,
    TraceLineage,
    TraceResult,
    TraceScope,
    VersionedTraceRef,
)
from src.extraction.base.contribution import ResolvedStatementContribution
from src.extraction.base.result import StatementEvidenceType, StatementExtractionResult, StatementSourceType
from src.extraction.base.source_vocabulary import BankStatementStatus
from src.extraction.extension.extraction_trace import ExtractionPromotionTracePolicy, extraction_trace_policy_registry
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
    results = [StatementExtractionResult.from_payload(record.payload) for _, record in found]
    # The decision of the parse, where it has one, is the input of a frozen package.
    assertion = ExtractionPromotionTracePolicy().assertion
    lineages = [
        TraceLineage.from_refs(
            VersionedTraceRef("statement_extraction_result", str(result.result_id), result.content_digest), assertion
        )
        for result in results
    ]
    repository = SqlTraceRecordRepository(db, extraction_trace_policy_registry())
    decisions = await repository.current_decisions(TraceScope.tenant(user_id), lineages)
    bindings = await _load_asset_bindings_by_identity(db, user_id=user_id)
    contributions = []
    for (statement, record), result, lineage in zip(found, results, lineages, strict=True):
        decision = decisions.get(lineage)
        contributions.append(
            ResolvedStatementContribution(
                statement_id=statement.id,
                source_result_id=record.id,
                source_result=result,
                effective_period_start=statement.period_start,
                effective_period_end=statement.period_end,
                decision=(
                    TraceDecisionRef(decision.record_id, decision.target, decision.assertion)
                    if decision is not None and decision.result is TraceResult.AUTHORITATIVE
                    else None
                ),
                source_document_id=statement.uploaded_document_id,
                account_id=statement.account_id,
                secondary_account_ids=_secondary_custody_account_ids(statement, result, statement.account_id, bindings),
            )
        )
    return tuple(contributions)


async def load_evidence_lineage(
    db: AsyncSession,
    *,
    user_id: UUID,
    entity_type: str,
    entity_id: UUID,
    node_kind: str | None = None,
    direction: str = "both",
    max_depth: int = 6,
):
    """Resolve bounded relational lineage of one owned entity."""
    from src.extraction.data.relational_lineage import load_relational_lineage

    return await load_relational_lineage(
        db,
        user_id=user_id,
        entity_type=entity_type,
        entity_id=entity_id,
        node_kind=node_kind,
        direction=direction,
        max_depth=max_depth,
    )
