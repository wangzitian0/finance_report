"""TraceRecord projection for the statement source-to-fact boundary."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from functools import partial
from types import MappingProxyType
from uuid import UUID

from src.audit import (
    DeclarativeTracePolicy,
    Ratio,
    TraceAuthorityProfile,
    TraceCausality,
    TraceDecisionOutcome,
    TraceDecisionPolicyRegistry,
    TraceEmitter,
    TraceLineage,
    TraceRecord,
    TraceResult,
    TraceScope,
    TraceTargetClass,
    VersionedTraceRef,
    combine_independent_observation_scores,
    text_digest,
)
from src.extraction.base.result import ExtractionCaliber, ExtractionMethod, StatementExtractionResult
from src.extraction.base.validation import (
    CHANNEL_RELIABILITY_BALANCE_EQUATION,
    CHANNEL_RELIABILITY_SPLIT_META,
    HIGH_CONFIDENCE_AUTO_APPROVE_THRESHOLD,
)
from src.extraction.extension.disposition_trace import (
    DispositionDecisionTracePolicy,
    DispositionInvariantTracePolicy,
    FinancialCommandAuthorizationTracePolicy,
    JournalCommandPayloadTracePolicy,
)
from src.extraction.extension.reviewed_statement_envelope import reviewed_envelope_trace_policies


def _authority(*, tier: str, proof_kind: str, provenance: str, producer_version: str) -> TraceAuthorityProfile:
    return TraceAuthorityProfile(
        package="extraction",
        tier=tier,
        proof_kind=proof_kind,
        provenance=provenance,
        execution_stage="product.runtime",
        assertion_owner_digest=text_digest(f"extraction:{tier}:{proof_kind}:v1"),
        producer_version=producer_version,
    )


_CODE_AUTH = _authority(tier="CODE-ONLY", proof_kind="exact", provenance="deterministic", producer_version="1")


@dataclass(frozen=True, slots=True)
class ExtractionInvariantTracePolicy(DeclarativeTracePolicy):
    assertion: VersionedTraceRef = field(
        default_factory=lambda: VersionedTraceRef(kind="invariant", id="extraction-result-integrity", version="1")
    )
    authority: TraceAuthorityProfile = field(default_factory=lambda: _CODE_AUTH)
    pass_reason: str = "result_integrity_satisfied"
    fail_reason: str = "result_integrity_failed"
    with_unit_score: bool = True


@dataclass(frozen=True, slots=True)
class ExtractionPromotionTracePolicy(DeclarativeTracePolicy):
    assertion: VersionedTraceRef = field(
        default_factory=lambda: VersionedTraceRef(kind="promotion", id="statement-extraction-promotion", version="1")
    )
    authority: TraceAuthorityProfile = field(default_factory=lambda: _CODE_AUTH)
    causality: TraceCausality = TraceCausality.MANIFEST

    def fold(self, parents: Sequence[TraceRecord]) -> TraceDecisionOutcome:
        observations = [item for item in parents if item.reason_code.startswith("extraction_")]
        guard = next((item for item in parents if item.reason_code == "result_integrity_satisfied"), None)
        scores = [item.score for item in observations if item.score is not None]
        all_scored = bool(observations) and len(scores) == len(observations)
        all_validated = bool(
            all_scored
            and all(
                item.reason_code == "extraction_balance_validated" and item.result is TraceResult.PASS
                for item in observations
            )
        )
        guard_ok = guard is not None and guard.result is TraceResult.AUTHORITATIVE
        combined_score = combine_independent_observation_scores(scores) if all_scored else None
        authoritative = bool(
            all_validated
            and guard_ok
            and combined_score is not None
            and combined_score.value * 100 >= HIGH_CONFIDENCE_AUTO_APPROVE_THRESHOLD
        )
        return TraceDecisionOutcome(
            result=TraceResult.AUTHORITATIVE if authoritative else TraceResult.REVIEW,
            reason_code="extraction_promoted" if authoritative else "extraction_requires_review",
            score=combined_score,
        )


def extraction_trace_policy_registry() -> TraceDecisionPolicyRegistry:
    return TraceDecisionPolicyRegistry(
        policies=(
            ExtractionInvariantTracePolicy(),
            ExtractionPromotionTracePolicy(),
            DispositionInvariantTracePolicy(),
            DispositionDecisionTracePolicy(),
            *reviewed_envelope_trace_policies(),
            JournalCommandPayloadTracePolicy(),
            FinancialCommandAuthorizationTracePolicy(),
        )
    )


_CALIBER_CHANNEL_WEIGHTS: dict[ExtractionCaliber, Decimal] = {
    ExtractionCaliber.HEADER_SUMMARY: CHANNEL_RELIABILITY_SPLIT_META,
    ExtractionCaliber.LINE_ITEMS: CHANNEL_RELIABILITY_BALANCE_EQUATION,
    ExtractionCaliber.PAGE_CHECKPOINTS: Decimal("0.55"),
    ExtractionCaliber.TARGETED_PAGE: Decimal("0.70"),
}


def _observation_for_result(
    res: StatementExtractionResult,
    *,
    scope: TraceScope,
    execution_id: str,
    occurred_at: datetime,
    score: Decimal,
    reason_code: str,
) -> TraceRecord:
    target = VersionedTraceRef("statement_extraction_result", str(res.result_id), res.content_digest)
    tier, proof, prov = {
        ExtractionMethod.DETERMINISTIC: ("CODE-ONLY", "exact", "deterministic"),
        ExtractionMethod.LIVE_LLM: ("LLM-LED", "invariant", "live_llm"),
        ExtractionMethod.GOLDEN_FIXTURE: ("CODE-LED", "property", "golden_fixture@extraction"),
    }[res.provenance.method]
    return TraceRecord.observation(
        scope=scope,
        target=target,
        target_class=TraceTargetClass.FINANCIAL,
        assertion=VersionedTraceRef("extraction", f"{res.source_type.value}:{res.caliber.value}", res.producer_version),
        authority=_authority(tier=tier, proof_kind=proof, provenance=prov, producer_version=res.producer_version),
        result=TraceResult.PASS,
        execution_id=execution_id,
        evidence_manifest_digest=res.source_content_digest,
        occurred_at=occurred_at,
        score=Ratio(score),
        reason_code=reason_code,
    )


def build_multi_caliber_extraction_traces(
    result: StatementExtractionResult,
    *,
    user_id: UUID,
    execution_id: str,
    occurred_at: datetime,
    caliber_results: Sequence[StatementExtractionResult] = (),
    supersedes: Mapping[TraceLineage, UUID | None] = MappingProxyType({}),
) -> tuple[tuple[TraceRecord, ...], TraceRecord, dict[UUID, TraceRecord]]:
    """Build TraceRecords for multi-caliber observations folded monotonically into one promotion decision."""
    scope = TraceScope.tenant(user_id)
    target = VersionedTraceRef("statement_extraction_result", str(result.result_id), result.content_digest)
    validated = result.balance_validated is True and not result.missing_required_facts and not result.review_reasons
    obs_reason = "extraction_balance_validated" if validated else "extraction_review_required"

    result_obs = _observation_for_result(
        result,
        scope=scope,
        execution_id=execution_id,
        occurred_at=occurred_at,
        score=result.confidence,
        reason_code="reconciled_extraction_snapshot" if caliber_results else obs_reason,
    )
    caliber_obs_by_result_id: dict[UUID, TraceRecord] = {}
    caliber_observations: list[TraceRecord] = []
    for cal_res in caliber_results:
        weight = _CALIBER_CHANNEL_WEIGHTS.get(cal_res.caliber, Decimal("0.50"))
        cal_obs = _observation_for_result(
            cal_res,
            scope=scope,
            execution_id=execution_id,
            occurred_at=occurred_at,
            score=weight if validated else min(weight, cal_res.confidence),
            reason_code=obs_reason,
        )
        caliber_obs_by_result_id[cal_res.result_id] = cal_obs
        caliber_observations.append(cal_obs)

    integrity_obs = TraceRecord.observation(
        scope=scope,
        target=target,
        target_class=TraceTargetClass.FINANCIAL,
        assertion=VersionedTraceRef("invariant", "result-schema-and-digest", "1"),
        authority=_CODE_AUTH,
        result=TraceResult.PASS,
        execution_id=execution_id,
        evidence_manifest_digest=result.content_digest,
        occurred_at=occurred_at,
        score=Ratio(Decimal("1")),
        reason_code="result_schema_and_digest_valid",
    )
    integrity_policy, promotion_policy = ExtractionInvariantTracePolicy(), ExtractionPromotionTracePolicy()
    integrity_dec = TraceRecord.decision(
        scope=scope,
        target=target,
        policy=integrity_policy,
        execution_id=execution_id,
        occurred_at=occurred_at,
        parents=(integrity_obs,),
        supersedes_id=supersedes.get(TraceLineage.from_refs(target, integrity_policy.assertion)),
    )
    promotion_parents = (*caliber_observations, integrity_dec) if caliber_observations else (result_obs, integrity_dec)
    promotion_dec = TraceRecord.decision(
        scope=scope,
        target=target,
        policy=promotion_policy,
        execution_id=execution_id,
        occurred_at=occurred_at,
        parents=promotion_parents,
        supersedes_id=supersedes.get(TraceLineage.from_refs(target, promotion_policy.assertion)),
    )
    all_records = (*caliber_observations, result_obs, integrity_obs, integrity_dec, promotion_dec)
    return all_records, result_obs, caliber_obs_by_result_id


async def emit_extraction_traces(
    emitter: TraceEmitter,
    result: StatementExtractionResult,
    *,
    user_id: UUID,
    statement_id: UUID,
    occurred_at: datetime,
    caliber_results: Sequence[StatementExtractionResult] = (),
) -> tuple[TraceRecord, dict[UUID, TraceRecord]]:
    """Record the reading. A file that was removed and comes back is read as before, for another statement."""
    build = partial(
        build_multi_caliber_extraction_traces,
        result,
        user_id=user_id,
        execution_id=f"statement:{statement_id}:result:{result.result_id}",
        occurred_at=occurred_at,
        caliber_results=caliber_results,
    )
    await emitter.emit_after_earlier(lambda supersedes: build(supersedes=supersedes)[0])
    _, result_observation, caliber_observations = build()
    return result_observation, caliber_observations


def build_extraction_trace_records(
    result: StatementExtractionResult, *, user_id: UUID, execution_id: str, occurred_at: datetime
) -> tuple[TraceRecord, ...]:
    records, _, _ = build_multi_caliber_extraction_traces(
        result,
        user_id=user_id,
        execution_id=execution_id,
        occurred_at=occurred_at,
    )
    return records
