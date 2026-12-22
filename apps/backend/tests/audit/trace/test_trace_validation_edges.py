from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.audit import (
    Ratio,
    TraceAuthorityProfile,
    TraceCausality,
    TraceConfidenceProjection,
    TraceDecisionOutcome,
    TraceDecisionPolicyRegistry,
    TraceEmitter,
    TraceLineage,
    TraceRecord,
    TraceRecordCodec,
    TraceRecordValidationError,
    TraceResult,
    TraceScope,
    TraceTargetClass,
    VersionedTraceRef,
)
from src.audit.base.trace import current_heads
from tests.audit.trace.conftest import authority, decision_policy, observation

pytestmark = pytest.mark.no_db


@dataclass(frozen=True, slots=True)
class PermissivePolicy:
    result: TraceResult = TraceResult.AUTHORITATIVE
    causality: object = TraceCausality.DIRECT
    target_class: TraceTargetClass = TraceTargetClass.FINANCIAL
    assertion: VersionedTraceRef = VersionedTraceRef("promotion", "edge-policy", "v1")
    authority: TraceAuthorityProfile = authority()

    def fold(self, _parents: Sequence[TraceRecord]) -> TraceDecisionOutcome:
        return TraceDecisionOutcome(result=self.result, reason_code="edge")


def test_scope_refs_registry_codec_and_projection_fail_closed() -> None:
    policy, parent = decision_policy(), observation()
    kw = {
        "scope": parent.scope,
        "target": parent.target,
        "execution_id": parent.execution_id,
        "occurred_at": parent.occurred_at,
    }
    decision = TraceRecord.decision(policy=policy, parents=[parent], **kw)
    correction = observation(
        scope=parent.scope, target_version="v2", assertion_version="v2", supersedes_id=parent.record_id
    )
    assert decision.evidence_manifest_digest == hashlib.sha256(
        json.dumps([parent.content_digest], separators=(",", ":")).encode("utf-8")
    ).hexdigest() and current_heads([parent, decision, correction]) == [correction]

    payload = parent.wire_payload()
    missing = {k: v for k, v in payload.items() if k != "reason_code"}
    dup = observation(scope=parent.scope, target_id=parent.target.id, execution_id="second-measurement")
    with pytest.raises(TypeError, match="expects TraceRecord"):
        TraceRecordCodec.encode({})
    for fn, match in (
        (lambda: TraceScope(kind="tenant", id="opaque"), "scope kind"),
        (lambda: TraceScope.tenant("not-a-uuid"), "must be a UUID"),
        (lambda: VersionedTraceRef(kind="", id="id", version="v1"), "non-empty"),
        (lambda: VersionedTraceRef(kind="kind", id="x" * 201, version="v1"), "exceeds 200"),
        (lambda: TraceDecisionPolicyRegistry((policy, policy)), "unique"),
        (lambda: TraceDecisionPolicyRegistry().resolve(policy.assertion), "no registered"),
        (lambda: TraceRecord.decision(policy=PermissivePolicy(), parents=[], **kw), "at least one parent"),
        (lambda: TraceRecord.decision(policy=PermissivePolicy(), parents=[parent, parent], **kw), "unique"),
        (
            lambda: TraceRecord.decision(policy=PermissivePolicy(result=TraceResult.PASS), parents=[parent], **kw),
            "decision result",
        ),
        (
            lambda: TraceRecord.decision(policy=PermissivePolicy(causality="direct"), parents=[parent], **kw),
            "registered causality",
        ),
        (lambda: TraceRecordCodec.decode("{"), "valid JSON"),
        (lambda: TraceRecordCodec.decode("[]"), "must be an object"),
        (lambda: TraceRecordCodec.decode(json.dumps(missing)), "missing fields"),
        (lambda: TraceRecordCodec.decode(json.dumps({**payload, "schema_version": "2"})), "unsupported"),
        (
            lambda: TraceRecordCodec.decode(json.dumps({**payload, "content_digest": "0" * 64})),
            "content_digest mismatch",
        ),
        (lambda: TraceRecordCodec.decode(json.dumps({**payload, "record_id": str(uuid4())})), "record_id mismatch"),
        (
            lambda: TraceRecordCodec.decode(json.dumps({**payload, "record_type": "invalid"})),
            "invalid TraceRecord payload",
        ),
        (lambda: TraceConfidenceProjection("", "v1", (parent.lineage,)), "required"),
        (lambda: TraceConfidenceProjection("cohort", "v1", ()), "non-empty and unique"),
        (lambda: TraceConfidenceProjection("cohort", "v1", (parent.lineage, parent.lineage)), "non-empty and unique"),
        (lambda: TraceConfidenceProjection("cohort", "v1", (parent.lineage,)).evaluate([parent, dup]), "ambiguous"),
    ):
        with pytest.raises(TraceRecordValidationError, match=match):
            fn()
