"""Assembly of the sole typed personal-report delivery document."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
import re
from typing import Any, Literal, TypeVar, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.platform import require_base_currency

from src.book import OpenPoint, list_open_points
from src.extraction import (
    StatementEvidenceType,
    StatementSourceType,
    coverage_bank_custody_account_ids,
    current_statement_disposition_policy_snapshot,
    list_statement_contributions,
    statement_disposition_policy_for_user,
)
from src.ledger import (
    AccountType,
    list_cash_eligible_asset_account_ids,
    list_journal_contributions,
)
from src.portfolio import build_investment_performance_report_schedule
from src.pricing import (
    MarketValuationSelection,
    PriceableSubject,
    list_manual_valuation_contributions,
    selected_market_valuation_contribution,
)
from src.reporting.base.cash_flow_types import CashFlowPreview, CashFlowResponse
from src.reporting.base.package_contribution import PackageCashInputs, PackageSectionContribution, PackageSectionId
from src.reporting.base.report_package_contract import (
    PERSONAL_REPORT_PACKAGE_CONTRACT,
    PERSONAL_REPORT_PACKAGE_NOTES,
    PERSONAL_REPORT_PACKAGE_TRACEABILITY,
)
from src.reporting.base.statement_articulation_verifier import verify_three_statement_articulation
from src.reporting.base.types import PACKAGE_INCLUDE_RESTRICTED, PersonalReportingFrameworkId
from src.reporting.extension._core import (
    _aggregate_balances_sql,
    _aggregate_net_income_sql,
    _load_accounts,
    _quantize_money,
)
from src.reporting.extension.annualized_income import generate_annualized_income_schedule
from src.reporting.extension.cash_flow import (
    CashCoverage,
    _has_unbacked_asset_cash_lines,
    _select_cash_account_ids,
    cash_coverage,
    cash_flow_preview,
    generate_cash_flow,
)
from src.reporting.extension.framework_report import (
    assemble_framework_balance_sheet,
    assemble_framework_income_statement,
)
from src.reporting.extension.report_traceability import build_personal_report_package_traceability_payload
from src.portfolio import InvestmentPerformanceReportScheduleResponse
from src.reporting.base.package_types import (
    BalanceSheetResponse,
    ExcludedHoldingRow,
    IncomeStatementResponse,
    PersonalReportPackageContext,
    PersonalReportPackageContractResponse,
    PersonalReportPackageDocument,
    PersonalReportPackageDocumentLifecycle,
    PersonalReportPackageInputCoverage,
    PersonalReportPackageNotesResponse,
    PersonalReportPackagePreview,
    PersonalReportPackagePreviewSections,
    PersonalReportPackageReadinessBlocker,
    PersonalReportPackageReadinessResponse,
    PersonalReportPackageReadinessState,
    PersonalReportPackageSections,
    PersonalReportPackageSnapshotStatus,
    PersonalReportPackageStatementDispositionPolicy,
    PersonalReportPackageTraceabilityAnchor,
    PersonalReportPackageTraceabilityAnchorName,
    PersonalReportPackageTraceabilityAnchorSummary,
    PersonalReportPackageTraceabilityLineSummary,
    PersonalReportPackageTraceabilityResponse,
    PersonalReportPackageTraceabilitySummaryResponse,
)

RESTRICTED_ASSET_TREATMENT_NOTE_ID = "restricted-asset-treatment"
_PageItemT = TypeVar("_PageItemT")


def _slice_page(  # noqa: UP047
    items: list[_PageItemT], *, limit: int, offset: int
) -> tuple[list[_PageItemT], int]:
    """Slice an already assembled in-memory report collection inside the reporting boundary."""
    return items[offset : offset + limit], len(items)


def _contract(framework_id: PersonalReportingFrameworkId) -> PersonalReportPackageContractResponse:
    return PersonalReportPackageContractResponse.model_validate(
        {**PERSONAL_REPORT_PACKAGE_CONTRACT, "selected_framework_id": framework_id.value}
    )


async def _package_statement_disposition_policy(
    db: AsyncSession, user_id: UUID
) -> PersonalReportPackageStatementDispositionPolicy:
    snapshot = current_statement_disposition_policy_snapshot(
        policy=await statement_disposition_policy_for_user(db, user_id)
    )
    return PersonalReportPackageStatementDispositionPolicy.model_validate(
        {**snapshot.semantic_payload(), "semantic_digest": snapshot.semantic_digest}
    )


def _conversion_gap_text(warning: dict[str, str]) -> str:
    pair = f"{warning['currency']} to {warning['target_currency']}"
    return (
        f"no FX rate for {pair}"
        if warning["type"] == "missing_fx_rate_excluded_holding"
        else f"FX conversion failed for {pair}"
    )


def _excluded_holding_text(row: ExcludedHoldingRow, currency: str) -> str:
    label = row.asset_class.replace("_", " ")
    if row.net_worth is None or row.total_assets is None or row.total_liabilities is None:
        gaps = ", ".join(sorted({_conversion_gap_text(w) for w in row.warnings}))
        return f"{label}: amount not available, {gaps}"
    return f"{label} {currency} {row.net_worth:,.2f} net (assets {currency} {row.total_assets:,.2f}, liabilities {currency} {row.total_liabilities:,.2f})"


def _restricted_asset_treatment_disclosure(
    base_disclosure: str, *, include_restricted: bool, excluded_holdings: list[ExcludedHoldingRow], currency: str
) -> str:
    if include_restricted:
        return f"{base_disclosure} This package includes restricted and illiquid holdings in the balance sheet."
    if not excluded_holdings:
        return (
            f"{base_disclosure} On the as-of date this package excludes no restricted or illiquid holding: "
            "no such valuation is current on that date."
        )
    rows = "; ".join(_excluded_holding_text(row, currency) for row in excluded_holdings)
    return (
        f"{base_disclosure} This package excludes these restricted and illiquid holdings, with the "
        f"liabilities of their class, from the balance sheet: {rows}."
    )


def _package_notes(
    sdp: PersonalReportPackageStatementDispositionPolicy,
    *,
    balance_sheet: BalanceSheetResponse,
    include_restricted: bool,
    untyped_holdings: Sequence[str] = (),
) -> PersonalReportPackageNotesResponse:
    notes = [
        (
            {
                **note,
                "disclosure": _restricted_asset_treatment_disclosure(
                    note["disclosure"],
                    include_restricted=include_restricted,
                    excluded_holdings=balance_sheet.excluded_holdings,
                    currency=balance_sheet.currency,
                ),
            }
            if note["note_id"] == RESTRICTED_ASSET_TREATMENT_NOTE_ID
            else note
        )
        for note in PERSONAL_REPORT_PACKAGE_NOTES["notes"]
    ]
    notes.append(
        {
            "note_id": "statement-disposition-policy",
            "label": "Categories",
            "owner_domain": "book",
            "basis": "immutable_statement_disposition_policy_snapshot",
            "source_state": "frozen_runtime_policy_snapshot",
            "applies_to_sections": ["balance_sheet", "income_statement", "cash_flow", "traceability_appendix"],
            "disclosure": (
                "A category comes from the answer of the model for each payer, or from the person, whose word wins. "
                "Money whose purpose nobody knows is in the reports as To Confirm. "
                f"The AI is {'on' if sdp.live_llm_proposals_enabled else 'off'} for this user. "
                f"Deployment commit: {sdp.deployment_git_sha}."
            ),
        }
    )
    if untyped_holdings:
        notes.append(_untyped_holdings_note(untyped_holdings))
    return PersonalReportPackageNotesResponse.model_validate({**PERSONAL_REPORT_PACKAGE_NOTES, "notes": notes})


def _section_contribution(
    contribution_type: Literal["statement_source", "ledger_command", "valuation", "opening_position"],
    section_ids: tuple[PackageSectionId, ...],
    payload: Any,
    input_refs: tuple[str, ...],
    reason_code: str | None = None,
) -> PackageSectionContribution[Any]:
    return PackageSectionContribution(
        contribution_type=contribution_type,
        section_ids=section_ids,
        payload=payload,
        input_refs=input_refs,
        reason_code=reason_code,
    )


def _statement_section_contribution(
    c: Any, *, start_date: date, end_date: date, as_of_date: date | None = None
) -> PackageSectionContribution[Any]:
    sections: list[PackageSectionId] = ["traceability_appendix"]
    result = c.source_result
    bound = as_of_date or end_date
    current = c.effective_period_end <= bound
    if current and (result.balances or result.transactions):
        sections.append("balance_sheet")
    if current and result.positions:
        sections.extend(("balance_sheet", "investment_performance"))
    overlaps = c.effective_period_start <= end_date and c.effective_period_end >= start_date
    if overlaps and any(start_date <= f.transaction_date <= min(end_date, bound) for f in result.transactions):
        sections.extend(("cash_flow", "income_statement", "annualized_income_long_term"))
    return _section_contribution("statement_source", tuple(dict.fromkeys(sections)), c, c.input_refs)


def _journal_section_contribution(c: Any, *, start_date: date, end_date: date) -> PackageSectionContribution[Any]:
    sections: list[PackageSectionId] = ["balance_sheet", "traceability_appendix"]
    if start_date <= c.entry_date <= end_date:
        sections.append("cash_flow")
        if any(line.account_type.value.lower() in {"income", "expense"} for line in c.lines):
            sections.extend(("income_statement", "annualized_income_long_term"))
    return _section_contribution("ledger_command", tuple(dict.fromkeys(sections)), c, c.input_refs)


def _opening_section_contribution(p: Any) -> PackageSectionContribution[Any]:
    return _section_contribution(
        "opening_position",
        ("balance_sheet", "cash_flow", "traceability_appendix"),
        p,
        (f"opening_position:{p.account_id}",),
    )


def _valuation_section_contribution(c: Any) -> PackageSectionContribution[Any]:
    input_refs = c.input_refs or (f"valuation:{c.subject.kind.value}:{c.subject.key}",)
    sections = cast(
        tuple[PackageSectionId, ...],
        ("balance_sheet", "investment_performance", "traceability_appendix")
        if c.subject.kind.value == "security"
        else ("balance_sheet", "annualized_income_long_term", "traceability_appendix"),
    )
    return _section_contribution("valuation", sections, c, input_refs, c.reason_code)


def _is_bank_statement_contribution(c: Any) -> bool:
    if c.contribution_type != "statement_source":
        return False
    res = c.payload.source_result
    if res.source_type is StatementSourceType.BANK or res.evidence_type is StatementEvidenceType.TRANSACTION_LEDGER:
        return True
    return res.source_type is StatementSourceType.BROKERAGE and bool(res.balances or res.transactions)


def _cash_inputs_from_contributions(
    contributions: tuple[PackageSectionContribution[Any], ...],
    *,
    cash_eligible_ids: frozenset[UUID] | None = None,
    has_unbacked_asset_cash_lines: bool = False,
) -> PackageCashInputs:
    account_ids: set[UUID] = set()
    input_refs: set[str] = set()
    non_cash_statement_refs: set[str] = set()
    for c in contributions:
        if c.contribution_type != "statement_source":
            continue
        eligible = tuple(
            aid for aid in c.payload.all_account_ids if cash_eligible_ids is None or aid in cash_eligible_ids
        )
        if _is_bank_statement_contribution(c) and eligible:
            input_refs.update(c.input_refs)
            account_ids.update(eligible)
        else:
            non_cash_statement_refs.update(c.input_refs)
    if account_ids:
        return PackageCashInputs(account_ids=frozenset(account_ids), input_refs=tuple(sorted(input_refs)))
    if non_cash_statement_refs and not has_unbacked_asset_cash_lines:
        return PackageCashInputs(account_ids=frozenset(), input_refs=tuple(sorted(non_cash_statement_refs)))
    return PackageCashInputs.missing()


async def _resolve_package_cash_inputs(
    db: AsyncSession,
    *,
    user_id: UUID,
    as_of_date: date,
    contributions: tuple[PackageSectionContribution[Any], ...],
) -> PackageCashInputs:
    eligible_ids = await list_cash_eligible_asset_account_ids(db, user_id)
    preliminary = _cash_inputs_from_contributions(contributions, cash_eligible_ids=eligible_ids)
    if preliminary.reason_code != "cash_balance_input_missing":
        return preliminary
    has_unbacked = await _has_unbacked_asset_cash_lines(db, user_id, end_date=as_of_date)
    return _cash_inputs_from_contributions(
        contributions, cash_eligible_ids=eligible_ids, has_unbacked_asset_cash_lines=has_unbacked
    )


def _blocker(code: str, reason: str, *, label: str, href: str) -> PersonalReportPackageReadinessBlocker:
    return PersonalReportPackageReadinessBlocker(
        code=code, label=label, severity="blocking", count=1, reason=reason, action_href=href
    )


_NAMED_IN_NOTE = 10


def _named(names: Sequence[str]) -> str:
    """The first names, and how many there are beyond them."""
    rest = len(names) - _NAMED_IN_NOTE
    return ", ".join(names[:_NAMED_IN_NOTE]) + (f" and {rest} more" if rest > 0 else "")


def _untyped_holdings_note(identifiers: Sequence[str]) -> dict[str, Any]:
    """Say which holdings on the sheet have no asset type, and so sit on the securities line."""
    return {
        "note_id": "holding-asset-type-unknown",
        "label": "Holdings Of Unknown Asset Type",
        "owner_domain": "portfolio",
        "basis": "statement_position_asset_type",
        "source_state": "asset_type_not_stated",
        "applies_to_sections": ["balance_sheet"],
        "disclosure": (
            "No statement states the asset type of these holdings, so they are on the securities line: "
            f"{_named(identifiers)}."
        ),
    }


_FX_PAIR_MSG_RE = re.compile(r"\b([A-Z]{3}/[A-Z]{3})\b")
# Each check of the articulation of the three statements: its name, and the page that shows the figures.
_VERIFIER_BLOCKER_LABELS: dict[str, tuple[str, str]] = {
    "missing_fx_rates": ("An exchange rate is missing", "/reports?tab=package"),
    "balance_sheet_equation_failed": ("The balance sheet does not balance", "/reports?tab=balance-sheet"),
    "statement_net_income_mismatch": ("Income does not match the books", "/reports?tab=income-statement"),
    "cash_flow_rollforward_failed": ("The cash does not add up", "/reports?tab=cash-flow"),
    "cash_flow_bridge_failed": ("The cash flow does not explain the cash", "/reports?tab=cash-flow"),
    "cash_flow_balance_sheet_mismatch": ("Two statements show different cash", "/reports?tab=cash-flow"),
    "net_worth_rollforward_failed": ("Net worth does not add up", "/reports?tab=package"),
}


def _extract_missing_fx_pairs(*warning_groups: Any) -> tuple[str, ...]:
    pairs: set[str] = set()
    for group in warning_groups:
        for warning in group or ():
            if not isinstance(warning, dict):
                continue
            warning_type = str(warning.get("type") or "")
            if "missing_fx" not in warning_type and "fx_conversion_failed" not in warning_type:
                continue
            base = str(warning.get("base_currency") or warning.get("currency") or "").strip().upper()
            quote = str(warning.get("quote_currency") or warning.get("target_currency") or "").strip().upper()
            if base and quote:
                pairs.add(f"{base}/{quote}")
                continue
            msg = str(warning.get("message") or "").strip()
            match = _FX_PAIR_MSG_RE.search(msg)
            if match:
                pairs.add(match.group(1))
            elif msg:
                pairs.add(msg)
            elif warning_type:
                pairs.add(warning_type)
    return tuple(sorted(pairs))


def _section_invariant_blockers(
    sections: PersonalReportPackageSections,
    *,
    start_date: date,
    end_date: date,
    as_of_date: date,
    currency: str,
    cumulative_net_income: Decimal,
    period_net_income: Decimal,
    balance_sheet_cash_total: Decimal | None = None,
) -> list[PersonalReportPackageReadinessBlocker]:
    """The figures that contradict each other, and a section of another period or currency. Nothing else blocks."""
    bs = sections.balance_sheet
    inc = sections.income_statement
    cf = sections.cash_flow
    inv = sections.investment_performance
    ann = sections.annualized_income_long_term
    opening_adj = cf.cash_bridge.opening_stock_adjustment if cf.cash_bridge else Decimal("0")
    missing_fx_pairs = _extract_missing_fx_pairs(
        getattr(bs, "fx_warnings", ()),
        getattr(bs, "portfolio_warnings", ()),
        getattr(inc, "fx_warnings", ()),
        getattr(cf, "fx_warnings", ()),
        getattr(inv, "fx_warnings", ()),
    )
    verdict = verify_three_statement_articulation(
        balance_sheet_is_balanced=bs.is_balanced,
        balance_sheet_equation_delta=bs.equation_delta,
        balance_sheet_net_income=bs.net_income,
        cumulative_ledger_net_income=cumulative_net_income,
        income_statement_net_income=inc.net_income,
        period_ledger_net_income=period_net_income,
        income_statement_line_count=len(getattr(inc, "income", ())) + len(getattr(inc, "expenses", ())),
        cash_flow_beginning_cash=cf.summary.beginning_cash,
        cash_flow_ending_cash=cf.summary.ending_cash,
        cash_flow_net_cash_flow=cf.summary.net_cash_flow,
        cash_flow_opening_adjustment=opening_adj,
        missing_fx_pairs=missing_fx_pairs,
        balance_sheet_total_assets=getattr(bs, "total_assets", None),
        balance_sheet_total_liabilities=getattr(bs, "total_liabilities", None),
        balance_sheet_total_equity=getattr(bs, "total_equity", None),
        balance_sheet_unrealized_fx=getattr(bs, "unrealized_fx_gain_loss", None),
        balance_sheet_net_worth_adjustment=getattr(bs, "net_worth_adjustment_gain_loss", None),
        balance_sheet_cta_adjustment=getattr(bs, "cta_adjustment", None),
        cash_flow_bridge_reconciles=getattr(cf.cash_bridge, "reconciles", None) if cf.cash_bridge else None,
        cash_flow_discrepancy=getattr(cf.cash_bridge, "discrepancy", None) if cf.cash_bridge else None,
        cash_flow_unclassified_cash=getattr(cf.cash_bridge, "unclassified_cash", None) if cf.cash_bridge else None,
        balance_sheet_cash_total=balance_sheet_cash_total,
    )
    period_matches = (
        bs.as_of_date == as_of_date
        and inc.start_date == start_date
        and inc.end_date == end_date
        and cf.start_date == start_date
        and cf.end_date == end_date
        and inv.period_start == start_date
        and inv.period_end == end_date
        and inv.as_of_date == as_of_date
        and ann.as_of_date == as_of_date
    )
    section_currencies = {
        bs.currency,
        inc.currency,
        cf.currency,
        inv.currency,
        ann.income.currency,
        ann.restricted_fair_value_total_currency,
    }
    blockers = [
        _blocker(
            failure.code,
            failure.message,
            label=_VERIFIER_BLOCKER_LABELS[failure.code][0],
            href=_VERIFIER_BLOCKER_LABELS[failure.code][1],
        )
        for failure in verdict.failures
    ]
    if not period_matches or section_currencies != {currency}:
        blockers.append(
            _blocker(
                "section_period_mismatch",
                "A part of the package is for another period or currency than the package.",
                label="A part is for another period",
                href="/reports?tab=package",
            )
        )
    return blockers


@dataclass(frozen=True)
class _PackageEvaluation:
    contributions: tuple[PackageSectionContribution[Any], ...]
    sections: PersonalReportPackageSections
    readiness: PersonalReportPackageReadinessResponse
    #: Holdings on the balance sheet whose asset type no statement states. The notes name them.
    untyped_holdings: list[str]


class PackageAssembler:
    async def assemble(
        self,
        db: AsyncSession,
        *,
        user_id: UUID,
        framework_id: PersonalReportingFrameworkId,
        start_date: date,
        end_date: date,
        as_of_date: date,
        currency: str,
        include_restricted: bool = PACKAGE_INCLUDE_RESTRICTED,
        lifecycle: PersonalReportPackageDocumentLifecycle = PersonalReportPackageDocumentLifecycle.PREVIEW,
        snapshot_id: UUID | None = None,
        frozen_at: datetime | None = None,
        base_currency: str | None = None,
    ) -> PersonalReportPackageDocument:
        ev = await self._evaluate(
            db,
            user_id=user_id,
            framework_id=framework_id,
            start_date=start_date,
            end_date=end_date,
            as_of_date=as_of_date,
            currency=currency,
            base_currency=base_currency,
            include_restricted=include_restricted,
        )
        contract = _contract(framework_id)
        sdp = await _package_statement_disposition_policy(db, user_id)
        sections = ev.sections
        sections.traceability_appendix = await _traceability_appendix(ev.contributions)
        sections.notes = _package_notes(
            sdp,
            balance_sheet=sections.balance_sheet,
            include_restricted=include_restricted,
            untyped_holdings=ev.untyped_holdings,
        )
        context = PersonalReportPackageContext(
            framework_id=framework_id,
            start_date=start_date,
            end_date=end_date,
            as_of_date=as_of_date,
            currency=currency,
            include_restricted=include_restricted,
        )
        frozen = lifecycle is PersonalReportPackageDocumentLifecycle.FROZEN
        trusted = frozen and ev.readiness.state is PersonalReportPackageReadinessState.READY
        if trusted and (snapshot_id is None or frozen_at is None):
            raise ValueError("frozen package assembly requires snapshot_id and frozen_at")
        return PersonalReportPackageDocument(
            schema_version="3",
            lifecycle=lifecycle,
            snapshot_id=snapshot_id,
            generated_at=datetime.now(UTC),
            frozen_at=frozen_at,
            package_id=contract.package_id,
            status=(
                PersonalReportPackageSnapshotStatus.TRUSTED if trusted else PersonalReportPackageSnapshotStatus.DRAFT
            ),
            context=context,
            contract=contract,
            readiness=ev.readiness,
            statement_disposition_policy=sdp,
            sections=sections,
        )

    @staticmethod
    async def _balance_sheet_cash_total(
        db: AsyncSession,
        *,
        user_id: UUID,
        as_of_date: date,
        currency: str,
        base_currency: str,
        cash_account_ids: frozenset[UUID],
    ) -> Decimal | None:
        asset_accounts = await _load_accounts(db, user_id, (AccountType.ASSET,))
        effective_cash_ids, _ = _select_cash_account_ids(asset_accounts, cash_account_ids)
        if not effective_cash_ids:
            return Decimal("0.00")
        fx_warnings: list[dict[str, str]] = []
        balances = await _aggregate_balances_sql(
            db,
            user_id,
            (AccountType.ASSET,),
            currency.upper(),
            as_of_date,
            base_currency=base_currency,
            fx_warnings=fx_warnings,
        )
        if fx_warnings:
            return None
        return _quantize_money(
            sum((_quantize_money(balances.get(acc_id, Decimal("0"))) for acc_id in effective_cash_ids), Decimal("0"))
        )

    async def _evaluate(
        self,
        db: AsyncSession,
        *,
        user_id: UUID,
        framework_id: PersonalReportingFrameworkId,
        start_date: date,
        end_date: date,
        as_of_date: date,
        currency: str,
        base_currency: str | None = None,
        include_restricted: bool,
    ) -> _PackageEvaluation:
        resolved_base_currency = require_base_currency(base_currency or currency)
        base_contributions = await self._contributions(
            db, user_id=user_id, start_date=start_date, end_date=end_date, as_of_date=as_of_date
        )
        cash_inputs = await _resolve_package_cash_inputs(
            db, user_id=user_id, as_of_date=as_of_date, contributions=base_contributions
        )
        untyped_holdings: set[str] = set()
        sections = await self._sections(
            db,
            user_id=user_id,
            framework_id=framework_id,
            start_date=start_date,
            end_date=end_date,
            as_of_date=as_of_date,
            currency=currency,
            base_currency=resolved_base_currency,
            include_restricted=include_restricted,
            contributions=base_contributions,
            cash_inputs=cash_inputs,
            untyped_holdings=untyped_holdings,
        )
        contributions = await self._with_market_contributions(
            db,
            user_id=user_id,
            base_contributions=base_contributions,
            investment_performance=sections.investment_performance,
        )
        coverage = PersonalReportPackageInputCoverage(
            manifest_decision_count=0,
            authoritative_input_count=len({ref for c in contributions if not c.reason_code for ref in c.input_refs}),
            unproven_input_count=len({ref for c in contributions if c.reason_code for ref in c.input_refs}),
        )
        cum_raw, _ = await _aggregate_net_income_sql(db, user_id, currency, as_of_date)
        per_raw, _ = await _aggregate_net_income_sql(db, user_id, currency, end_date, start_date=start_date)
        bs_cash_total = (
            await self._balance_sheet_cash_total(
                db,
                user_id=user_id,
                as_of_date=as_of_date,
                currency=currency,
                base_currency=resolved_base_currency,
                cash_account_ids=cash_inputs.account_ids,
            )
            if end_date == as_of_date and sections.cash_flow.proof_state == "proven"
            else None
        )
        readiness = self._readiness(
            coverage=coverage,
            blockers=_section_invariant_blockers(
                sections,
                start_date=start_date,
                end_date=end_date,
                as_of_date=as_of_date,
                currency=currency,
                cumulative_net_income=_quantize_money(cum_raw),
                period_net_income=_quantize_money(per_raw),
                balance_sheet_cash_total=bs_cash_total,
            ),
            open_points=await list_open_points(db, user_id, as_of_date, resolved_base_currency),
        )
        return _PackageEvaluation(
            contributions=contributions,
            sections=sections,
            readiness=readiness,
            untyped_holdings=sorted(untyped_holdings),
        )

    @staticmethod
    def _readiness(
        *,
        coverage: PersonalReportPackageInputCoverage,
        blockers: list[PersonalReportPackageReadinessBlocker],
        open_points: list[OpenPoint],
    ) -> PersonalReportPackageReadinessResponse:
        if blockers:
            state, label, href = PersonalReportPackageReadinessState.BLOCKED, "Blocked", blockers[0].action_href
        elif coverage.authoritative_input_count + coverage.unproven_input_count:
            state, label, href = PersonalReportPackageReadinessState.READY, "Ready", "/reports?tab=package"
        else:
            state, label, href = PersonalReportPackageReadinessState.DRAFT, "Draft", "/upload"
        return PersonalReportPackageReadinessResponse(
            package_id=PERSONAL_REPORT_PACKAGE_CONTRACT["package_id"],
            state=state,
            label=label,
            action_href=href,
            blocking_count=len(blockers),
            blockers=blockers,
            open_points=open_points,
            input_coverage=coverage,
        )

    async def _sections(
        self,
        db: AsyncSession,
        *,
        user_id: UUID,
        framework_id: PersonalReportingFrameworkId,
        start_date: date,
        end_date: date,
        as_of_date: date,
        currency: str,
        base_currency: str | None = None,
        include_restricted: bool,
        contributions: tuple[PackageSectionContribution[Any], ...],
        cash_inputs: PackageCashInputs,
        untyped_holdings: set[str],
    ) -> PersonalReportPackageSections:
        del contributions
        bs = await assemble_framework_balance_sheet(
            db,
            user_id,
            framework_id=framework_id,
            as_of_date=as_of_date,
            currency=currency,
            base_currency=base_currency,
            include_restricted=include_restricted,
            untyped_holdings=untyped_holdings,
        )
        inc = await assemble_framework_income_statement(
            db,
            user_id,
            framework_id=framework_id,
            start_date=start_date,
            end_date=end_date,
            currency=currency,
            base_currency=base_currency,
            ending_unrealized_fx_gain_loss=bs.get("unrealized_fx_gain_loss") if end_date == as_of_date else None,
        )
        cf = await generate_cash_flow(
            db,
            user_id,
            start_date=start_date,
            end_date=end_date,
            currency=currency,
            cash_account_ids=cash_inputs.account_ids,
            empty_custody_proven=(cash_inputs.is_complete and not cash_inputs.account_ids),
            framework_id=framework_id,
        )
        inv = await self._investment_performance(
            db,
            user_id=user_id,
            start_date=start_date,
            end_date=end_date,
            as_of_date=as_of_date,
            currency=currency,
            base_currency=base_currency,
        )
        ann = await generate_annualized_income_schedule(db, user_id, as_of_date=as_of_date, currency=currency)
        return PersonalReportPackageSections(
            balance_sheet=BalanceSheetResponse.model_validate(bs),
            income_statement=IncomeStatementResponse.model_validate(inc),
            cash_flow=CashFlowResponse.model_validate(cf),
            investment_performance=inv,
            annualized_income_long_term=ann,
            notes=PersonalReportPackageNotesResponse.model_validate(PERSONAL_REPORT_PACKAGE_NOTES),
            traceability_appendix=PersonalReportPackageTraceabilityResponse.model_validate(
                PERSONAL_REPORT_PACKAGE_TRACEABILITY
            ),
        )

    async def _contributions(
        self, db: AsyncSession, *, user_id: UUID, start_date: date, end_date: date, as_of_date: date
    ) -> tuple[PackageSectionContribution[Any], ...]:
        from src.ledger import list_opening_positions

        # An opening that follows from the statement rows is no input of its own: the statements are.
        openings = [
            position
            for position in await list_opening_positions(db, user_id=user_id, as_of=as_of_date)
            if not position.from_rows
        ]
        stmts = await self._statement_contributions(
            db, user_id=user_id, start_date=start_date, end_date=end_date, as_of_date=as_of_date
        )
        journals = await list_journal_contributions(db, user_id=user_id, start_date=date.min, end_date=as_of_date)
        vals = await list_manual_valuation_contributions(db, user_id=user_id, as_of=as_of_date)
        return (
            *stmts,
            *(_journal_section_contribution(j, start_date=start_date, end_date=end_date) for j in journals),
            *(_valuation_section_contribution(v) for v in vals),
            *(_opening_section_contribution(p) for p in sorted(openings, key=lambda pos: str(pos.account_id))),
        )

    @staticmethod
    async def _statement_contributions(
        db: AsyncSession, *, user_id: UUID, start_date: date, end_date: date, as_of_date: date
    ) -> tuple[PackageSectionContribution[Any], ...]:
        results = await list_statement_contributions(db, user_id=user_id, as_of=date.max)
        return tuple(
            item
            for item in (
                _statement_section_contribution(r, start_date=start_date, end_date=end_date, as_of_date=as_of_date)
                for r in results
            )
            if (item.payload.effective_period_end is not None and item.payload.effective_period_end <= as_of_date)
            or "income_statement" in item.section_ids
        )

    @staticmethod
    async def _investment_performance(
        db: AsyncSession,
        *,
        user_id: UUID,
        start_date: date,
        end_date: date,
        as_of_date: date,
        currency: str,
        base_currency: str | None = None,
    ) -> InvestmentPerformanceReportScheduleResponse:
        return InvestmentPerformanceReportScheduleResponse.model_validate(
            await build_investment_performance_report_schedule(
                db,
                user_id,
                period_start=start_date,
                period_end=end_date,
                as_of_date=as_of_date,
                currency=currency,
                base_currency=base_currency,
            )
        )

    async def _with_market_contributions(
        self,
        db: AsyncSession,
        *,
        user_id: UUID,
        base_contributions: tuple[PackageSectionContribution[Any], ...],
        investment_performance: InvestmentPerformanceReportScheduleResponse,
    ) -> tuple[PackageSectionContribution[Any], ...]:
        market = await self._selected_market_contributions(
            db, user_id=user_id, selections=investment_performance.market_valuation_selections
        )
        return (*base_contributions, *market)

    async def _evidence_contributions(
        self,
        db: AsyncSession,
        *,
        user_id: UUID,
        start_date: date,
        end_date: date,
        as_of_date: date,
        currency: str,
        base_currency: str | None = None,
    ) -> tuple[PackageSectionContribution[Any], ...]:
        base = await self._contributions(
            db, user_id=user_id, start_date=start_date, end_date=end_date, as_of_date=as_of_date
        )
        inv = await self._investment_performance(
            db,
            user_id=user_id,
            start_date=start_date,
            end_date=end_date,
            as_of_date=as_of_date,
            currency=currency,
            base_currency=base_currency or currency,
        )
        return await self._with_market_contributions(
            db, user_id=user_id, base_contributions=base, investment_performance=inv
        )

    async def line_details(
        self,
        db: AsyncSession,
        *,
        user_id: UUID,
        start_date: date,
        end_date: date,
        as_of_date: date,
        currency: str,
        line_id: str,
        anchor: PersonalReportPackageTraceabilityAnchorName,
        base_currency: str | None = None,
    ) -> list[dict[str, str | Decimal | None]] | None:
        if line_id not in {line["line_id"] for line in PERSONAL_REPORT_PACKAGE_TRACEABILITY["lines"]}:
            return None
        appendix = await _traceability_appendix(
            await self._evidence_contributions(
                db,
                user_id=user_id,
                start_date=start_date,
                end_date=end_date,
                as_of_date=as_of_date,
                currency=currency,
                base_currency=base_currency or currency,
            )
        )
        line = next(line for line in appendix.lines if line.line_id == line_id)
        return getattr(line, anchor.value).details

    async def line_details_page(
        self,
        db: AsyncSession,
        *,
        user_id: UUID,
        start_date: date,
        end_date: date,
        as_of_date: date,
        currency: str,
        line_id: str,
        anchor: PersonalReportPackageTraceabilityAnchorName,
        limit: int,
        offset: int,
        base_currency: str | None = None,
    ) -> tuple[list[dict[str, str | Decimal | None]], int] | None:
        details = await self.line_details(
            db,
            user_id=user_id,
            start_date=start_date,
            end_date=end_date,
            as_of_date=as_of_date,
            currency=currency,
            line_id=line_id,
            anchor=anchor,
            base_currency=base_currency,
        )
        return None if details is None else _slice_page(details, limit=limit, offset=offset)

    async def _selected_market_contributions(
        self, db: AsyncSession, *, user_id: UUID, selections: list[Any]
    ) -> tuple[PackageSectionContribution[Any], ...]:
        return tuple(
            [
                _valuation_section_contribution(
                    await selected_market_valuation_contribution(
                        db,
                        user_id=user_id,
                        selection=MarketValuationSelection(
                            subject=PriceableSubject.security(s.asset_identifier),
                            observation_id=s.observation_id,
                            requested_as_of=s.requested_as_of,
                        ),
                    )
                )
                for s in selections
            ]
        )


async def _traceability_appendix(
    contributions: tuple[PackageSectionContribution[Any], ...],
) -> PersonalReportPackageTraceabilityResponse:
    return PersonalReportPackageTraceabilityResponse.model_validate(
        await build_personal_report_package_traceability_payload(contributions=contributions)
    )


def _anchor_summary(anchor: PersonalReportPackageTraceabilityAnchor) -> PersonalReportPackageTraceabilityAnchorSummary:
    return PersonalReportPackageTraceabilityAnchorSummary(
        state=anchor.state,
        source_types=anchor.source_types,
        entry_statuses=anchor.entry_statuses,
        identifier_fields=anchor.identifier_fields,
        unavailable_reason=anchor.unavailable_reason,
        detail_count=len(anchor.details),
    )


def traceability_summary(
    appendix: PersonalReportPackageTraceabilityResponse,
) -> PersonalReportPackageTraceabilitySummaryResponse:
    return PersonalReportPackageTraceabilitySummaryResponse(
        section_id=appendix.section_id,
        label=appendix.label,
        status=appendix.status,
        lines=[
            PersonalReportPackageTraceabilityLineSummary(
                **line.model_dump(exclude={"source_anchor", "ledger_anchor"}),
                source_anchor=_anchor_summary(line.source_anchor),
                ledger_anchor=_anchor_summary(line.ledger_anchor),
            )
            for line in appendix.lines
        ],
        completeness_warnings=appendix.completeness_warnings,
    )


def package_preview(document: PersonalReportPackageDocument) -> PersonalReportPackagePreview:
    if document.lifecycle is not PersonalReportPackageDocumentLifecycle.PREVIEW:
        raise ValueError("only a preview document has a preview payload")
    if document.status is not PersonalReportPackageSnapshotStatus.DRAFT:
        raise ValueError("a preview document is not frozen, so its status is draft")
    s = document.sections
    return PersonalReportPackagePreview(
        schema_version=document.schema_version,
        lifecycle=document.lifecycle,
        generated_at=document.generated_at,
        package_id=document.package_id,
        status=PersonalReportPackageSnapshotStatus.DRAFT,
        context=document.context,
        contract=document.contract,
        readiness=document.readiness,
        statement_disposition_policy=document.statement_disposition_policy,
        sections=PersonalReportPackagePreviewSections(
            balance_sheet=s.balance_sheet,
            income_statement=s.income_statement,
            cash_flow=CashFlowPreview.model_validate(cash_flow_preview(s.cash_flow.model_dump())),
            investment_performance=s.investment_performance,
            annualized_income_long_term=s.annualized_income_long_term,
            notes=s.notes,
            traceability_appendix=traceability_summary(s.traceability_appendix),
        ),
    )


async def report_coverage(db: AsyncSession, *, user_id: UUID, as_of: date) -> CashCoverage:
    latest_end: list[date | None] = []
    custody_ids = await coverage_bank_custody_account_ids(
        db, user_id=user_id, as_of=as_of, out_latest_approved_end=latest_end
    )
    has_latest = bool(latest_end and latest_end[0] is not None)
    return await cash_coverage(
        db,
        user_id,
        as_of=as_of,
        cash_account_id_sets=(custody_ids,) if (custody_ids or has_latest) else (None,),
        latest_statement_end=latest_end[0] if latest_end else None,
    )
