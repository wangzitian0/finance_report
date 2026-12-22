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
