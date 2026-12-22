from __future__ import annotations

import ast
import copy
import json
import typing
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import BaseModel, ValidationError

import src.reporting.extension.framework_report as framework_report_mod
import src.reporting.extension.income_statement as income_statement_mod
import src.reporting.extension.package_document as package_document_mod
from src.audit import (
    Money,
    TraceAuthorityProfile,
    TraceCausality,
    TraceDecisionOutcome,
    TraceDecisionRef,
    TraceRecord,
    TraceRecordValidationError,
    TraceResult,
    TraceScope,
    TraceTargetClass,
    VersionedTraceRef,
)
from src.config import settings
from src.extraction import StatementSourceType
from src.ledger import AccountType, Entry, post_entry
from src.reporting import personal_report_package_decision_ref, personal_report_package_target
from src.reporting.base.cash_flow_types import CashFlowBridge
from src.reporting.base.package_contribution import PackageCashInputs, PackageSectionContribution
from src.reporting.base.package_decision import PackageReadinessDecisionPolicy
from src.reporting.extension.balance_sheet import generate_balance_sheet as real_generate_balance_sheet
from src.reporting.extension.package_document import (
    PackageAssembler,
    _cash_inputs_from_contributions,
    _package_notes,
    _package_statement_disposition_policy,
    _policy_blockers,
    _section_invariant_blockers,
    _valuation_section_contribution,
    current_package_readiness,
)
from src.reporting.extension.report_traceability import (
    build_personal_report_package_traceability_payload as real_build_traceability,
)
from src.schemas.reporting import (
    BalanceSheetResponse,
    PersonalReportPackageDocument,
    PersonalReportPackageDocumentLifecycle,
    PersonalReportPackageInputCoverage,
    PersonalReportPackageReadinessState,
)
from tests.reporting._report_fixtures import seed_accounts


class _InputPolicy:
    assertion = VersionedTraceRef("ledger_authority", "fixture", "1")
    authority = TraceAuthorityProfile(
        package="ledger",
        tier="CODE-ONLY",
        proof_kind="exact",
        provenance="deterministic",
        execution_stage="product.runtime",
        assertion_owner_digest="a" * 64,
        producer_version="1",
    )
    causality = TraceCausality.DIRECT
    target_class = TraceTargetClass.FINANCIAL

    def fold(self, parents):
        return TraceDecisionOutcome(TraceResult.AUTHORITATIVE, "fixture_authorized")


def _obs(*, scope, target, reason_code: str = "fixture_input"):
    return TraceRecord.observation(
        scope=scope,
        target=target,
        target_class=TraceTargetClass.FINANCIAL,
        assertion=VersionedTraceRef("invariant", reason_code, "1"),
        authority=_InputPolicy.authority,
        result=TraceResult.PASS,
        execution_id="package-fixture",
        evidence_manifest_digest="b" * 64,
        occurred_at=datetime(2026, 7, 18, tzinfo=UTC),
        score=None,
        reason_code=reason_code,
    )


