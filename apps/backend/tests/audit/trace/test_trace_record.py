from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.audit import (
    TraceAuthorityProfile,
    TraceRecordValidationError,
)
from tests.audit.trace.conftest import authority, observation

pytestmark = pytest.mark.no_db


def test_audit_trace_record_1_and_2_identity_closed_fields_and_authority_matrix() -> None:
    record = observation()
    same_instant = observation(
        scope=record.scope, occurred_at=datetime(2026, 7, 17, 8, tzinfo=timezone(timedelta(hours=8)))
    )
    manual = TraceAuthorityProfile(
        package="operator",
        tier="CODE-LED",
        proof_kind="exact",
        provenance="manual",
        execution_stage="manual.adjudication",
        assertion_owner_digest="c" * 64,
        producer_version="operator-review@1",
    )
    payload = record.semantic_payload()
    assert (
        payload["score"],
        len(record.content_digest),
        same_instant.record_id,
        manual.tier,
    ) == ("1", 64, record.record_id, "CODE-LED")
    # The record is closed: it has no generic payload or metadata map that could carry financial values.
    assert set(payload) == {
        "assertion",
        "authority",
        "causality",
        "evidence_manifest_digest",
        "execution_id",
        "occurred_at",
        "parent_ids",
        "reason_code",
        "record_type",
        "result",
        "schema_version",
        "scope",
        "score",
        "supersedes_id",
        "target",
        "target_class",
    }

    for fn, match in (
        (lambda: authority(tier="LLM-ONLY", proof_kind="exact"), "proof_kind"),
        (lambda: authority(provenance="manual", stage="github_ci.merge_authority"), "manual.adjudication"),
        (
            lambda: TraceAuthorityProfile(
                package="operator",
                tier="HU",
                proof_kind="evidence",
                provenance="manual",
                execution_stage="manual.adjudication",
                assertion_owner_digest="c" * 64,
                producer_version="operator-review@1",
            ),
            "unknown authority tier",
        ),
    ):
        with pytest.raises(TraceRecordValidationError, match=match):
            fn()
