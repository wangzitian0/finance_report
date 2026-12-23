"""Tests for multi-observation TraceRecord confidence combination and promotion fold."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from src.audit import (
    Ratio,
    TraceAuthorityProfile,
    TraceRecord,
    TraceRecordValidationError,
    TraceResult,
    TraceScope,
    TraceTargetClass,
    VersionedTraceRef,
    combine_independent_observation_scores,
    text_digest,
)
from src.extraction.extension.extraction_trace import (
    ExtractionInvariantTracePolicy,
    ExtractionPromotionTracePolicy,
)

pytestmark = pytest.mark.no_db


def _obs(*, score: str | None, reason_code: str, assertion_id: str) -> TraceRecord:
    user_id = uuid4()
    return TraceRecord.observation(
        scope=TraceScope.tenant(user_id),
        target=VersionedTraceRef("statement", "stmt-1", "v1"),
        target_class=TraceTargetClass.FINANCIAL,
        assertion=VersionedTraceRef("extraction", assertion_id, "1"),
        authority=TraceAuthorityProfile(
            package="extraction",
            tier="LLM-LED",
            proof_kind="invariant",
            provenance="live_llm",
            execution_stage="product.runtime",
            assertion_owner_digest=text_digest(f"extraction:{assertion_id}"),
            producer_version="1",
        ),
        result=TraceResult.PASS,
        execution_id=f"exec-{assertion_id}",
        evidence_manifest_digest=text_digest("doc-1"),
        occurred_at=datetime(2026, 12, 1, tzinfo=UTC),
        score=Ratio(Decimal(score)) if score is not None else None,
        reason_code=reason_code,
    )


def _passing_guard() -> TraceRecord:
    scope = TraceScope.tenant(uuid4())
    target = VersionedTraceRef("statement", "stmt-1", "v1")
    guard_obs = TraceRecord.observation(
        scope=scope,
        target=target,
        target_class=TraceTargetClass.FINANCIAL,
        assertion=VersionedTraceRef("invariant", "result-schema-and-digest", "1"),
        authority=TraceAuthorityProfile(
            package="extraction",
            tier="CODE-ONLY",
            proof_kind="exact",
            provenance="deterministic",
            execution_stage="product.runtime",
            assertion_owner_digest=text_digest("guard"),
            producer_version="1",
        ),
        result=TraceResult.PASS,
        execution_id="exec-guard",
        evidence_manifest_digest=text_digest("digest-1"),
        occurred_at=datetime(2026, 12, 1, tzinfo=UTC),
        score=Ratio(Decimal("1")),
        reason_code="result_schema_and_digest_valid",
    )
    return TraceRecord.decision(
        scope=scope,
        target=target,
        policy=ExtractionInvariantTracePolicy(),
        execution_id="exec-guard",
        occurred_at=datetime(2026, 12, 1, tzinfo=UTC),
        parents=(guard_obs,),
    )


def test_combine_independent_observation_scores_monotonic_and_invariant_gated() -> None:
    assert combine_independent_observation_scores([Ratio(Decimal("0.70"))]) == Ratio(Decimal("0.70"))
    assert combine_independent_observation_scores([Ratio(Decimal("0.70")), Ratio(Decimal("0.70"))]) == Ratio(
        Decimal("0.91")
    )
    assert combine_independent_observation_scores(
        [Ratio(Decimal("0.70")), Ratio(Decimal("0.70")), Ratio(Decimal("0.70"))]
    ) == Ratio(Decimal("0.973"))
    assert combine_independent_observation_scores(
        [Ratio(Decimal("0.90"))],
        hard_invariants_pass=False,
    ) == Ratio(Decimal("0"))
    with pytest.raises(TraceRecordValidationError):
        combine_independent_observation_scores([])


def test_extraction_promotion_policy_folds_multiple_caliber_observations() -> None:
    policy = ExtractionPromotionTracePolicy()
    obs_a = _obs(score="0.70", reason_code="extraction_balance_validated", assertion_id="header_summary")
    obs_b = _obs(score="0.70", reason_code="extraction_balance_validated", assertion_id="line_items")
    obs_bad = _obs(score="0.70", reason_code="extraction_review_required", assertion_id="page_checkpoints")
    guard = _passing_guard()

    single = policy.fold((obs_a, guard))
    assert single.result is TraceResult.REVIEW
    assert single.score == Ratio(Decimal("0.70"))

    dual = policy.fold((obs_a, obs_b, guard))
    assert dual.result is TraceResult.AUTHORITATIVE
    assert dual.reason_code == "extraction_promoted"
    assert dual.score == Ratio(Decimal("0.91"))

    conflicted = policy.fold((obs_a, obs_bad, guard))
    assert conflicted.result is TraceResult.REVIEW
    assert conflicted.reason_code == "extraction_requires_review"

    obs_unscored = _obs(
        score=None,
        reason_code="extraction_balance_validated",
        assertion_id="page_checkpoints",
    )
    unscored = policy.fold((obs_a, obs_b, obs_unscored, guard))
    assert unscored.result is TraceResult.REVIEW
    assert unscored.reason_code == "extraction_requires_review"
    assert unscored.score is None
