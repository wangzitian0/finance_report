from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from src.audit import (
    Ratio,
    TraceAuthorityProfile,
    TraceCausality,
    TraceDecisionOutcome,
    TraceDecisionPolicyRegistry,
    TraceEmitter,
    TraceRecord,
    TraceRecordValidationError,
    TraceResult,
    TraceScope,
    TraceTargetClass,
    VersionedTraceRef,
)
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


def _construct_from(record: TraceRecord, **overrides) -> TraceRecord:
    values = {
        f: getattr(record, f)
        for f in (
            "record_type",
            "scope",
            "target",
            "target_class",
            "assertion",
            "authority",
            "result",
            "execution_id",
            "causality",
            "evidence_manifest_digest",
            "occurred_at",
            "parent_ids",
            "supersedes_id",
            "score",
            "reason_code",
        )
    }
    values.update(overrides)
    return TraceRecord._construct(**values)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"assertion_owner_digest": "not-a-digest"}, "lowercase sha256"),
        ({"execution_stage": "unknown.stage"}, "not registered"),
        ({"provenance": "unregistered"}, "provenance must"),
        ({"tier": "LLM-LED", "proof_kind": "eval", "provenance": "deterministic"}, "cannot claim deterministic"),
        ({"tier": "CODE-ONLY", "provenance": "live_llm"}, "cannot claim live_llm"),
        ({"execution_stage": "manual.adjudication"}, "reserved"),
    ],
)
def test_authority_profile_rejects_unregistered_combinations(kwargs: dict, message: str) -> None:
    values = {
        "package": "audit",
        "tier": "CODE-ONLY",
        "proof_kind": "exact",
        "provenance": "deterministic",
        "execution_stage": "github_ci.merge_authority",
        "assertion_owner_digest": "a" * 64,
        "producer_version": "test@1",
    }
    values.update(kwargs)
    with pytest.raises(TraceRecordValidationError, match=message):
        TraceAuthorityProfile(**values)


def test_scope_refs_registry_and_decision_fail_closed() -> None:
    policy, parent = decision_policy(), observation()
    kw = {
        "scope": parent.scope,
        "target": parent.target,
        "execution_id": parent.execution_id,
        "occurred_at": parent.occurred_at,
    }
    decision = TraceRecord.decision(policy=policy, parents=[parent], **kw)
    assert (
        decision.evidence_manifest_digest
        == hashlib.sha256(json.dumps([parent.content_digest], separators=(",", ":")).encode("utf-8")).hexdigest()
    )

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
    ):
        with pytest.raises(TraceRecordValidationError, match=match):
            fn()


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"scope": "tenant"}, "scope must"),
        ({"target_class": "financial"}, "target_class must"),
        ({"result": TraceResult.AUTHORITATIVE}, "OBSERVATION requires"),
        ({"causality": TraceCausality.DIRECT}, "OBSERVATION requires"),
        ({"record_type": "unknown"}, "unknown TraceRecord type"),
        ({"evidence_manifest_digest": "bad"}, "lowercase sha256"),
        ({"occurred_at": datetime(2026, 7, 17)}, "timezone-aware"),
        ({"score": Decimal("1")}, "audit Ratio"),
        ({"score": Ratio(Decimal("2"))}, "within"),
    ],
)
def test_record_constructor_rejects_invalid_structural_values(overrides: dict, message: str) -> None:
    with pytest.raises(TraceRecordValidationError, match=message):
        _construct_from(observation(), **overrides)


async def test_emitter_appends_every_record() -> None:
    records = (observation(), observation())
    repository = AsyncMock()
    repository.append.side_effect = lambda record: record
    assert await TraceEmitter(repository).emit_many(records) == records
