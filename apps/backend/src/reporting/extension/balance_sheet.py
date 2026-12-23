"""Balance sheet generation."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import re
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import DataProvenance
from src.ledger import AccountNature, AccountType, RevaluationError, calculate_unrealized_fx_gains
from src.observability import ErrorIds, get_logger
from src.platform import ServiceUnavailableError, require_base_currency
from src.pricing import FxWarning, PricingError, build_manual_valuation_lines, get_exchange_rate
from src.reporting.base.balance_sheet_calculator import (
    absorb_translation_rounding,
    calculate_balance_sheet_equation,
    calculate_currency_translation_adjustment,
)
from src.reporting.base.types import DEFAULT_INCLUDE_RESTRICTED
from src.reporting.extension._core import (
    _aggregate_account_provenance,
    _aggregate_balances_sql,
    _aggregate_equity_translation_variance_sql,
    _aggregate_net_income_sql,
    _build_account_lines,
    _line_total,
    _load_accounts,
)
from src.portfolio import build_portfolio_market_adjustment_lines
from src.reporting.extension.reporting_calc import (
    ReportError,
    _combine_provenance,
    _normalize_currency,
    _quantize_money,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

logger = get_logger(__name__)


def _excluded_holdings(excluded_lines: Sequence[dict]) -> list[dict[str, object]]:
    """Group scope-excluded manual valuation lines by asset class (#2645)."""
    grouped: dict[str, list[dict]] = {}
    for line in excluded_lines:
        grouped.setdefault(str(line["allocation_asset_class"]), []).append(line)
    rows: list[dict[str, object]] = []
    for asset_class, lines in sorted(grouped.items()):
        warnings = [line["conversion_warning"] for line in lines if line["amount"] is None]
        if warnings:
            rows.append(
                {
                    "asset_class": asset_class,
                    "total_assets": None,
                    "total_liabilities": None,
                    "net_worth": None,
                    "warnings": warnings,
                }
            )
            continue
        total_assets = sum(
            (Decimal(str(line["amount"])) for line in lines if line["type"] != AccountType.LIABILITY), Decimal("0")
        )
        total_liabilities = sum(
            (Decimal(str(line["amount"])) for line in lines if line["type"] == AccountType.LIABILITY), Decimal("0")
        )
        rows.append(
            {
                "asset_class": asset_class,
                "total_assets": _quantize_money(total_assets),
                "total_liabilities": _quantize_money(total_liabilities),
                "net_worth": _quantize_money(total_assets - total_liabilities),
                "warnings": [],
            }
        )
    return rows


_MISSING_FX_PAIR_RE = re.compile(r"Missing FX rate for ([A-Z]{3})/([A-Z]{3})")


async def _compute_unrealized_fx_gain_loss(
    db: AsyncSession,
    user_id: UUID,
    *,
    as_of_date: date,
    target_currency: str,
    base_currency: str | None = None,
    fx_warnings: list[FxWarning] | None = None,
    quantize: bool = True,
) -> Decimal:
    """Compute unrealized FX gain/loss in target_currency as of as_of_date."""
    normalized_target = _normalize_currency(target_currency)
    try:
        fx_revaluation = await calculate_unrealized_fx_gains(db, user_id, as_of_date, base_currency)
        raw_unrealized = fx_revaluation.total_unrealized_gain_loss
        base_curr = require_base_currency(getattr(fx_revaluation, "base_currency", None) or base_currency)
        if normalized_target != base_curr:
            try:
                rate = await get_exchange_rate(
                    db, base_curr, normalized_target, as_of_date, lazy_load=False, derive_stored=True
                )
                raw_unrealized = raw_unrealized * rate
            except PricingError as exc:
                if fx_warnings is not None:
                    fx_warnings.append(
                        {
                            "type": "missing_fx_rate_target_currency",
                            "base_currency": base_curr,
                            "quote_currency": normalized_target,
                            "rate_date": as_of_date.isoformat(),
                            "as_of_date": as_of_date.isoformat(),
                            "message": str(exc),
                        }
                    )
                logger.warning(
                    "Failed to convert unrealized FX to target currency",
                    error_id=ErrorIds.REPORT_FX_FALLBACK,
                    error=str(exc),
                )
                return Decimal("0.00") if quantize else Decimal("0")
        return _quantize_money(raw_unrealized) if quantize else raw_unrealized
    except RevaluationError as exc:
        if "Missing FX rate" not in str(exc):
            raise ReportError(str(exc)) from exc
        if fx_warnings is not None:
            warning: FxWarning = {
                "type": "missing_fx_revaluation_partial_skip",
                "as_of_date": as_of_date.isoformat(),
                "message": str(exc),
            }
            match = _MISSING_FX_PAIR_RE.search(str(exc))
            if match:
                warning["base_currency"] = match.group(1)
                warning["quote_currency"] = match.group(2)
            fx_warnings.append(warning)
        logger.warning(
            "Skipping unrealized FX revaluation because FX rate is unavailable",
            error_id=ErrorIds.REPORT_FX_FALLBACK,
            as_of_date=as_of_date.isoformat(),
            error=str(exc),
        )
        return Decimal("0.00") if quantize else Decimal("0")


async def generate_balance_sheet(
    db: AsyncSession,
    user_id: UUID,
    *,
    as_of_date: date,
    currency: str | None = None,
    base_currency: str | None = None,
    include_restricted: bool = DEFAULT_INCLUDE_RESTRICTED,
    include_trust_signals: bool = True,
    account_natures: dict[UUID, AccountNature | None] | None = None,
) -> dict[str, object]:
    """Generate balance sheet report as of a given date.

    ``account_natures`` collects the nature of each account on the sheet, which the framework statement needs.
    """
    base_curr = require_base_currency(base_currency or currency)
    target_currency = _normalize_currency(currency or base_curr)
    fx_warnings: list[FxWarning] = []
    portfolio_warnings: list[FxWarning] = []
    account_types = (AccountType.ASSET, AccountType.LIABILITY, AccountType.EQUITY)
    accounts = await _load_accounts(db, user_id, account_types)
    if account_natures is not None:
        account_natures.update((account.id, account.nature) for account in accounts)
    included_ledger_currencies: set[str] = set()
    native_balances: dict[UUID, Decimal] = {}

    try:
        balances = await _aggregate_balances_sql(
            db,
            user_id,
            account_types,
            target_currency,
            as_of_date,
            base_currency=base_curr,
            fx_warnings=fx_warnings,
            included_currencies=included_ledger_currencies,
            native_balances=native_balances,
        )
    except ReportError:
        raise
    except SQLAlchemyError as exc:
        logger.error("Balance sheet aggregation failed", error_id=ErrorIds.REPORT_GENERATION_FAILED, error=str(exc))
        raise ServiceUnavailableError("Report database query failed") from exc

    for account in accounts:
        balances.setdefault(account.id, Decimal("0"))

    provenance_by_account: dict[UUID, DataProvenance | None] = (
        await _aggregate_account_provenance(
            db, user_id, account_types, as_of_date, included_currencies=included_ledger_currencies
        )
        if include_trust_signals
        else {}
    )

    assets, liabilities, equity = (
        _build_account_lines(
            accounts,
            balances,
            acct_type,
            provenance_by_account=provenance_by_account,
            native_balances=native_balances,
        )
        for acct_type in account_types
    )
    try:
        portfolio_adjustments = await build_portfolio_market_adjustment_lines(
            db,
            user_id,
            as_of_date=as_of_date,
            target_currency=target_currency,
            asset_lines=assets,
            warnings=portfolio_warnings,
        )
    except PricingError as exc:
        raise ReportError(str(exc)) from exc
    excluded_valuation_lines: list[dict] = []
    ledger_liabilities_before = _line_total(liabilities)
    try:
        valuation_assets, valuation_liabilities = await build_manual_valuation_lines(
            db,
            user_id,
            as_of_date=as_of_date,
            target_currency=target_currency,
            include_restricted=include_restricted,
            warnings=portfolio_warnings,
            excluded_lines=excluded_valuation_lines,
            liability_lines=liabilities,
        )
    except PricingError as exc:
        raise ReportError(str(exc)) from exc
    excluded_ledger_liabilities = ledger_liabilities_before - _line_total(liabilities)
    assets.extend(portfolio_adjustments)
    assets.extend(valuation_assets)
    liabilities.extend(valuation_liabilities)

    total_assets = _line_total(assets)
    total_liabilities = _line_total(liabilities)
    total_equity = _line_total(equity)

    try:
        net_income_raw, pnl_translation_variance = await _aggregate_net_income_sql(
            db, user_id, target_currency, as_of_date, fx_warnings=fx_warnings
        )
    except ReportError:
        raise
    except SQLAlchemyError as exc:
        logger.error("Net income aggregation failed", error_id=ErrorIds.REPORT_GENERATION_FAILED, error=str(exc))
        raise ServiceUnavailableError("Report database query failed") from exc

    net_income = _quantize_money(net_income_raw)
    is_presentation_currency = target_currency.upper() != base_curr
    is_multicurrency = bool(included_ledger_currencies - {target_currency})
    if is_presentation_currency and not is_multicurrency:
        unrealized_fx_raw = Decimal("0")
        unrealized_fx = Decimal("0.00")
    else:
        unrealized_fx_raw = await _compute_unrealized_fx_gain_loss(
            db,
            user_id,
            as_of_date=as_of_date,
            target_currency=target_currency,
            base_currency=base_curr,
            fx_warnings=fx_warnings,
            quantize=False,
        )
        unrealized_fx = _quantize_money(unrealized_fx_raw)
    net_worth_adjustment = _quantize_money(
        _line_total(portfolio_adjustments)
        + _line_total(valuation_assets)
        - _line_total(valuation_liabilities)
        + excluded_ledger_liabilities
    )

    if is_multicurrency:
        equity_translation_variance_raw = await _aggregate_equity_translation_variance_sql(
            db, user_id, target_currency, as_of_date, base_currency=base_curr, fx_warnings=fx_warnings, quantize=False
        )
        cta_unrounded = calculate_currency_translation_adjustment(
            is_multicurrency=is_multicurrency,
            pnl_translation_variance=pnl_translation_variance,
            unrealized_fx=unrealized_fx_raw,
            equity_translation_variance=equity_translation_variance_raw,
            quantize=False,
        )
        cta_adjustment = _quantize_money(cta_unrounded)
        ledger_assets_raw = sum(
            (balances.get(acc.id, Decimal("0")) for acc in accounts if acc.type == AccountType.ASSET),
            Decimal("0"),
        )
        ledger_liabilities_raw = sum(
            (balances.get(acc.id, Decimal("0")) for acc in accounts if acc.type == AccountType.LIABILITY),
            Decimal("0"),
        )
        ledger_equity_raw = sum(
            (balances.get(acc.id, Decimal("0")) for acc in accounts if acc.type == AccountType.EQUITY),
            Decimal("0"),
        )
        unrounded_delta = ledger_assets_raw - (
            ledger_liabilities_raw + ledger_equity_raw + net_income_raw + unrealized_fx_raw + cta_unrounded
        )
        rounding_residual = calculate_balance_sheet_equation(
            total_assets=total_assets,
            total_liabilities=total_liabilities,
            total_equity=total_equity,
            net_income=net_income,
            unrealized_fx=unrealized_fx,
            net_worth_adjustment=net_worth_adjustment,
            cta_adjustment=cta_adjustment,
        ).equation_delta
        cta_adjustment = absorb_translation_rounding(
            cta_adjustment=cta_adjustment,
            residual=rounding_residual,
            rounded_figure_count=len(assets) + len(liabilities) + len(equity) + 4,
            unrounded_delta=unrounded_delta,
        )
    else:
        cta_adjustment = Decimal("0.00")

    totals = calculate_balance_sheet_equation(
        total_assets=total_assets,
        total_liabilities=total_liabilities,
        total_equity=total_equity,
        net_income=net_income,
        unrealized_fx=unrealized_fx,
        net_worth_adjustment=net_worth_adjustment,
        cta_adjustment=cta_adjustment,
    )
    aggregate_provenance = _combine_provenance([line.get("provenance") for line in (*assets, *liabilities, *equity)])

    opening_balance_warnings: list[FxWarning] = []
    if include_trust_signals:
        from src.ledger import get_opening_balance_readiness

        readiness = await get_opening_balance_readiness(db, user_id)
        if readiness.get("needs_opening_balance"):
            earliest = readiness.get("earliest_activity_date")
            warning: FxWarning = {
                "type": "missing_opening_balance",
                "as_of_date": as_of_date.isoformat(),
                "message": (
                    "Activity is recorded without an opening balance, so account totals "
                    "reflect only period movement, not the starting position. Record "
                    "opening balances to trust this total."
                ),
            }
            if earliest is not None:
                warning["earliest_activity_date"] = earliest.isoformat()
            opening_balance_warnings.append(warning)

    return {
        "as_of_date": as_of_date,
        "currency": target_currency,
        "assets": assets,
        "liabilities": liabilities,
        "equity": equity,
        "provenance": aggregate_provenance,
        "total_assets": totals.total_assets,
        "total_liabilities": totals.total_liabilities,
        "total_equity": totals.total_equity,
        "net_income": totals.net_income,
        "unrealized_fx_gain_loss": totals.unrealized_fx,
        "net_worth_adjustment_gain_loss": totals.net_worth_adjustment,
        "cta_adjustment": totals.cta_adjustment,
        "fx_warnings": fx_warnings,
        "portfolio_warnings": portfolio_warnings,
        "opening_balance_warnings": opening_balance_warnings,
        "excluded_holdings": _excluded_holdings(excluded_valuation_lines),
        "equation_delta": totals.equation_delta,
        "is_balanced": totals.is_balanced,
    }
