"""The framework policy that a version 2 package document stores, for reading only.

The policy matrix that wrote these records is deleted (#3508). Nothing creates them: they describe stored
packages. Every field and default stays, because the trace decision of a trusted package is a digest of the
document as it was stored.
"""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel

from src.platform import default_list
from src.reporting.base.types import PersonalReportingFrameworkId


class FrameworkPolicyEvidenceAnchor(BaseModel):
    anchor_id: str
    anchor_type: str
    source_system: str
    source_id: str
    description: str | None = None


class FrameworkPolicyDecision(BaseModel):
    domain: str
    recognition: str | None = None
    measurement: str | None = None
    classification: str | None = None
    presentation: str | None = None
    disclosure: str | None = None
    line_mappings: dict[str, str]
    evidence_anchors: list[FrameworkPolicyEvidenceAnchor] = default_list()
    provenance: str = "deterministic_matrix"
    review_state: str = "accepted"
    policy_field_name: str = "framework_policy_decision"
    accepted_value: str | None = None


class FrameworkPolicyGap(BaseModel):
    code: str
    fact_id: str
    domain: str
    instrument_type: str
    blocker: bool
    reason: str
    remediation: str
    evidence_anchors: list[FrameworkPolicyEvidenceAnchor] = default_list()


class FrameworkPolicyResult(BaseModel):
    result_id: str
    framework_id: PersonalReportingFrameworkId
    matrix_version: str
    report_period_start: date
    report_period_end: date
    generated_at: date
    required_statements: list[str]
    decisions: list[FrameworkPolicyDecision]
    gaps: list[FrameworkPolicyGap] = default_list()


__all__ = [
    "FrameworkPolicyDecision",
    "FrameworkPolicyEvidenceAnchor",
    "FrameworkPolicyGap",
    "FrameworkPolicyResult",
]
