"""Shared reporting aggregation core (SQL balances, fx, account lines, net-income)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import DataProvenance
from src.book import OUTSIDE_ACCOUNT_NAME
from src.ledger import (
    NON_CASH_ASSET_CODES,
    AccountLike,
    AccountType,
    Direction,
    aggregate_account_balances_sql,
    aggregate_net_income_buckets,
    distinct_active_ledger_currencies,
    list_account_source_types,
    list_foreign_currency_translation_lines,
    list_user_accounts,
    suggest_account_nature,
)
from src.observability import ErrorIds, get_logger
from src.platform import require_base_currency
from src.pricing import (
    FxWarning,
    ManualValuationLiquidityClass,
    PrefetchedFxRates,
    PricingError,
    get_average_rate,
    get_exchange_rate,
)
from src.reporting.base.nature_policy import ALLOCATION_CLASS_BY_NATURE
from src.reporting.extension.reporting_calc import (
    ReportError,
    _combine_provenance,
    _provenance_from_source_type,
    _quantize_money,
)

logger = get_logger(__name__)

REPORTING_QUANTITY_UNIT = "units"


def _restate_unrounded(amount: Decimal | int | str, rate: Decimal) -> Decimal:
    """Multiply normalized Decimal amount by rate without intermediate rounding."""
    return Decimal(str(amount)) * rate


async def _prefetch_fx_rates(
    db: AsyncSession,
    fx_needs: Sequence[tuple[str, str, date, date | None, date | None]],
    context_label: str,
    *,
    fx_warnings: list[FxWarning] | None = None,
    prefetched_cls: Any = PrefetchedFxRates,
    **log_extra: Any,
) -> PrefetchedFxRates:
    """Batch-prefetch FX rates for reporting queries and translate PricingError to ReportError."""
    fx_rates: PrefetchedFxRates = prefetched_cls(fx_warnings, lazy_load=False, derive_stored=True)
    if fx_needs:
        try:
            await fx_rates.prefetch(db, list(fx_needs))
        except PricingError as exc:
            logger.error(
                f"FX pre-fetch failed for {context_label}",
                error_id=ErrorIds.REPORT_GENERATION_FAILED,
                error=str(exc),
                **log_extra,
            )
            raise ReportError(str(exc)) from exc
    return fx_rates


def _require_prefetched_rate(
    fx_rates: PrefetchedFxRates,
    source_currency: str,
    target_currency: str,
    rate_date: date,
    average_start: date | None = None,
    average_end: date | None = None,
    *,
    include_date_in_error: bool = True,
) -> Decimal:
    """Return 1 for target currency or resolve a prefetched rate, raising ReportError if missing."""
    source = source_currency.upper()
    target = target_currency.upper()
    if source == target:
        return Decimal("1")
    rate = (
        fx_rates.get_rate(source_currency, target_currency, rate_date)
        if average_start is None and average_end is None
        else fx_rates.get_rate(source_currency, target_currency, rate_date, average_start, average_end)
    )
    if rate is None:
        suffix = f" on {rate_date}" if include_date_in_error else ""
        raise ReportError(f"No FX rate available for {source}/{target}{suffix}")
    return rate


def _build_account_lines(
    accounts: Sequence[AccountLike],
    balances: dict[UUID, Decimal],
    filter_type: AccountType,
    provenance_by_account: dict[UUID, DataProvenance | None] | None = None,
    native_balances: dict[UUID, Decimal] | None = None,
    statement_account_ids: frozenset[UUID] = frozenset(),
) -> list[dict[str, Any]]:
    items = sorted(
        (
            account
            for account in accounts
            if account.type == filter_type
            and not (
                _made_by_program(account)
                # Both amounts: a balance without an exchange rate converts to 0.00 and is not empty.
                and not _quantize_money(balances.get(account.id, Decimal("0")))
                and not _quantize_money((native_balances or {}).get(account.id, Decimal("0")))
            )
        ),
        key=lambda acc: acc.name.lower(),
    )
    return [
        {
            "account_id": account.id,
            "name": account.name,
            "type": account.type,
            "parent_id": account.parent_id,
            "amount": _quantize_money(balances.get(account.id, Decimal("0"))),
            "provenance": provenance_by_account.get(account.id) if provenance_by_account is not None else None,
            "source_currency": account.currency.upper(),
            **(
                {"native_amount": _quantize_money(native_balances.get(account.id, Decimal("0")))}
                if native_balances is not None
                else {}
            ),
            "allocation_asset_class": _ledger_allocation_asset_class(account, account.id in statement_account_ids),
            "allocation_liquidity_class": _ledger_allocation_liquidity_class(account),
            "allocation_source_type": "ledger_account",
        }
        for account in items
    ]


def _line_total(lines: Sequence[dict[str, Any]]) -> Decimal:
    return _quantize_money(sum((Decimal(str(line["amount"])) for line in lines), Decimal("0")))


def _holds_securities(account: AccountLike) -> bool:
    return (account.code or "").strip().upper() in NON_CASH_ASSET_CODES


def _made_by_program(account: AccountLike) -> bool:
    """Whether no person and no statement asked for this account. At 0.00 it has no line."""
    return (
        account.is_system
        or _holds_securities(account)
        or (account.type == AccountType.EQUITY and account.name == OUTSIDE_ACCOUNT_NAME)
    )


def _ledger_allocation_asset_class(account: AccountLike, has_statement: bool) -> str:
    if account.type == AccountType.LIABILITY:
        return "liability"
    if account.type != AccountType.ASSET:
        return "other"
    # What was said or suggested of the account, else the guess of the cash-flow statement.
    nature = account.nature or suggest_account_nature(
        account_type=account.type, name=account.name, code=account.code, custody_bound=has_statement
    )
    if nature is None:
        return "public_equity" if _holds_securities(account) else "other"
    return ALLOCATION_CLASS_BY_NATURE.get(nature, "other")


def _ledger_allocation_liquidity_class(account: AccountLike) -> str:
    return (
        ManualValuationLiquidityClass.LIABILITY.value
        if account.type == AccountType.LIABILITY
        else ManualValuationLiquidityClass.LIQUID.value
    )


def _single_source_currency(source_currencies: set[str], target_currency: str) -> str:
    return next(iter(source_currencies)) if len(source_currencies) == 1 else target_currency


async def _load_accounts(
    db: AsyncSession, user_id: UUID, account_types: tuple[AccountType, ...] | None = None
) -> Sequence[AccountLike]:
    return await list_user_accounts(db, user_id, account_types=account_types)


async def _get_fx_rates_map(
    db: AsyncSession,
    currencies: set[str],
    target_currency: str,
    rate_date: date,
    *,
    fx_warnings: list[FxWarning] | None = None,
) -> dict[str, Decimal]:
    """Fetch FX rates for multiple currencies to target currency."""
    target = target_currency.upper()
    rates: dict[str, Decimal] = {}
    for currency in currencies:
        source = currency.upper()
        if source == target:
            rates[source] = Decimal("1")
            continue
        try:
            rates[source] = await get_exchange_rate(db, source, target, rate_date, lazy_load=False, derive_stored=True)
        except PricingError as exc:
            warning: FxWarning = {
                "type": "missing_fx_rate_partial_skip",
                "base_currency": source,
                "quote_currency": target,
                "rate_date": rate_date.isoformat(),
            }
            if fx_warnings is not None and warning not in fx_warnings:
                fx_warnings.append(warning)
            logger.warning(
                "Skipping unconvertible reporting currency because FX rate is unavailable",
                error_id=ErrorIds.REPORT_FX_FALLBACK,
                currency=source,
                target_currency=target,
                rate_date=rate_date.isoformat(),
                error=str(exc),
            )
    return rates


async def _distinct_ledger_currencies(
    db: AsyncSession,
    user_id: UUID,
    account_types: Sequence[AccountType],
    as_of_date: date,
    *,
    start_date: date | None = None,
) -> set[str]:
    return await distinct_active_ledger_currencies(
        db,
        user_id,
        account_types,
        as_of_date,
        start_date=start_date,
    )


async def _aggregate_balances_sql(
    db: AsyncSession,
    user_id: UUID,
    account_types: tuple[AccountType, ...],
    target_currency: str,
    as_of_date: date,
    *,
    start_date: date | None = None,
    base_currency: str | None = None,
    fx_warnings: list[FxWarning] | None = None,
    included_currencies: set[str] | None = None,
    native_balances: dict[UUID, Decimal] | None = None,
) -> dict[UUID, Decimal]:
    """Aggregate account balances using SQL SUM/GROUP BY with FX conversion."""
    currencies = await _distinct_ledger_currencies(db, user_id, account_types, as_of_date, start_date=start_date)
    if not currencies:
        return {}

    fx_rates = await _get_fx_rates_map(db, currencies, target_currency, as_of_date, fx_warnings=fx_warnings)
    if not fx_rates and native_balances is None:
        return {}
    if included_currencies is not None:
        included_currencies.update(fx_rates.keys())

    effective_base = (
        require_base_currency(base_currency) if (AccountType.EQUITY in account_types and fx_rates) else None
    )
    rows = await aggregate_account_balances_sql(
        db,
        user_id,
        account_types,
        target_currency,
        as_of_date,
        fx_rates,
        start_date=start_date,
        effective_base_currency=effective_base,
        include_native_balances=native_balances is not None,
    )
    if native_balances is not None:
        for row in rows:
            native_balances[row.account_id] = row.native_balance
    if not fx_rates:
        return {}
    return {row.account_id: row.balance for row in rows}


async def _aggregate_account_provenance(
    db: AsyncSession,
    user_id: UUID,
    account_types: tuple[AccountType, ...],
    as_of_date: date,
    *,
    start_date: date | None = None,
    included_currencies: set[str] | None = None,
) -> dict[UUID, DataProvenance | None]:
    """Aggregate normalized provenance per account for report line read models."""
    if included_currencies is not None and not included_currencies:
        return {}

    rows = await list_account_source_types(
        db,
        user_id,
        account_types,
        as_of_date,
        start_date=start_date,
        included_currencies=included_currencies,
    )
    provenance_inputs: dict[UUID, list[DataProvenance | None]] = {}
    for row in rows:
        provenance_inputs.setdefault(row.account_id, []).append(_provenance_from_source_type(row.source_type))
    return {account_id: _combine_provenance(vals) for account_id, vals in provenance_inputs.items()}


async def _aggregate_net_income_sql(
    db: AsyncSession,
    user_id: UUID,
    target_currency: str,
    as_of_date: date,
    *,
    start_date: date | None = None,
    fx_warnings: list[FxWarning] | None = None,
) -> tuple[Decimal, Decimal]:
    """Aggregate net income and spot-vs-average translation variance using period-average FX rates."""
    pnl_types = (AccountType.INCOME, AccountType.EXPENSE)

    currencies = await _distinct_ledger_currencies(db, user_id, pnl_types, as_of_date, start_date=start_date)
    if not currencies:
        return Decimal("0"), Decimal("0")

    effective_start = start_date if start_date is not None else date.min
    fx_rate_map: dict[str, Decimal] = {}
    for source in currencies:
        if source == target_currency:
            fx_rate_map[source] = Decimal("1")
            continue
        try:
            fx_rate_map[source] = await get_average_rate(
                db,
                source,
                target_currency,
                effective_start,
                as_of_date,
                fx_warnings=fx_warnings,
                lazy_load=False,
                derive_stored=True,
            )
        except PricingError as exc:
            raise ReportError(str(exc)) from exc

    spot_rate_map = await _get_fx_rates_map(db, currencies, target_currency, as_of_date, fx_warnings=fx_warnings)
    rows = await aggregate_net_income_buckets(
        db,
        user_id,
        as_of_date,
        start_date=start_date,
    )

    net_income = Decimal("0")
    net_income_spot = Decimal("0")
    for row in rows:
        currency_upper = row.currency.upper()
        fx_rate = fx_rate_map.get(currency_upper)
        if fx_rate is None:
            raise ReportError(f"Missing FX rate for {currency_upper}/{target_currency} - data consistency error")
        sign = Decimal("1") if row.direction == Direction.CREDIT else Decimal("-1")
        net_income += sign * _restate_unrounded(row.total, fx_rate)
        spot_rate = spot_rate_map.get(currency_upper)
        if spot_rate is None:
            raise ReportError(f"Missing spot FX rate for {currency_upper}/{target_currency} - data consistency error")
        net_income_spot += sign * _restate_unrounded(row.total, spot_rate)

    return net_income, net_income_spot - net_income


async def _aggregate_equity_translation_variance_sql(
    db: AsyncSession,
    user_id: UUID,
    target_currency: str,
    as_of_date: date,
    *,
    base_currency: str | None = None,
    fx_warnings: list[FxWarning] | None = None,
    quantize: bool = True,
) -> Decimal:
    """Compute translation variance on equity contributions and non-base foreign-currency lines (#2664, #3380)."""
    target = target_currency.upper()
    effective_base = require_base_currency(base_currency)

    all_rows = await list_foreign_currency_translation_lines(
        db, user_id, target, as_of_date, base_currency=effective_base
    )
    rows = []
    needed_currencies: set[str] = set()
    for row in all_rows:
        curr = row.currency.upper()
        entry_base = (row.base_currency or effective_base).upper()
        if curr == entry_base:
            continue
        # When viewing in base currency, aggregate_account_balances_sql already holds EQUITY lines with
        # non-null fx_rate at their historical rate; when viewing in another currency, all EQUITY lines
        # are translated at closing spot rate and must be included here.
        if row.account_type == AccountType.EQUITY and target == entry_base and row.fx_rate is not None:
            continue
        rows.append(row)
        needed_currencies.add(curr)
        needed_currencies.add(entry_base)

    if not rows:
        return Decimal("0.00") if quantize else Decimal("0")

    spot_rates = await _get_fx_rates_map(db, needed_currencies, target, as_of_date, fx_warnings=fx_warnings)
    total_variance = Decimal("0")
    for row in rows:
        curr = row.currency.upper()
        entry_base = (row.base_currency or effective_base).upper()
        spot_curr_to_target = Decimal("1") if curr == target else spot_rates.get(curr)
        spot_base_to_target = Decimal("1") if entry_base == target else spot_rates.get(entry_base)
        if spot_curr_to_target is None or spot_base_to_target is None:
            continue
        if row.fx_rate is not None:
            hist_rate = Decimal(str(row.fx_rate))
        else:
            try:
                hist_rate = await get_exchange_rate(
                    db, curr, entry_base, row.entry_date, lazy_load=False, derive_stored=True
                )
            except PricingError as exc:
                warning: FxWarning = {
                    "type": "missing_fx_rate_historical_translation",
                    "base_currency": curr,
                    "quote_currency": entry_base,
                    "rate_date": row.entry_date.isoformat(),
                    "message": str(exc),
                }
                if fx_warnings is not None and warning not in fx_warnings:
                    fx_warnings.append(warning)
                logger.warning(
                    "Missing historical FX rate for translation variance",
                    error_id=ErrorIds.REPORT_FX_FALLBACK,
                    currency=curr,
                    target_currency=entry_base,
                    rate_date=row.entry_date.isoformat(),
                    error=str(exc),
                )
                continue

        sign = (
            (Decimal("1") if row.direction == Direction.DEBIT else Decimal("-1"))
            if row.account_type == AccountType.ASSET
            else (Decimal("-1") if row.direction == Direction.CREDIT else Decimal("1"))
        )
        rate_delta = spot_curr_to_target - (hist_rate * spot_base_to_target)
        total_variance += sign * Decimal(str(row.amount)) * rate_delta

    return _quantize_money(total_variance) if quantize else total_variance
