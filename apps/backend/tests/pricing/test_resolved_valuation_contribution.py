from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from src.audit import (
    SqlTraceRecordRepository,
    TraceDecisionRef,
    TraceRecord,
    TraceRecordType,
    TraceResult,
    TraceScope,
    VersionedTraceRef,
)
from src.audit.orm.trace_record import TraceRecordRow
from src.pricing import (
    MarketValuationSelection,
    PriceableSubject,
    ResolutionPolicy,
    ResolvedValuationContribution,
    build_manual_valuation_lines,
    pricing_trace_policy_registry,
    record_manual_valuation,
    resolve_manual_valuation_contributions,
    resolve_selected_market_valuation_contribution,
    resolve_valuation_contribution,
)
from src.pricing.orm.market_data import StockPrice
from src.pricing.orm.manual_valuation import ManualValuationSnapshot
from src.reporting.extension.package_document import PackageAssembler
from src.schemas.portfolio import InvestmentPerformanceMarketValuationSelection

pytestmark = pytest.mark.asyncio


async def _supersede_decision_parent(db, *, user_id, decision_id) -> None:
    repo = SqlTraceRecordRepository(db, pricing_trace_policy_registry())
    scope = TraceScope.tenant(user_id)
    decision = await repo.get(scope, decision_id)
    obs = await repo.get(scope, decision.parent_ids[0])
    await repo.append(
        TraceRecord.observation(
            scope=scope,
            target=VersionedTraceRef(obs.target.kind, obs.target.id, f"{obs.target.version}:corrected"),
            target_class=obs.target_class,
            assertion=VersionedTraceRef(obs.assertion.kind, obs.assertion.id, f"{obs.assertion.version}:corrected"),
            authority=obs.authority,
            result=TraceResult.PASS,
            execution_id=f"{obs.execution_id}:corrected",
            evidence_manifest_digest="d" * 64,
            occurred_at=obs.occurred_at + timedelta(microseconds=1),
            score=obs.score,
            reason_code="pricing_selection_corrected",
            supersedes_id=obs.record_id,
        )
    )


async def test_pricing_valuation_contribution_1_2_emit_supersede_and_pin(db, test_user):
    prop_sub, as_of = PriceableSubject.component("property_value"), date(2026, 6, 1)
    first = await record_manual_valuation(
        db,
        test_user.id,
        component_type="property_value",
        liquidity_class="illiquid",
        as_of=as_of,
        value=Decimal("500000"),
        currency="SGD",
        source="operator-appraisal",
    )
    c1 = await resolve_valuation_contribution(
        db, user_id=test_user.id, subject=prop_sub, as_of=as_of, policy=ResolutionPolicy()
    )
    await _supersede_decision_parent(db, user_id=test_user.id, decision_id=c1.decision_id)
    second = await record_manual_valuation(
        db,
        test_user.id,
        component_type="property_value",
        liquidity_class="illiquid",
        as_of=as_of,
        value=Decimal("510000"),
        currency="SGD",
        source="operator-appraisal",
    )
    c2 = await resolve_valuation_contribution(
        db, user_id=test_user.id, subject=prop_sub, as_of=as_of, policy=ResolutionPolicy()
    )
    c2_row = await db.get(TraceRecordRow, c2.decision_id)

    cpf = await record_manual_valuation(
        db,
        test_user.id,
        component_type="cpf_balance",
        liquidity_class="restricted",
        as_of=as_of,
        value=Decimal("100000"),
        currency="SGD",
        source="cpf-portal",
    )
    c_cpf = await resolve_valuation_contribution(
        db, user_id=test_user.id, subject=cpf.subject, as_of=date(2026, 6, 15), policy=ResolutionPolicy(max_age_days=30)
    )
    db.add(
        StockPrice(
            symbol="AAPL",
            price=Decimal("185.50"),
            currency="USD",
            price_date=date(2026, 6, 15),
            source="recorded-provider",
        )
    )
    await db.flush()
    c_mkt = await resolve_valuation_contribution(
        db,
        user_id=test_user.id,
        subject=PriceableSubject.security("AAPL"),
        as_of=date(2026, 6, 15),
        policy=ResolutionPolicy(max_age_days=1),
    )
    assert (
        (c1.is_authoritative, c1.observation_id, c1.decision_id is not None),
        (
            c2.is_authoritative,
            c2.observation_id,
            c2.decision_id != c1.decision_id,
            c2.observation_version != c1.observation_version,
            c2_row.supersedes_id,
        ),
        (
            c_cpf.is_authoritative,
            c_cpf.observation_id,
            bool(c_cpf.observation_version),
            bool(c_cpf.decision_id),
            c_cpf.decision.target.kind,
            c_cpf.decision.target.version,
            c_cpf.decision.assertion.kind,
            c_cpf.input_refs,
            c_cpf.resolution_policy,
        ),
        (c_mkt.is_authoritative, c_mkt.source is not None, c_mkt.decision_id is not None),
    ) == (
        (True, first.id, True),
        (True, second.id, True, True, c1.decision_id),
        (
            True,
            cpf.id,
            True,
            True,
            "pricing_valuation",
            c_cpf.observation_version,
            "pricing_valuation_attestation",
            (f"pricing_observation:{cpf.id}",),
            "max_age_days=30;min_authority=CRAWLER",
        ),
        (True, True, True),
    )


