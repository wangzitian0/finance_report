from __future__ import annotations

import ast
import copy
import json
import typing
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError

import src.reporting.extension.framework_report as framework_report_mod
import src.reporting.extension.income_statement as income_statement_mod
import src.reporting.extension.package_document as package_document_mod
from src.audit import Money
from src.ledger import AccountType, Entry, post_entry
from src.reporting.base.cash_flow_types import CashFlowBridge
from src.reporting.base.package_contribution import PackageCashInputs, PackageSectionContribution
from src.reporting.extension.balance_sheet import generate_balance_sheet as real_generate_balance_sheet
from src.reporting.extension.package_document import (
    PackageAssembler,
    _section_invariant_blockers,
    _valuation_section_contribution,
    current_package_readiness,
)
from src.reporting.extension.report_traceability import (
    build_personal_report_package_traceability_payload as real_build_traceability,
)
from src.schemas.reporting import (
    PersonalReportPackageDocumentV2,
)
from tests.reporting._report_fixtures import seed_accounts

REPOSITORY_ROOT = Path(__file__).resolve().parents[4]


def test_the_sections_of_a_package_that_disagree_block_it() -> None:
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
            unconfirmed_cash_accounts=[],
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
    found = blockers((object(),))
    assert {b.code for b in found} == {
        "balance_sheet_equation_failed",
        "cash_flow_bridge_failed",
        "cash_flow_rollforward_failed",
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
    assert "cash_event_classification_ambiguous" in {b.code for b in blockers((object(),))}
    sections.cash_flow.proof_reasons = ["opening_coverage_starts_after_period"]
    assert next(b for b in blockers((object(),)) if b.code == "opening_coverage_starts_after_period").reason.startswith(
        "Your statements start after the first day of this period."
    )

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
    assert len(emitted) >= 4 and emitted == set(CASH_FLOW_PROOF_REASON_TEXT)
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

    for section_ids, input_refs in (((), ("journal_entry:entry-1",)), (("balance_sheet",), ())):
        with pytest.raises(ValueError):
            PackageSectionContribution(
                contribution_type="ledger_command", section_ids=section_ids, payload=object(), input_refs=input_refs
            )

    assert _valuation_section_contribution(
        SimpleNamespace(
            input_refs=(),
            subject=SimpleNamespace(kind=SimpleNamespace(value="security"), key="ACME"),
            reason_code="missing",
        )
    ).input_refs == ("valuation:security:ACME",)


def test_a_stored_version_2_document_keeps_every_field() -> None:
    """A frozen document is read as it was written: a field that it lacks is not added, and none is dropped."""
    post_stored = json.loads(
        (REPOSITORY_ROOT / "apps/backend/tests/fixtures/package_document_main_shape.json").read_text()
    )
    pre_stored = copy.deepcopy(post_stored)
    pre_stored["sections"]["balance_sheet"].pop("excluded_holdings")
    pre_doc, post_doc = (
        PersonalReportPackageDocumentV2.model_validate(pre_stored),
        PersonalReportPackageDocumentV2.model_validate(post_stored),
    )
    assert (
        "excluded_holdings" not in pre_doc.sections.balance_sheet.model_fields_set
        and "excluded_holdings" in post_doc.sections.balance_sheet.model_fields_set
    )
    assert pre_doc.model_dump(mode="json") == pre_stored and post_doc.model_dump(mode="json") == post_stored
    legacy_stored = json.loads(json.dumps(post_stored).replace('"owner_domain"', '"owner_epic"'))
    with pytest.raises(ValidationError):
        PersonalReportPackageDocumentV2.model_validate(legacy_stored)

    visited, defaults = set(), set()

    def walk(tp: object) -> None:
        if typing.get_origin(tp) is not None:
            [walk(a) for a in typing.get_args(tp)]
        elif isinstance(tp, type) and issubclass(tp, BaseModel) and tp not in visited:
            visited.add(tp)
            for fn, fi in tp.model_fields.items():
                if not fi.is_required():
                    defaults.add((tp.__name__, fn))
                walk(fi.annotation)

    [
        walk(PersonalReportPackageDocumentV2.model_fields[r].annotation)
        for r in ("context", "framework_policy", "statement_disposition_policy", "input_manifest", "sections")
    ]
    assert defaults == {
        ("AnnualizedIncomeScheduleHolding", "unlock_date"),
        ("AnnualizedIncomeScheduleHolding", "vesting_schedule"),
        ("AnnualizedIncomeScheduleResponse", "restricted_fair_value_total_excludes"),
        ("BalanceSheetResponse", "cta_adjustment"),
        ("BalanceSheetResponse", "excluded_holdings"),
        ("BalanceSheetResponse", "fx_warnings"),
        ("BalanceSheetResponse", "net_income"),
        ("BalanceSheetResponse", "net_worth_adjustment_gain_loss"),
        ("BalanceSheetResponse", "opening_balance_warnings"),
        ("BalanceSheetResponse", "portfolio_warnings"),
        ("BalanceSheetResponse", "unrealized_fx_gain_loss"),
        ("CashFlowBridge", "discrepancy"),
        ("CashFlowBridge", "opening_gap_months"),
        ("CashFlowBridge", "opening_stock_adjustment"),
        ("CashFlowEventLineage", "decision_anchor_id"),
        ("CashFlowEventLineage", "decision_authority_state"),
        ("CashFlowEventLineage", "event_types"),
        ("CashFlowEventLineage", "reason_code"),
        ("CashFlowEventLineage", "source_id"),
        ("CashFlowItem", "account_id"),
        ("CashFlowItem", "description"),
        ("CashFlowResponse", "cash_bridge"),
        ("CashFlowResponse", "event_lineage"),
        ("CashFlowResponse", "fx_warnings"),
        # Absent from documents frozen before #3508; an empty list is not serialized.
        ("CashFlowResponse", "unconfirmed_cash_accounts"),
        ("ExcludedHoldingRow", "warnings"),
        ("FrameworkPolicyDecision", "accepted_value"),
        ("FrameworkPolicyDecision", "classification"),
        ("FrameworkPolicyDecision", "disclosure"),
        ("FrameworkPolicyDecision", "evidence_anchors"),
        ("FrameworkPolicyDecision", "measurement"),
        ("FrameworkPolicyDecision", "policy_field_name"),
        ("FrameworkPolicyDecision", "presentation"),
        ("FrameworkPolicyDecision", "provenance"),
        ("FrameworkPolicyDecision", "recognition"),
        ("FrameworkPolicyDecision", "review_state"),
        ("FrameworkPolicyEvidenceAnchor", "description"),
        ("FrameworkPolicyGap", "evidence_anchors"),
        ("FrameworkPolicyResult", "gaps"),
        ("IncomeStatementResponse", "fx_warnings"),
        ("InvestmentPerformanceDataFreshness", "manual_override_basis"),
        ("InvestmentPerformanceDataFreshness", "stale_holdings"),
        ("InvestmentPerformanceReportScheduleResponse", "market_valuation_selections"),
        ("PersonalReportPackageCompletenessWarning", "remediation"),
        ("PersonalReportPackageContext", "include_restricted"),
        ("PersonalReportPackageTraceabilityAnchor", "details"),
        ("PersonalReportPackageTraceabilityAnchor", "entry_statuses"),
        ("PersonalReportPackageTraceabilityAnchor", "identifier_fields"),
        ("PersonalReportPackageTraceabilityAnchor", "identifiers"),
        ("PersonalReportPackageTraceabilityAnchor", "source_types"),
        ("PersonalReportPackageTraceabilityAnchor", "unavailable_reason"),
        ("PersonalReportPackageTraceabilityLine", "amount_field"),
        ("PersonalReportPackageTraceabilityLine", "anchor_count"),
        ("PersonalReportPackageTraceabilityLine", "blocker_codes"),
        ("PersonalReportPackageTraceabilityLine", "currency_field"),
        ("ReportLine", "allocation_source_type"),
        ("ReportLine", "line_id"),
        ("ReportLine", "native_amount"),
        ("ReportLine", "parent_id"),
        ("ReportLine", "provenance"),
        ("ReportLine", "source_currency"),
    }


async def test_package_doc_13_and_2623_1(db, test_user, monkeypatch) -> None:
    _bank, sys_round, sys_liab = await seed_accounts(
        db,
        test_user.id,
        ("DBS", AccountType.ASSET),
        ("Rounding", AccountType.EXPENSE, "SGD", {"code": "SYS-ROUND", "is_system": True}),
        ("Sys Liab", AccountType.LIABILITY, "SGD", {"code": "SYS-LIAB", "is_system": True}),
    )
    await post_entry(
        db,
        user_id=test_user.id,
        entry_date=date(2026, 7, 15),
        memo="Rounding",
        entry=Entry.transfer(debit=sys_round.id, credit=sys_liab.id, money=Money(Decimal("0.05"), "SGD")),
        base_currency="SGD",
    )
    await db.flush()
    assert (
        await current_package_readiness(db, user_id=test_user.id, as_of_date=date(2026, 7, 31), base_currency="SGD")
    ).package_id == "personal-financial-report-package"

    trace_calls = bs_calls = 0

    async def count_trace(**kw):
        nonlocal trace_calls
        trace_calls += 1
        return await real_build_traceability(**kw)

    async def count_bs(*a, **kw):
        nonlocal bs_calls
        bs_calls += 1
        return await real_generate_balance_sheet(*a, **kw)

    monkeypatch.setattr(package_document_mod, "build_personal_report_package_traceability_payload", count_trace)
    monkeypatch.setattr(framework_report_mod, "generate_balance_sheet", count_bs)
    if hasattr(income_statement_mod, "generate_balance_sheet"):
        monkeypatch.setattr(income_statement_mod, "generate_balance_sheet", count_bs)

    doc = await PackageAssembler().assemble(
        db,
        user_id=test_user.id,
        framework_id=package_document_mod.PersonalReportingFrameworkId.US_GAAP_LIKE,
        start_date=date(2026, 7, 1),
        end_date=date(2026, 7, 31),
        as_of_date=date(2026, 7, 31),
        currency="SGD",
    )
    assert doc.sections.traceability_appendix is not None and trace_calls == 1 and bs_calls == 1
