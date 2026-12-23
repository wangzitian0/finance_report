from copy import deepcopy
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.extraction.orm.layer2 import AssetType
from src.pricing import ManualValuationComponentType
from src.reporting.extension.framework_policy import (
    _find_rule,
    _manual_domain_and_instrument,
    _position_domain_and_instrument,
    _result_id,
    _rule,
    derive_framework_policy_result,
    get_framework_policy_matrix,
)
from src.schemas.reporting import (
    FrameworkPolicyDecision,
    FrameworkPolicyEvidenceAnchor,
    FrameworkPolicyFact,
    FrameworkPolicyMatrix,
    FrameworkPolicyResult,
    PersonalReportingFrameworkId,
    PolicyDimension,
    PolicyFactDomain,
    PolicyProvenance,
    PolicyReviewState,
)

pytestmark = pytest.mark.no_db

_PERIOD = {"report_period_start": date(2026, 5, 1), "report_period_end": date(2026, 5, 31)}


def _anchor(identifier: str = "statement:dbs-2026-05") -> FrameworkPolicyEvidenceAnchor:
    return FrameworkPolicyEvidenceAnchor(
        anchor_id=identifier,
        anchor_type="source_record",
        source_system="test_fixture",
        source_id=identifier,
        description="Fixture source evidence",
    )


def _fact(
    domain: PolicyFactDomain, *, instrument_type: str = "fixture", fact_id: str | None = None
) -> FrameworkPolicyFact:
    return FrameworkPolicyFact(
        fact_id=fact_id or f"fact-{domain.value}",
        domain=domain,
        instrument_type=instrument_type,
        amount=Decimal("100.00"),
        currency="SGD",
        event_date=date(2026, 5, 31),
        anchors=[_anchor(f"source:{domain.value}")],
    )


def test_policy_schema_validation_errors() -> None:
    with pytest.raises(ValidationError, match="missing required policy dimensions"):
        FrameworkPolicyDecision(
            domain=PolicyFactDomain.CASH,
            recognition="Recognize.",
            measurement="Measure.",
            classification="Cash.",
            presentation="BS cash.",
            disclosure=None,
            line_mappings={"balance_sheet": "assets.cash_and_cash_equivalents"},
            evidence_anchors=[_anchor()],
        )
    incomplete = FrameworkPolicyDecision.model_construct(
        domain=PolicyFactDomain.CASH,
        recognition="R.",
        measurement="M.",
        classification="C.",
        presentation="P.",
        disclosure=None,
        line_mappings={"balance_sheet": "assets.cash"},
    )
    bad_decision = FrameworkPolicyDecision(
        domain=PolicyFactDomain.CASH,
        recognition="R.",
        measurement="M.",
        classification="C.",
        presentation="P.",
        disclosure="D.",
        line_mappings={"balence_sheet": "assets.cash_and_cash_equivalents"},
        evidence_anchors=[_anchor()],
    )
    bad_rule = _rule(
        domain=PolicyFactDomain.CASH,
        supported_instrument_types=["cash"],
        recognition="R.",
        measurement="M.",
        classification="C.",
        presentation="P.",
        disclosure="D.",
        line_mappings={"balence_sheet": "assets.cash_and_cash_equivalents"},
        required_evidence=[],
        disclosure_requirements=[],
        blocker_conditions=[],
    )
    assert bad_rule.required_evidence == bad_rule.disclosure_requirements == bad_rule.blocker_conditions == []
    with pytest.raises(ValidationError, match="unknown statement target 'balence_sheet'"):
        FrameworkPolicyMatrix(framework_id=PersonalReportingFrameworkId.US_GAAP_LIKE, version="test", rules=[bad_rule])
    for kwargs, match in (
        ({"framework_id": PersonalReportingFrameworkId.US_GAAP_LIKE, "decisions": [incomplete]}, "cash.disclosure"),
        ({"framework_id": "cn_cas_like", "decisions": []}, None),
        (
            {"framework_id": PersonalReportingFrameworkId.US_GAAP_LIKE, "decisions": [bad_decision]},
            "unknown statement target",
        ),
    ):
        with pytest.raises(ValidationError, match=match):
            FrameworkPolicyResult(
                result_id="policy-result:test",
                matrix_version="test",
                generated_at=date(2026, 6, 1),
                required_statements=["balance_sheet"],
                **_PERIOD,
                **kwargs,
            )


def test_policy_derivation_determinism_and_gaps() -> None:
    facts = [
        _fact(PolicyFactDomain.CASH),
        _fact(PolicyFactDomain.LISTED_SECURITY, instrument_type="listed_equity"),
        _fact(PolicyFactDomain.FX, instrument_type="fx_transaction"),
    ]
    original = deepcopy([f.model_dump(mode="json") for f in facts])
    first = derive_framework_policy_result(PersonalReportingFrameworkId.US_GAAP_LIKE, facts=facts, **_PERIOD)
    second = derive_framework_policy_result(PersonalReportingFrameworkId.US_GAAP_LIKE, facts=facts, **_PERIOD)
    assert [f.model_dump(mode="json") for f in facts] == original
    assert first == second
    assert first.gaps == []
    assert {d.provenance for d in first.decisions} == {PolicyProvenance.DETERMINISTIC_MATRIX}
    assert {d.review_state for d in first.decisions} == {PolicyReviewState.ACCEPTED}

    base_d = first.decisions[0]
    base_id = _result_id(
        PersonalReportingFrameworkId.US_GAAP_LIKE, matrix_version="1.0", decisions=[base_d], gaps=[], **_PERIOD
    )
    assert base_id != _result_id(
        PersonalReportingFrameworkId.US_GAAP_LIKE,
        matrix_version="1.0",
        decisions=[base_d.model_copy(update={"presentation": "Changed."})],
        gaps=[],
        **_PERIOD,
    )
    assert base_id != _result_id(
        PersonalReportingFrameworkId.US_GAAP_LIKE, matrix_version="1.1", decisions=[base_d], gaps=[], **_PERIOD
    )

    gap_res = derive_framework_policy_result(
        PersonalReportingFrameworkId.US_GAAP_LIKE,
        facts=[_fact(PolicyFactDomain.LISTED_SECURITY, instrument_type="private_token", fact_id="fact-private-token")],
        **_PERIOD,
    )
    assert gap_res.decisions == [] and len(gap_res.gaps) == 1
    gap = gap_res.gaps[0]
    assert (gap.code, gap.blocker, gap.fact_id) == ("unsupported_policy_domain", True, "fact-private-token")
    assert "market value" not in gap.remediation.lower()
