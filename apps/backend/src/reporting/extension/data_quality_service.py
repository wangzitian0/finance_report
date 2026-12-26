"""Domain service for calculating per-user data quality and invariant proofs."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.book import read_stats
from src.audit.ratio import Ratio
from src.extraction import (
    BankStatementStatus,
    StatementDataQualityRow,
    list_active_statement_summaries_for_data_quality,
)
from src.ledger import account_service, count_posted_journal_entries
from src.observability import get_logger
from src.platform import require_base_currency
from src.pricing import PricingError
from src.reporting.base.data_quality_types import (
    InvariantStatus,
    MonthContinuityBucket,
    PersonalDataQualityHealthResponse,
    QualityGrade,
)
from src.reporting.extension.diagnostics import run_balance_sheet_diagnostics
from src.reporting.extension.reporting_calc import ReportError, _normalize_currency

__all__ = ["compute_personal_data_quality"]

ContinuityStatus = Literal["HEALTHY", "GAP_DETECTED", "PENDING_PROCESSING", "NO_DATA"]

logger = get_logger(__name__)


def _shift_months(year: int, month: int, delta: int) -> tuple[int, int]:
    """Calculate year and month shifted by delta months."""
    total_months = year * 12 + (month - 1) + delta
    return total_months // 12, (total_months % 12) + 1


def _months_between_exclusive(start_month: str, end_month: str) -> list[str]:
    """Return YYYY-MM months strictly between start_month and end_month."""
    cur_y, cur_m = _shift_months(int(start_month[:4]), int(start_month[5:7]), 1)
    end_pair = (int(end_month[:4]), int(end_month[5:7]))
    months: list[str] = []
    while (cur_y, cur_m) < end_pair:
        months.append(f"{cur_y:04d}-{cur_m:02d}")
        cur_y, cur_m = _shift_months(cur_y, cur_m, 1)
    return months


async def compute_personal_data_quality(
    db: AsyncSession,
    user_id: UUID,
    *,
    as_of_date: date | None = None,
    currency: str | None = None,
    base_currency: str | None = None,
) -> PersonalDataQualityHealthResponse:
    """Compute complete financial data quality, invariants and timeline."""
    report_date = as_of_date or date.today()
    resolved_base = require_base_currency(base_currency or currency)
    report_currency = _normalize_currency(currency or resolved_base)

    without_restricted = False
    try:
        diag_result = await run_balance_sheet_diagnostics(
            db, user_id, as_of_date=report_date, currency=report_currency, base_currency=resolved_base
        )
    except ReportError as exc:
        if not isinstance(exc.__cause__, PricingError):
            raise
        without_restricted = True
        diag_result = await run_balance_sheet_diagnostics(
            db,
            user_id,
            as_of_date=report_date,
            currency=report_currency,
            include_restricted=False,
            base_currency=resolved_base,
        )
    equation_healthy = diag_result.is_balanced
    equation_status = InvariantStatus(
        is_healthy=equation_healthy,
        name="Accounting Equation Balance",
        summary=(
            "Balance Sheet is strictly balanced (Assets = Liabilities + Equity)"
            if equation_healthy
            else f"Balance sheet discrepancy detected: {diag_result.equation_delta} {report_currency}"
        ),
        detail=(
            "A restricted holding did not convert to this currency, so this check leaves restricted holdings out."
            if without_restricted
            else diag_result.suggested_action
        ),
        delta=diag_result.equation_delta,
    )

    raw_statements = await list_active_statement_summaries_for_data_quality(db, user_id)
    pending_statuses = {BankStatementStatus.UPLOADED, BankStatementStatus.PARSING, BankStatementStatus.PARSED}

    earliest_statement_month: str | None = None
    latest_statement_month: str | None = None
    anchor_date = report_date
    statements_by_month: dict[str, list[StatementDataQualityRow]] = {}
    for st in raw_statements:
        st_date = st.period_end or st.period_start
        if st.period_start is not None:
            m_key = st.period_start.strftime("%Y-%m")
            statements_by_month.setdefault(m_key, []).append(st)
            if earliest_statement_month is None or m_key < earliest_statement_month:
                earliest_statement_month = m_key
            if latest_statement_month is None or m_key > latest_statement_month:
                latest_statement_month = m_key
        if st_date is not None and st_date <= report_date:
            end_key = st_date.strftime("%Y-%m")
            if latest_statement_month is None or end_key >= latest_statement_month:
                latest_statement_month = end_key
                anchor_date = st_date

    window_months = [
        f"{y:04d}-{m:02d}"
        for i in range(11, -1, -1)
        for y, m in (_shift_months(anchor_date.year, anchor_date.month, -i),)
    ]

    statements_by_account: dict[str, list[StatementDataQualityRow]] = {}
    for st in raw_statements:
        if st.status != BankStatementStatus.APPROVED or st.period_start is None:
            continue
        acc_key = (
            str(st.account_id)
            if st.account_id is not None
            else f"unlinked:{st.institution or 'Bank'}:{st.account_last4 or ''}"
        )
        statements_by_account.setdefault(acc_key, []).append(st)

    zero_change_verified_months: set[str] = set()
    tiny_plug_months: set[str] = set()
    material_gap_months: set[str] = set()
    material_gaps: list[str] = []

    for acc_stmts in statements_by_account.values():
        ordered = sorted(acc_stmts, key=lambda s: s.chain_sort_key)
        for s_prev, s_next in zip(ordered, ordered[1:], strict=False):
            if s_prev.period_end is None or s_next.period_start is None:
                continue
            prev_month = s_prev.period_end.strftime("%Y-%m")
            next_month = s_next.period_start.strftime("%Y-%m")
            missing_months = tuple(_months_between_exclusive(prev_month, next_month))
            has_date_gap = (s_next.period_start - s_prev.period_end).days > 1 or bool(missing_months)
            prev_close = s_prev.closing_balance
            next_open = s_next.effective_opening_balance()
            if prev_close is None or next_open is None:
                # A file that printed no balance proves nothing about the months between.
                continue
            abs_delta = abs(next_open - prev_close)

            if abs_delta <= account_service.CROSS_PERIOD_GAP_PLUG_TOLERANCE:
                if has_date_gap:
                    zero_change_verified_months.update(missing_months)
            elif Ratio.fraction(abs_delta, max(abs(prev_close), abs(next_open), Decimal("100"))).value < Decimal(
                "0.001"
            ):
                tiny_plug_months.update(missing_months or (next_month,))
            else:
                material_gap_months.update(missing_months or (next_month,))
                material_gaps.append((missing_months or (next_month,))[0])

    month_buckets: list[MonthContinuityBucket] = []
    total_gaps = 0

    for m_key in window_months:
        st_list = statements_by_month.get(m_key, [])
        if st_list:
            open_bal = st_list[0].effective_opening_balance()
            close_bal = st_list[-1].closing_balance
            month_buckets.append(
                MonthContinuityBucket(
                    month=m_key,
                    statement_count=len(st_list),
                    has_gap=False,
                    opening_balance=open_bal,
                    closing_balance=close_bal,
                    net_movement=close_bal - open_bal if open_bal is not None and close_bal is not None else None,
                    status="PENDING_PROCESSING" if any(s.status in pending_statuses for s in st_list) else "HEALTHY",
                )
            )
        else:
            in_span = (
                earliest_statement_month is not None
                and latest_statement_month is not None
                and earliest_statement_month <= m_key <= latest_statement_month
            )
            is_verified = m_key in (zero_change_verified_months | tiny_plug_months) and m_key not in material_gap_months
            is_gap = in_span and not is_verified
            if is_gap:
                total_gaps += 1
                status_missing: ContinuityStatus = "GAP_DETECTED"
            else:
                status_missing = "HEALTHY" if in_span and is_verified else "NO_DATA"
            month_buckets.append(
                MonthContinuityBucket(
                    month=m_key,
                    statement_count=0,
                    has_gap=is_gap,
                    opening_balance=None,
                    closing_balance=None,
                    net_movement=None,
                    status=status_missing,
                )
            )

    if material_gaps and total_gaps == 0:
        total_gaps = len(material_gaps)

    stats = await read_stats(db, user_id)
    posted_entry_count = await count_posted_journal_entries(db, user_id)
    has_unanchored_activity = not raw_statements and (stats.movements > 0 or posted_entry_count > 0)
    is_empty_ledger = not raw_statements and stats.movements == 0 and posted_entry_count == 0

    temporal_healthy = total_gaps == 0 and not has_unanchored_activity and not is_empty_ledger
    temporal_delta = total_gaps if not has_unanchored_activity else 1
    if temporal_healthy:
        if tiny_plug_months:
            temporal_summary = "Each statement starts near where the one before it ends"
            temporal_detail = "The differences are under 0.1% of the balance. No statement is missing for them."
        elif zero_change_verified_months:
            temporal_summary = "The balances follow each other across the months without a statement"
            temporal_detail = "Nothing moved in those months, so no statement is needed for them."
        else:
            temporal_summary = "Each statement starts where the one before it ends"
            temporal_detail = "No month is missing."
    elif is_empty_ledger:
        temporal_summary = "No statements uploaded yet"
        temporal_detail = "Upload your first bank or card statement."
    elif has_unanchored_activity:
        temporal_summary = "No statement covers the entries in your books"
        temporal_detail = "Upload the bank statements for them."
    else:
        temporal_summary = "Some months have no statement"
        temporal_detail = "The timeline below shows them."

    temporal_status = InvariantStatus(
        is_healthy=temporal_healthy,
        name="Statements follow each other",
        summary=temporal_summary,
        detail=temporal_detail,
        delta=Decimal(temporal_delta),
    )

    category_healthy = stats.to_confirm == 0 and not has_unanchored_activity
    category_delta = stats.to_confirm or (max(1, posted_entry_count) if has_unanchored_activity else 0)
    if category_healthy:
        category_summary = "Every movement has a category"
        category_detail = "Nothing waits in To Confirm."
    elif stats.to_confirm > 0:
        category_summary = "Some movements have no category"
        category_detail = "They are in the reports as To Confirm, because their text does not say what they were."
    else:
        category_summary = "Some entries have no uploaded statement behind them"
        category_detail = "Upload bank statements, so that the reports can be checked against them."

    category_status = InvariantStatus(
        is_healthy=category_healthy,
        name="Categories",
        summary=category_summary,
        detail=category_detail,
        delta=Decimal(category_delta),
    )

    unlinked_count = sum(
        1
        for s in raw_statements
        if not s.uploaded_document_id and (not s.file_hash or s.file_hash.startswith("unlinked"))
    )
    caliber_disagreed_count = sum(1 for s in raw_statements if s.caliber_agreed is False)
    lineage_healthy = (
        unlinked_count == 0 and caliber_disagreed_count == 0 and not has_unanchored_activity and not is_empty_ledger
    )
    lineage_delta = (
        (unlinked_count + caliber_disagreed_count) if not has_unanchored_activity else max(1, posted_entry_count)
    )
    if lineage_healthy:
        lineage_summary = "Full source-document-to-report lineage verified"
        lineage_detail = "Every report line traces directly to verified statement extraction evidence."
    elif is_empty_ledger:
        lineage_summary = "No source statements anchored yet"
        lineage_detail = "Upload your first statement to anchor report figures to source evidence."
    elif has_unanchored_activity:
        lineage_summary = "Some entries have no uploaded statement behind them"
        lineage_detail = "Upload the bank statements for them."
    elif caliber_disagreed_count > 0 and unlinked_count == 0:
        lineage_summary = "Two readings of a file did not agree"
        lineage_detail = "Two independent readings of a file disagreed. Compare its rows with the file."
    else:
        lineage_summary = "A statement has no stored file"
        lineage_detail = "Upload the file again."

    lineage_status = InvariantStatus(
        is_healthy=lineage_healthy,
        name="Entries lead back to a file",
        summary=lineage_summary,
        detail=lineage_detail,
        delta=Decimal(lineage_delta),
    )

    equation_pts = 40 if equation_healthy else 0
    temporal_pts = (
        25
        if temporal_healthy
        else (15 if (has_unanchored_activity or is_empty_ledger or total_gaps == 1) else max(0, 25 - total_gaps * 10))
    )
    if stats.movements == 0:
        category_pts = 10 if (has_unanchored_activity or is_empty_ledger) else 20
    else:
        category_pts = int(round(20 * (stats.movements - stats.to_confirm) / stats.movements))
    lineage_pts = 15 if lineage_healthy else 5

    total_score = max(0, min(100, equation_pts + temporal_pts + category_pts + lineage_pts))
    grade = (
        QualityGrade.A_AUDIT_READY
        if total_score >= 95
        else QualityGrade.B_BALANCED_GAPS
        if total_score >= 80
        else QualityGrade.C_ATTENTION_NEEDED
        if total_score >= 60
        else QualityGrade.D_OUT_OF_BALANCE
    )

    return PersonalDataQualityHealthResponse(
        score=total_score,
        grade=grade,
        as_of_date=report_date,
        currency=report_currency,
        equation_invariant=equation_status,
        temporal_continuity_invariant=temporal_status,
        category_invariant=category_status,
        lineage_anchors_invariant=lineage_status,
        timeline=month_buckets,
    )
