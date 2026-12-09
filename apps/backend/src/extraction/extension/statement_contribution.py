"""Resolve immutable statement source facts into package-facing contributions."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import (
    SqlTraceRecordRepository,
    TraceDecisionRef,
    TraceLineage,
    TraceRecord,
    TraceResult,
    TraceScope,
    VersionedTraceRef,
)
from src.extraction.base.contribution import ResolvedStatementContribution
from src.extraction.base.result import StatementEvidenceType, StatementExtractionResult, StatementSourceType
from src.extraction.extension.extraction_trace import ExtractionPromotionTracePolicy, extraction_trace_policy_registry
from src.extraction.extension.reviewed_statement_envelope import (
    ReviewedEnvelopeDecisionTracePolicy,
    current_reviewed_statement_envelope,
    current_reviewed_statement_envelopes,
)
from src.extraction.orm.bank_custody_binding import BankCustodyBinding
from src.extraction.orm.reviewed_statement_envelope import (
    ReviewedStatementEnvelope,
    StatementExtractionResultRecord,
)
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import active_asset_account_ids_subquery


def _unproven(
    statement_id: UUID,
    reason_code: str,
    *,
    source_result_id: UUID | None = None,
    source_result: StatementExtractionResult | None = None,
    effective_period_start: date | None = None,
    effective_period_end: date | None = None,
    source_document_id: UUID | None = None,
    account_id: UUID | None = None,
) -> ResolvedStatementContribution:
    return ResolvedStatementContribution(
        statement_id=statement_id,
        source_result_id=source_result_id,
        source_result=source_result,
        effective_period_start=effective_period_start,
        effective_period_end=effective_period_end,
        state="unproven",
        reason_code=reason_code,
        decision=None,
        source_document_id=source_document_id,
        account_id=account_id,
    )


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


@dataclass(frozen=True, slots=True)
class _PreparedStatementContribution:
    statement: StatementSummary
    source_record: StatementExtractionResultRecord
    source_result: StatementExtractionResult
    doc_id: UUID | None
    account_id: UUID | None
    eff_start: date | None
    eff_end: date | None
    target: VersionedTraceRef
    assertion: VersionedTraceRef
    expected_decision_id: UUID | None
    lineage: TraceLineage

    def fail(
        self, reason: str, *, acct: UUID | None = None, ps: date | None = None, pe: date | None = None
    ) -> ResolvedStatementContribution:
        return _unproven(
            self.statement.id,
            reason,
            source_result_id=self.source_record.id,
            source_result=self.source_result,
            effective_period_start=ps if ps is not None else self.source_result.period_start,
            effective_period_end=pe if pe is not None else self.source_result.period_end,
            source_document_id=self.doc_id,
            account_id=acct,
        )


def _prepare_statement_contribution(
    statement: StatementSummary,
    *,
    user_id: UUID,
    source_record: StatementExtractionResultRecord | None,
    envelope: ReviewedStatementEnvelope | None,
    check_envelope: bool = True,
) -> tuple[_PreparedStatementContribution | None, ResolvedStatementContribution | None]:
    doc_id = statement.uploaded_document_id
    if statement.current_extraction_result_id is None:
        return None, _unproven(
            statement.id, "missing_current_source_result", source_document_id=doc_id, account_id=statement.account_id
        )
    if source_record is None or source_record.user_id != user_id or source_record.statement_id != statement.id:
        return None, _unproven(
            statement.id, "missing_current_source_result", source_document_id=doc_id, account_id=statement.account_id
        )
    try:
        source_result = StatementExtractionResult.from_payload(source_record.payload)
    except (KeyError, TypeError, ValueError):
        return None, _unproven(
            statement.id,
            "invalid_current_source_result",
            source_result_id=source_record.id,
            source_document_id=doc_id,
            account_id=statement.account_id,
        )

    def fail_early(reason: str, *, acct: UUID | None = statement.account_id) -> ResolvedStatementContribution:
        return _unproven(
            statement.id,
            reason,
            source_result_id=source_record.id,
            source_result=source_result,
            effective_period_start=source_result.period_start,
            effective_period_end=source_result.period_end,
            source_document_id=doc_id,
            account_id=acct,
        )

    if source_result.content_digest != source_record.content_digest:
        return None, fail_early("source_result_digest_mismatch")

    eff_start: date | None = source_result.period_start
    eff_end: date | None = source_result.period_end
    account_id = statement.account_id
    if not check_envelope:
        target = VersionedTraceRef(
            "statement_extraction_result", str(source_result.result_id), source_result.content_digest
        )
        assertion = ExtractionPromotionTracePolicy().assertion
        expected_decision_id = None
    elif source_result.requires_review or envelope is not None:
        if envelope is None or envelope.source_result_id != source_record.id:
            return None, fail_early("missing_reviewed_envelope")
        if statement.account_id != envelope.account_id:
            return None, fail_early("custody_account_mismatch", acct=None)
        account_id = envelope.account_id
        target = VersionedTraceRef("reviewed_statement_envelope", str(source_result.result_id), envelope.command_digest)
        assertion = ReviewedEnvelopeDecisionTracePolicy().assertion
        expected_decision_id = envelope.review_trace_record_id
        eff_start, eff_end = envelope.period_start, envelope.period_end
    else:
        target = VersionedTraceRef(
            "statement_extraction_result", str(source_result.result_id), source_result.content_digest
        )
        assertion = ExtractionPromotionTracePolicy().assertion
        expected_decision_id = None

    return (
        _PreparedStatementContribution(
            statement=statement,
            source_record=source_record,
            source_result=source_result,
            doc_id=doc_id,
            account_id=account_id,
            eff_start=eff_start,
            eff_end=eff_end,
            target=target,
            assertion=assertion,
            expected_decision_id=expected_decision_id,
            lineage=TraceLineage.from_refs(target, assertion),
        ),
        None,
    )


def _needs_bindings_lookup(prepared: _PreparedStatementContribution) -> bool:
    return bool(
        prepared.statement.institution and prepared.statement.account_last4 and len(prepared.source_result.balances) > 1
    )


def _finalize_statement_contribution(
    prepared: _PreparedStatementContribution,
    *,
    decision: TraceRecord | None,
    resolved_bindings: Mapping[tuple[str, str], tuple[tuple[str, UUID], ...]],
) -> ResolvedStatementContribution:
    if decision is None:
        return prepared.fail("missing_current_decision", acct=prepared.account_id)
    if decision.target != prepared.target or (
        prepared.expected_decision_id is not None and decision.record_id != prepared.expected_decision_id
    ):
        return prepared.fail("target_mismatched_decision", acct=prepared.account_id)
    if decision.result is not TraceResult.AUTHORITATIVE:
        return prepared.fail("non_authoritative_decision", acct=prepared.account_id)
    if (
        prepared.source_result.source_type is StatementSourceType.BANK
        or prepared.source_result.evidence_type is StatementEvidenceType.TRANSACTION_LEDGER
    ) and prepared.account_id is None:
        return prepared.fail("missing_custody_account", acct=None, ps=prepared.eff_start, pe=prepared.eff_end)
    secondary_ids = _secondary_custody_account_ids(
        prepared.statement, prepared.source_result, prepared.account_id, resolved_bindings
    )
    return ResolvedStatementContribution(
        statement_id=prepared.statement.id,
        source_result_id=prepared.source_record.id,
        source_result=prepared.source_result,
        effective_period_start=prepared.eff_start,
        effective_period_end=prepared.eff_end,
        state="authoritative",
        reason_code=None,
        decision=TraceDecisionRef(decision.record_id, decision.target, decision.assertion),
        source_document_id=prepared.doc_id,
        account_id=prepared.account_id,
        secondary_account_ids=secondary_ids,
    )


async def resolve_statement_contribution(
    db: AsyncSession,
    *,
    user_id: UUID,
    statement_id: UUID,
    bindings_by_identity: Mapping[tuple[str, str], tuple[tuple[str, UUID], ...]] | None = None,
) -> ResolvedStatementContribution:
    """Resolve one current statement source result into an authoritative or unproven contribution."""
    statement = await db.get(StatementSummary, statement_id)
    if statement is None or statement.user_id != user_id:
        return _unproven(statement_id, "missing_statement")
    doc_id = statement.uploaded_document_id
    if statement.current_extraction_result_id is None:
        return _unproven(
            statement.id, "missing_current_source_result", source_document_id=doc_id, account_id=statement.account_id
        )
    source_record = await db.get(StatementExtractionResultRecord, statement.current_extraction_result_id)
    if source_record is None or source_record.user_id != user_id or source_record.statement_id != statement.id:
        return _unproven(
            statement.id, "missing_current_source_result", source_document_id=doc_id, account_id=statement.account_id
        )
    # Check digest BEFORE loading reviewed envelopes so an in-memory tampered payload fails closed prior to autoflush.
    prepared, early = _prepare_statement_contribution(
        statement, user_id=user_id, source_record=source_record, envelope=None, check_envelope=False
    )
    if early is not None:
        return early
    assert prepared is not None
    envelope = await current_reviewed_statement_envelope(db, user_id=user_id, statement_id=statement.id)
    prepared, early = _prepare_statement_contribution(
        statement, user_id=user_id, source_record=source_record, envelope=envelope, check_envelope=True
    )
    if early is not None or prepared is None:
        assert early is not None
        return early

    repository = SqlTraceRecordRepository(db, extraction_trace_policy_registry())
    decision = await repository.current_decision(TraceScope.tenant(user_id), prepared.lineage)
    resolved_bindings = (
        bindings_by_identity
        if bindings_by_identity is not None
        else (await _load_asset_bindings_by_identity(db, user_id=user_id) if _needs_bindings_lookup(prepared) else {})
    )
    return _finalize_statement_contribution(prepared, decision=decision, resolved_bindings=resolved_bindings)


async def list_statement_contributions(
    db: AsyncSession, *, user_id: UUID, as_of: date
) -> tuple[ResolvedStatementContribution, ...]:
    statements = (
        (
            await db.execute(
                select(StatementSummary)
                .where(StatementSummary.user_id == user_id, StatementSummary.current_extraction_result_id.is_not(None))
                .order_by(StatementSummary.id)
            )
        )
        .scalars()
        .all()
    )
    if not statements:
        return ()

    result_ids = [s.current_extraction_result_id for s in statements if s.current_extraction_result_id is not None]
    source_records = (
        (
            await db.execute(
                select(StatementExtractionResultRecord).where(
                    StatementExtractionResultRecord.user_id == user_id,
                    StatementExtractionResultRecord.id.in_(result_ids),
                )
            )
        )
        .scalars()
        .all()
    )
    records_by_id = {rec.id: rec for rec in source_records}
    envelopes_by_stmt_id = await current_reviewed_statement_envelopes(db, user_id=user_id, statements=statements)

    staged: list[tuple[_PreparedStatementContribution | None, ResolvedStatementContribution | None]] = []
    ready: list[_PreparedStatementContribution] = []
    for statement in statements:
        rec = (
            records_by_id.get(statement.current_extraction_result_id)
            if statement.current_extraction_result_id
            else None
        )
        prepared, early = _prepare_statement_contribution(
            statement,
            user_id=user_id,
            source_record=rec,
            envelope=envelopes_by_stmt_id.get(statement.id),
        )
        staged.append((prepared, early))
        if prepared is not None:
            ready.append(prepared)

    decisions_by_lineage: dict[TraceLineage, TraceRecord] = {}
    bindings_by_identity: dict[tuple[str, str], tuple[tuple[str, UUID], ...]] = {}
    if ready:
        repository = SqlTraceRecordRepository(db, extraction_trace_policy_registry())
        decisions_by_lineage = await repository.current_decisions(
            TraceScope.tenant(user_id), [item.lineage for item in ready]
        )
        if any(_needs_bindings_lookup(item) for item in ready):
            bindings_by_identity = await _load_asset_bindings_by_identity(db, user_id=user_id)

    contributions: list[ResolvedStatementContribution] = []
    for prepared, early in staged:
        if early is not None or prepared is None:
            assert early is not None
            contributions.append(early)
        else:
            contributions.append(
                _finalize_statement_contribution(
                    prepared,
                    decision=decisions_by_lineage.get(prepared.lineage),
                    resolved_bindings=bindings_by_identity,
                )
            )
    return tuple(c for c in contributions if c.effective_period_end is not None and c.effective_period_end <= as_of)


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
    """Resolve bounded relational lineage with live statement-contribution authority checks."""
    from src.extraction.data.relational_lineage import load_relational_lineage

    return await load_relational_lineage(
        db,
        user_id=user_id,
        entity_type=entity_type,
        entity_id=entity_id,
        node_kind=node_kind,
        direction=direction,
        max_depth=max_depth,
        contribution_resolver=resolve_statement_contribution,
    )
