"""The economic intent behind an entry that the old posting wrote, read from its trace records."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import (
    DeclarativeTracePolicy,
    SqlTraceRecordRepository,
    TraceAuthorityProfile,
    TraceCausality,
    TraceDecisionOutcome,
    TraceDecisionPolicyRegistry,
    TraceRecord,
    TraceResult,
    TraceScope,
    TraceTargetClass,
    VersionedTraceRef,
    text_digest,
    trace_decision_projection,
)
from src.extraction.base.disposition import (
    DispositionStatus,
    EconomicIntent,
)


def _authority(
    *,
    tier: str,
    proof_kind: str,
    provenance: str,
    producer_version: str,
    package: str = "extraction",
    execution_stage: str = "product.runtime",
) -> TraceAuthorityProfile:
    return TraceAuthorityProfile(
        package=package,
        tier=tier,
        proof_kind=proof_kind,
        provenance=provenance,
        execution_stage=execution_stage,
        assertion_owner_digest=text_digest(f"disposition:{tier}:{proof_kind}:v1"),
        producer_version=producer_version,
    )


_CODE_AUTH = _authority(tier="CODE-ONLY", proof_kind="exact", provenance="deterministic", producer_version="1")


@dataclass(frozen=True, slots=True)
class DispositionInvariantTracePolicy(DeclarativeTracePolicy):
    assertion: VersionedTraceRef = field(
        default_factory=lambda: VersionedTraceRef("invariant", "disposition-command-integrity", "1")
    )
    authority: TraceAuthorityProfile = field(default_factory=lambda: _CODE_AUTH)
    pass_reason: str = "disposition_invariant_satisfied"
    fail_reason: str = "disposition_invariant_failed"
    with_unit_score: bool = True


@dataclass(frozen=True, slots=True)
class DispositionDecisionTracePolicy(DeclarativeTracePolicy):
    assertion: VersionedTraceRef = field(
        default_factory=lambda: VersionedTraceRef("disposition", "economic-disposition", "1")
    )
    authority: TraceAuthorityProfile = field(default_factory=lambda: _CODE_AUTH)

    def fold(self, parents: Sequence[TraceRecord]) -> TraceDecisionOutcome:
        marker = next((item for item in parents if item.reason_code.startswith("disposition_candidate_")), None)
        guard = next((item for item in parents if item.reason_code == "disposition_invariant_satisfied"), None)
        if guard is None or marker is None:
            return TraceDecisionOutcome(TraceResult.REJECTED, "disposition_parents_invalid")
        status = marker.reason_code.removeprefix("disposition_candidate_")
        return TraceDecisionOutcome(
            result=(
                TraceResult.AUTHORITATIVE
                if status in {DispositionStatus.AUTHORITATIVE.value, DispositionStatus.ALREADY_COVERED.value}
                else TraceResult.REVIEW
            ),
            reason_code=f"disposition_{status}",
            score=marker.score,
        )


@dataclass(frozen=True, slots=True)
class JournalCommandPayloadTracePolicy(DeclarativeTracePolicy):
    assertion: VersionedTraceRef = field(
        default_factory=lambda: VersionedTraceRef("invariant", "journal-command-payload", "1")
    )
    authority: TraceAuthorityProfile = field(default_factory=lambda: _CODE_AUTH)
    pass_reason: str = "journal_command_payload_bound"
    fail_reason: str = "journal_command_payload_invalid"


@dataclass(frozen=True, slots=True)
class FinancialCommandAuthorizationTracePolicy(DeclarativeTracePolicy):
    assertion: VersionedTraceRef = field(
        default_factory=lambda: VersionedTraceRef("financial_command", "source-disposition", "1")
    )
    authority: TraceAuthorityProfile = field(default_factory=lambda: _CODE_AUTH)
    causality: TraceCausality = TraceCausality.MANIFEST

    def fold(self, parents: Sequence[TraceRecord]) -> TraceDecisionOutcome:
        upstream = any(
            p.record_type.value == "decision"
            and p.target_class is TraceTargetClass.FINANCIAL
            and p.result is TraceResult.AUTHORITATIVE
            for p in parents
        )
        command_guard = any(
            p.record_type.value == "decision"
            and p.assertion == JournalCommandPayloadTracePolicy().assertion
            and p.result is TraceResult.AUTHORITATIVE
            for p in parents
        )
        ok = upstream and command_guard
        return TraceDecisionOutcome(
            TraceResult.AUTHORITATIVE if ok else TraceResult.REJECTED,
            "financial_command_authorized" if ok else "financial_command_unauthorized",
        )


_REVIEWED_INTENT_READ_CHUNK = 1000


async def reviewed_intents_by_anchor(
    db: AsyncSession, *, user_id: UUID, anchor_ids: Collection[UUID]
) -> dict[UUID, EconomicIntent]:
    """Return the economic intent behind each statement posting anchor.

    A statement entry's anchor authorizes one disposition decision, whose candidate
    observation records the intent. An anchor of another kind (manual, system) has
    no intent and is left out.
    """
    wanted = sorted(set(anchor_ids), key=str)
    if not wanted:
        return {}
    scope = TraceScope.tenant(user_id)
    authorization = FinancialCommandAuthorizationTracePolicy()
    disposition = DispositionDecisionTracePolicy()
    decisions = trace_decision_projection(scope).subquery("posting_anchor_decisions")
    statement_anchor_ids: list[UUID] = []
    for start in range(0, len(wanted), _REVIEWED_INTENT_READ_CHUNK):
        statement_anchor_ids.extend(
            (
                await db.execute(
                    select(decisions.c.decision_id)
                    .where(decisions.c.decision_id.in_(wanted[start : start + _REVIEWED_INTENT_READ_CHUNK]))
                    .where(decisions.c.assertion_kind == authorization.assertion.kind)
                    .where(decisions.c.assertion_id == authorization.assertion.id)
                )
            )
            .scalars()
            .all()
        )
    repository = SqlTraceRecordRepository(
        db,
        TraceDecisionPolicyRegistry(
            (authorization, JournalCommandPayloadTracePolicy(), disposition, DispositionInvariantTracePolicy())
        ),
    )
    anchors = await repository.get_many(scope, statement_anchor_ids)
    upstream = await repository.get_many(scope, {p for anchor in anchors.values() for p in anchor.parent_ids})
    candidates = await repository.get_many(
        scope,
        {p for record in upstream.values() if record.assertion == disposition.assertion for p in record.parent_ids},
    )
    intents: dict[UUID, EconomicIntent] = {}
    for anchor_id, anchor in anchors.items():
        for parent_id in anchor.parent_ids:
            for record_id in upstream[parent_id].parent_ids:
                candidate = candidates.get(record_id)
                if candidate is not None and candidate.assertion.kind == "economic_intent":
                    intents[anchor_id] = EconomicIntent(candidate.assertion.id)
    return intents