def test_reporting_package_document_3_trust_is_one_trace_decision_fold() -> None:
    scope, input_t, pkg_t = (
        TraceScope.tenant(uuid4()),
        VersionedTraceRef("journal_command", "entry-1", "1"),
        VersionedTraceRef("personal_report_package", "snapshot-1", "c" * 64),
    )
    in_obs = _obs(scope=scope, target=input_t)
    in_dec = TraceRecord.decision(
        scope=scope,
        target=input_t,
        policy=_InputPolicy(),
        execution_id=in_obs.execution_id,
        occurred_at=in_obs.occurred_at,
        parents=(in_obs,),
    )
    sec_obs = _obs(scope=scope, target=pkg_t, reason_code="package_sections_valid")
    dec = TraceRecord.decision(
        scope=scope,
        target=pkg_t,
        policy=PackageReadinessDecisionPolicy(),
        execution_id="package-fixture",
        occurred_at=sec_obs.occurred_at,
        parents=(sec_obs, in_dec),
    )
    assert dec.result is TraceResult.AUTHORITATIVE and dec.parent_ids == tuple(
        sorted((sec_obs.record_id, in_dec.record_id), key=str)
    )

    p_start, p_end = date(2025, 1, 1), date(2025, 12, 31)
    sections = SimpleNamespace(
        balance_sheet=SimpleNamespace(
            is_balanced=False,
            equation_delta=Decimal("1.00"),
            net_income=Decimal("25.00"),
            as_of_date=p_end,
            currency="SGD",
            opening_balance_warnings=[],
            portfolio_warnings=[],
        ),
        income_statement=SimpleNamespace(
            net_income=Decimal("24.00"), start_date=p_start, end_date=p_end, currency="SGD"
        ),
        cash_flow=SimpleNamespace(
            start_date=p_start,
            end_date=p_end,
            currency="SGD",
            proof_state="proven",
            proof_reasons=[],
            cash_bridge=CashFlowBridge(
                classified_activity=Decimal("5.00"),
                unclassified_cash=Decimal("0.00"),
                fx_effect=Decimal("0.00"),
                cash_delta=Decimal("4.00"),
                reconciles=False,
            ),
            summary=SimpleNamespace(
                beginning_cash=Decimal("10.00"), net_cash_flow=Decimal("5.00"), ending_cash=Decimal("14.00")
            ),
        ),
        investment_performance=SimpleNamespace(
            period_start=p_start,
            period_end=p_end,
            as_of_date=p_end,
            currency="SGD",
            holdings=[SimpleNamespace()],
            data_freshness=SimpleNamespace(stale=False),
        ),
        annualized_income_long_term=SimpleNamespace(
            as_of_date=p_end,
            income=SimpleNamespace(currency="USD"),
            restricted_fair_value_total_currency="USD",
            restricted_fair_value_total_excludes=["Employer RSU (HKD 1,000.00)"],
        ),
    )
    blockers = lambda c=(): _section_invariant_blockers(
        sections,
        cumulative_net_income=Decimal("25.00"),
        period_net_income=Decimal("25.00"),
        start_date=p_start,
        end_date=p_end,
        as_of_date=p_end,
        currency="SGD",
        contributions=c,
        cash_inputs=PackageCashInputs.missing(),
    )
    b_auth = blockers((SimpleNamespace(is_authoritative=True, section_ids=("balance_sheet",)),))
    assert (
        PackageAssembler._readiness(
            policy=SimpleNamespace(gaps=[]),
            coverage=PersonalReportPackageInputCoverage(manifest_decision_count=1, authoritative_input_count=1),
            section_blockers=b_auth,
        ).state
        is PersonalReportPackageReadinessState.BLOCKED
    )
    assert {b.code for b in b_auth} == {
        "balance_sheet_equation_failed",
        "cash_flow_bridge_failed",
        "cash_flow_rollforward_failed",
        "investment_contribution_missing",
        "section_currency_mismatch",
        "statement_net_income_mismatch",
        "cash_balance_input_missing",
        "restricted_holding_fx_unavailable",
    }
    assert "cash_balance_input_missing" not in {b.code for b in blockers()}

    sections.balance_sheet.opening_balance_warnings, sections.balance_sheet.portfolio_warnings = [{}], [{}]
    sections.investment_performance.data_freshness.stale, sections.investment_performance.as_of_date = True, p_start
    assert {
        "investment_market_data_stale",
        "opening_balance_missing",
        "portfolio_value_incomplete",
        "section_period_mismatch",
    } <= {b.code for b in blockers()}
    sections.cash_flow.proof_state, sections.cash_flow.proof_reasons = (
        "unproven",
        ["cash_event_classification_ambiguous"],
    )
    assert "cash_event_classification_ambiguous" not in {b.code for b in blockers()}
    assert "cash_event_classification_ambiguous" in {
        b.code for b in blockers((SimpleNamespace(is_authoritative=False, section_ids=("cash_flow",)),))
    }
    sections.cash_flow.proof_reasons = ["opening_coverage_starts_after_period"]
    assert next(
        b
        for b in blockers((SimpleNamespace(is_authoritative=True, section_ids=("cash_flow",)),))
        if b.code == "opening_coverage_starts_after_period"
    ).reason.startswith("Your statements start after the first day of this period.")

    sections.cash_flow.cash_bridge.opening_gap_months = ["2026-02", "2026-03"]
    gap_blocker = next(b for b in blockers() if b.code == "statement_continuity_gap")
    assert (gap_blocker.count, gap_blocker.action_href) == (2, "/upload?month=2026-02")