async def test_pricing_valuation_contribution_6_selected_market_input_requires_exact_schedule_observation(
    db, test_user
):
    as_of = date(2026, 12, 31)
    selected = StockPrice(
        symbol="PKGSEC", price=Decimal("125.05"), currency="SGD", price_date=as_of, source="recorded-provider"
    )
    db.add(selected)
    await db.flush()
    ok = await resolve_selected_market_valuation_contribution(
        db,
        user_id=test_user.id,
        selection=MarketValuationSelection(
            subject=PriceableSubject.security("PKGSEC"), observation_id=selected.id, requested_as_of=as_of
        ),
        policy=ResolutionPolicy(max_age_days=0),
    )
    mismatch = await resolve_selected_market_valuation_contribution(
        db,
        user_id=test_user.id,
        selection=MarketValuationSelection(
            subject=PriceableSubject.security("PKGSEC"), observation_id=uuid4(), requested_as_of=as_of
        ),
        policy=ResolutionPolicy(max_age_days=0),
    )
    missing = await resolve_selected_market_valuation_contribution(
        db,
        user_id=test_user.id,
        selection=MarketValuationSelection(
            subject=PriceableSubject.security("MISSING"), observation_id=uuid4(), requested_as_of=as_of
        ),
        policy=ResolutionPolicy(max_age_days=0),
    )
    pkg_contribs = await PackageAssembler()._selected_market_contributions(
        db,
        user_id=test_user.id,
        selections=[
            InvestmentPerformanceMarketValuationSelection(
                asset_identifier="PKGSEC", observation_id=selected.id, requested_as_of=as_of
            )
        ],
    )
    manifest, unproven = await PackageAssembler()._input_manifest(db, user_id=test_user.id, contributions=pkg_contribs)
    assert (
        (ok.is_authoritative, ok.observation_id, ok.decision_id is not None),
        (mismatch.is_authoritative, mismatch.reason_code),
        (missing.is_authoritative, missing.reason_code),
        (
            len(pkg_contribs),
            pkg_contribs[0].is_authoritative,
            pkg_contribs[0].section_ids,
            unproven,
            manifest[0].decision_id,
            manifest[0].input_refs,
        ),
    ) == (
        (True, selected.id, True),
        (False, "selected_observation_mismatch"),
        (False, "no_eligible_observation"),
        (
            1,
            True,
            ("balance_sheet", "investment_performance", "traceability_appendix"),
            [],
            ok.decision_id,
            [f"pricing_observation:{selected.id}"],
        ),
    )