def test_reporting_2466_1_proof_reasons_cash_inputs_and_contributions() -> None:
    from src.reporting.extension import cash_flow as cash_flow_module
    from src.reporting.extension.cash_flow import (
        CASH_FLOW_PROOF_REASON_TEXT,
        CASH_FLOW_UNPROVEN_FALLBACK_TEXT,
        cash_flow_proof_reason_text,
    )

    emitted = {
        n.args[0].value
        for n in ast.walk(ast.parse(Path(cash_flow_module.__file__).read_text(encoding="utf-8")))
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "add"
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == "proof_reasons"
        and n.args
        and isinstance(n.args[0], ast.Constant)
    }
    assert len(emitted) >= 6 and emitted == set(CASH_FLOW_PROOF_REASON_TEXT)
    texts = [cash_flow_proof_reason_text(c) for c in sorted(emitted)]
    assert (
        CASH_FLOW_UNPROVEN_FALLBACK_TEXT not in texts
        and len(set(texts)) == len(texts)
        and cash_flow_proof_reason_text("unknown_reason") == CASH_FLOW_UNPROVEN_FALLBACK_TEXT
    )

    missing = PackageCashInputs.missing()
    assert (
        not missing.is_complete
        and missing.account_ids == frozenset()
        and missing.reason_code == "cash_balance_input_missing"
    )
    for kw, m in (
        ({"account_ids": frozenset({uuid4()}), "input_refs": ("statement_result:fixture",)}, "exact input ref"),
        ({"account_ids": frozenset(), "input_refs": ()}, "at least one account"),
        (
            {"account_ids": frozenset(), "input_refs": ("",), "reason_code": "cash_balance_input_missing"},
            "cannot be blank",
        ),
    ):
        with pytest.raises(ValueError, match=m):
            PackageCashInputs(**kw)

    dec = TraceDecisionRef(
        decision_id=uuid4(),
        target=VersionedTraceRef("journal_command", "entry-1", "1"),
        assertion=VersionedTraceRef("ledger_authority", "posted", "1"),
    )
    for st in (
        {"section_ids": (), "state": "unproven", "decision": None, "reason_code": "m"},
        {
            "section_ids": ("balance_sheet",),
            "state": "unproven",
            "decision": None,
            "reason_code": "m",
            "input_refs": (),
        },
        {"section_ids": ("balance_sheet",), "state": "authoritative", "decision": None, "reason_code": None},
        {"section_ids": ("balance_sheet",), "state": "unproven", "decision": None, "reason_code": None},
        {"section_ids": ("balance_sheet",), "state": "unproven", "decision": dec, "reason_code": "m"},
    ):
        with pytest.raises(ValueError):
            PackageSectionContribution(
                contribution_type="ledger_command",
                payload=object(),
                input_refs=st.pop("input_refs", ("journal_entry:entry-1",)),
                **st,
            )

    assert _valuation_section_contribution(
        SimpleNamespace(
            input_refs=(),
            lineage_id=None,
            subject=SimpleNamespace(kind=SimpleNamespace(value="security"), key="ACME"),
            state="unproven",
            decision=None,
            reason_code="missing",
        )
    ).input_refs == ("valuation:security:ACME",)
    ci = _cash_inputs_from_contributions(
        (
            PackageSectionContribution(
                contribution_type="statement_source",
                section_ids=("balance_sheet",),
                payload=SimpleNamespace(
                    source_result=SimpleNamespace(source_type=StatementSourceType.BANK), account_id=None
                ),
                state="unproven",
                decision=None,
                input_refs=("statement:bank-1",),
                reason_code="missing",
            ),
        )
    )
    assert (ci.reason_code, ci.input_refs) == ("cash_balance_input_unproven", ("statement:bank-1",))
    assert [
        (b.code, b.count)
        for b in _policy_blockers(
            SimpleNamespace(
                gaps=[
                    SimpleNamespace(blocker=True, code="unsupported_policy_domain"),
                    SimpleNamespace(blocker=False, code="non_blocking_gap"),
                ]
            )
        )
    ] == [("unsupported_policy_domain", 1)]
