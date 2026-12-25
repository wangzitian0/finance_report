"""Brokerage statement position parsing and import."""

from __future__ import annotations

import re
from calendar import monthrange
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from src.audit.money import Currency, InvalidCurrencyError, to_money
from src.extraction.extension._base import _tolerant_parse_date
from src.extraction.extension.read_ports import atomic_position_column_limits
from src.extraction.orm.layer2 import AssetType


@dataclass(frozen=True)
class BrokeragePositionSnapshot:
    """Brokerage position snapshot before persistence."""

    snapshot_date: date | None
    asset_identifier: str
    broker: str
    quantity: Decimal
    market_value: Decimal
    currency: str
    asset_type: AssetType | None = None
    sector: str | None = None
    geography: str | None = None
    cost_basis: Decimal | None = None
    unit_cost: Decimal | None = None


_BROKER_ALIASES = (
    ("Interactive Brokers", ("interactive brokers", "ibkr", "ib llc")),
    ("Moomoo", ("moomoo", "futu sg")),
    ("Futu", ("futu", "富途")),
    ("Fidelity", ("fidelity", "fidelity investments", "national financial services")),
    ("Charles Schwab", ("charles schwab", "schwab one", "schwab & co")),
    ("Pershing", ("pershing", "pershing llc", "bny mellon")),
    ("Vanguard", ("vanguard",)),
    ("E*TRADE", ("e*trade", "etrade")),
    ("TD Ameritrade", ("td ameritrade",)),
    ("Saxo", ("saxo bank", "saxo markets")),
    ("Tiger Brokers", ("tiger brokers", "tiger trade")),
)


def _clean_decimal(value: Any, *, field: str = "amount", row: object | None = None) -> Decimal | None:
    """Parse an amount, return ``None`` for empty/non-numeric text, and reject NaN/Infinity (#2649)."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        parsed = value
    else:
        text = str(value).strip().replace(",", "")
        if not text or text.upper() in {"N/A", "UNKNOWN", "NULL", "NONE"}:
            return None
        try:
            parsed = Decimal(text)
        except InvalidOperation:
            return None
    if not parsed.is_finite():
        subject = f"Position {str(row).strip()[:40]!r}: the {field}" if row is not None else f"The {field}"
        raise ValueError(f"{subject} {str(value)[:40]!r} is not a number.")
    return parsed


def _position_money(identifier: object, value: Decimal) -> Decimal:
    """Round a position market value to cents, or reject out-of-range precision (#2649)."""
    try:
        return to_money(value)
    except InvalidOperation as exc:
        raise ValueError(
            f"Position {str(identifier).strip()[:40]!r}: the market value {value} is out of range."
        ) from exc


def _parse_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text.upper() == "UNKNOWN":
        return None
    if re.fullmatch(r"\d{4}-\d{2}", text):
        year, month = (int(part) for part in text.split("-"))
        try:
            return date(year, month, monthrange(year, month)[1])
        except ValueError:
            return None
    if re.fullmatch(r"\d{4}/\d{2}/\d{2}", text):
        text = text.replace("/", "-")
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _coerce_date(value: Any) -> date | None:
    """Parse ISO, YYYY-MM, or common non-ISO date strings into a date (#2661)."""
    parsed = _parse_date(value)
    if parsed is not None:
        return parsed
    if value is None:
        return None
    text = str(value).strip()
    return None if re.fullmatch(r"\d{4}-\d{2}", text) else _tolerant_parse_date(text)


def _statement_dict(payload: dict[str, Any]) -> dict[str, Any]:
    """Return nested ``statement`` mapping or an empty dict."""
    statement = payload.get("statement")
    return statement if isinstance(statement, dict) else {}


def _statement_date(payload: dict[str, Any]) -> date | None:
    statement = _statement_dict(payload)
    for container in (payload, statement):
        for key in ("snapshot_date", "as_of_date", "period_end"):
            if parsed := _parse_date(container.get(key)):
                return parsed
    return None


def _payload_currency(payload: dict[str, Any], default: str = "USD") -> str:
    statement = _statement_dict(payload)
    return str(payload.get("currency") or statement.get("currency") or default).upper()


def _asset_type(value: Any) -> AssetType | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    aliases = {
        "fund": AssetType.MUTUAL_FUND,
        "money_market": AssetType.MUTUAL_FUND,
        "stock_and_options": AssetType.OTHER,
        "equity": AssetType.STOCK,
    }
    if text in aliases:
        return aliases[text]
    try:
        return AssetType(text)
    except ValueError:
        return None


def broker_of(institution: str | None) -> str:
    """The broker that holds what a file of ``institution`` lists."""
    broker = detect_broker(filename=None, institution=institution, text=None)
    return (institution or broker) if broker == "Unknown Broker" else broker


def detect_broker(*, filename: str | None, institution: str | None, text: str | None) -> str:
    """Detect broker from filename, institution, or extracted text."""
    haystack = " ".join(part for part in (filename, institution, text) if part).lower()
    for broker, aliases in _BROKER_ALIASES:
        if any(alias in haystack for alias in aliases):
            return broker
    return "Unknown Broker"


def looks_like_brokerage_document(
    *,
    filename: str | None = None,
    institution: str | None = None,
) -> bool:
    """Pre-extraction prompt routing check using filename and institution (#1139 )."""
    return detect_broker(filename=filename, institution=institution, text=None) != "Unknown Broker"


def looks_like_brokerage_payload(
    payload: dict[str, Any] | None,
    *,
    filename: str | None = None,
    institution: str | None = None,
) -> bool:
    """Return whether parsed extraction output should enter the brokerage import path."""
    if not isinstance(payload, dict):
        return False
    if payload.get("source_type") in {"bank_statement", "brokerage_statement"}:
        return payload["source_type"] == "brokerage_statement"
    if any(payload.get(key) for key in ("positions", "holdings", "securities")):
        return True
    statement = _statement_dict(payload)
    broker = detect_broker(
        filename=filename or str(payload.get("file") or ""),
        institution=institution or payload.get("institution") or statement.get("institution"),
        text=str(payload),
    )
    return broker != "Unknown Broker"


def _iter_structured_positions(payload: dict[str, Any]) -> list[dict[str, Any]]:
    for container in (payload, _statement_dict(payload)):
        for key in ("positions", "holdings", "securities"):
            value = container.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def _optional_str(value: Any) -> str | None:
    return str(value).strip() if value else None


def _first_present(item: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in item and item[key] is not None:
            return item[key]
    return None


def _structured_position(
    item: dict[str, Any], identifier: object, broker: str, snapshot_date: date | None, default_currency: str
) -> BrokeragePositionSnapshot:
    """One listed holding, rounded to what ``AtomicPosition`` stores. ``ValueError`` says why it cannot be."""
    quantity = _clean_decimal(
        item.get("quantity") or item.get("qty") or item.get("position"), field="quantity", row=identifier
    )
    market_value = _clean_decimal(
        item.get("market_value") or item.get("value") or item.get("marketValue"), field="market_value", row=identifier
    )
    if quantity is None or market_value is None:
        raise ValueError("The file gives no quantity or no market value.")
    cost_basis = _clean_decimal(
        _first_present(item, ("cost_basis", "total_cost", "total_cost_basis", "book_value", "costBasis")),
        field="cost_basis",
        row=identifier,
    )
    unit_cost = _clean_decimal(
        _first_present(
            item, ("unit_cost", "average_cost", "avg_cost", "cost_price", "cost_per_share", "unitCost", "averageCost")
        ),
        field="unit_cost",
        row=identifier,
    )
    snapshot = BrokeragePositionSnapshot(
        snapshot_date=_parse_date(item.get("snapshot_date") or item.get("as_of_date")) or snapshot_date,
        asset_identifier=str(identifier).strip(),
        broker=str(item.get("broker") or broker),
        quantity=quantity,
        market_value=_position_money(identifier, market_value),
        currency=str(item.get("currency") or default_currency).upper(),
        asset_type=_asset_type(item.get("asset_type") or item.get("asset_class")),
        sector=_optional_str(item.get("sector")),
        geography=_optional_str(item.get("geography")),
        cost_basis=_position_money(identifier, cost_basis) if cost_basis is not None else None,
        unit_cost=unit_cost,
    )
    return _within_columns(snapshot)


def _within_columns(snapshot: BrokeragePositionSnapshot) -> BrokeragePositionSnapshot:
    """Round to the ``AtomicPosition`` column limits (#2649). ``ValueError`` says what does not fit."""
    limits = atomic_position_column_limits()
    for field in ("asset_identifier", "broker", "currency", "sector", "geography"):
        text = getattr(snapshot, field)
        limit = limits.str_lengths[field]
        if text is not None and "\x00" in text:
            raise ValueError(f"The {field} contains a NUL character.")
        if text is not None and limit is not None and len(text) > limit:
            raise ValueError(f"The {field} has {len(text)} characters. The limit is {limit}.")
    try:
        Currency(snapshot.currency)
    except InvalidCurrencyError as exc:
        raise ValueError(f"The currency {snapshot.currency!r} is not an ISO-4217 code.") from exc
    rounded: dict[str, Decimal] = {}
    for field in ("quantity", "market_value", "cost_basis", "unit_cost"):
        amount = getattr(snapshot, field)
        precision_scale = limits.numeric_precisions[field]
        if amount is None or precision_scale is None:
            continue
        precision, scale = precision_scale
        try:
            rounded[field] = amount.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)
        except InvalidOperation as exc:
            raise ValueError(f"The {field} {amount} is out of range.") from exc
        if abs(rounded[field]) >= Decimal(10) ** (precision - scale):
            raise ValueError(f"The {field} {amount} is out of range.")
    return replace(snapshot, **rounded)


class UnsupportedBrokerageCsvError(Exception):
    """Raised when a CSV matches an unsupported brokerage schema (e.g. trade history)."""


_BROKERAGE_POSITIONS_REQUIRED_GROUPS: tuple[tuple[str, ...], ...] = (
    ("symbol", "ticker", "instrument", "security"),
    ("quantity", "qty", "shares", "position", "units"),
    ("market value", "mkt value", "market val", "value", "marketvalue"),
)
_BROKERAGE_TRADE_HISTORY_REQUIRED_GROUPS: tuple[tuple[str, ...], ...] = (
    ("side", "action", "buy/sell", "b/s"),
    ("symbol", "ticker", "instrument", "security"),
    ("fill quantity", "fill qty", "filled quantity", "filled qty", "quantity", "qty"),
    ("fill price", "filled price", "price", "trade price"),
)


def _all_header_groups_match(headers_lower: list[str], groups: tuple[tuple[str, ...], ...]) -> bool:
    return all(any(any(keyword in header for keyword in group) for header in headers_lower) for group in groups)


def classify_brokerage_csv(headers: list[str]) -> str | None:
    """Classify CSV headers into ``"positions"``, ``"trade_history"``, or ``None``."""
    headers_lower = [h.lower().strip() for h in headers if h]
    if not headers_lower:
        return None
    if _all_header_groups_match(headers_lower, _BROKERAGE_TRADE_HISTORY_REQUIRED_GROUPS):
        return "trade_history"
    if _all_header_groups_match(headers_lower, _BROKERAGE_POSITIONS_REQUIRED_GROUPS):
        return "positions"
    return None


def _find_csv_column(headers: list[str], candidates: tuple[str, ...]) -> str | None:
    """Return the original-cased header whose lower form contains any candidate."""
    for header in headers:
        if header and any(keyword in header.lower().strip() for keyword in candidates):
            return header
    return None


_CSV_DATE_COLUMN_CANDIDATES: tuple[str, ...] = (
    "as of date",
    "as of",
    "asof date",
    "asof",
    "snapshot date",
    "period end",
    "statement date",
    "report date",
    "valuation date",
    "date",
)


def _find_csv_date_column(headers: list[str]) -> str | None:
    """Return the original-cased header matching a recognized date column (#2661)."""
    normalized_pairs = [(header, re.sub(r"[^a-z0-9]+", " ", header.lower()).strip()) for header in headers if header]
    for candidate in _CSV_DATE_COLUMN_CANDIDATES:
        for header, normalized in normalized_pairs:
            if normalized == candidate:
                return header
    return None


def parse_brokerage_positions_csv_rows(
    headers: list[str],
    rows: list[dict[str, Any]],
    *,
    broker: str,
    default_currency: str = "USD",
) -> list[dict[str, Any]]:
    """Map brokerage positions CSV rows into structured JSON-safe ``positions`` dicts."""
    symbol_col = _find_csv_column(headers, ("symbol", "ticker", "instrument", "security"))
    quantity_col = _find_csv_column(headers, ("quantity", "qty", "shares", "position", "units"))
    value_col = _find_csv_column(headers, ("market value", "mkt value", "market val", "marketvalue", "value"))
    price_col = _find_csv_column(headers, ("current price", "price", "mark price", "last price"))
    currency_col = _find_csv_column(headers, ("currency", "ccy"))
    asset_type_col = _find_csv_column(headers, ("asset type", "asset class", "type", "category"))
    cost_basis_col = _find_csv_column(headers, ("cost basis", "total cost", "book value", "cost_basis"))
    unit_cost_col = _find_csv_column(
        headers, ("unit cost", "average cost", "avg cost", "cost price", "cost per share", "unit_cost")
    )
    date_col = _find_csv_date_column(headers)

    positions: list[dict[str, Any]] = []
    for row in rows:
        identifier = str(row.get(symbol_col, "") or "").strip() if symbol_col else ""
        if not identifier:
            continue
        quantity = _clean_decimal(row.get(quantity_col), field="quantity", row=identifier) if quantity_col else None
        market_value = _clean_decimal(row.get(value_col), field="market_value", row=identifier) if value_col else None
        if market_value is None and price_col and quantity is not None:
            price = _clean_decimal(row.get(price_col), field="price", row=identifier)
            if price is not None:
                market_value = price * quantity
        if quantity is None or market_value is None:
            continue
        currency = str(row.get(currency_col, "") or "").strip().upper() if currency_col else ""
        row_date = _coerce_date(row.get(date_col)) if date_col else None
        cost_basis = (
            _clean_decimal(row.get(cost_basis_col), field="cost_basis", row=identifier) if cost_basis_col else None
        )
        unit_cost = _clean_decimal(row.get(unit_cost_col), field="unit_cost", row=identifier) if unit_cost_col else None
        position_item: dict[str, Any] = {
            "symbol": identifier,
            "asset_identifier": identifier,
            "quantity": str(quantity),
            "market_value": str(to_money(market_value)),
            "currency": currency or default_currency.upper(),
            "asset_type": _optional_str(row.get(asset_type_col)) if asset_type_col else None,
            "broker": broker,
        }
        if cost_basis is not None:
            position_item["cost_basis"] = str(to_money(cost_basis))
        if unit_cost is not None:
            position_item["unit_cost"] = str(unit_cost)
        if row_date is not None:
            position_item["snapshot_date"] = row_date.isoformat()
        positions.append(position_item)
    return positions


def parse_brokerage_csv_payload(
    headers: list[str],
    rows: list[dict[str, Any]],
    *,
    institution: str,
    filename: str | None = None,
) -> dict[str, Any]:
    """Build a brokerage positions payload from a CSV, or raise ``UnsupportedBrokerageCsvError``."""
    broker = detect_broker(filename=filename, institution=institution, text=None)
    if broker == "Unknown Broker":
        broker = institution

    schema = classify_brokerage_csv(headers)
    if schema == "trade_history":
        raise UnsupportedBrokerageCsvError(
            f"Brokerage trade-history CSV detected for {institution}. Trade-history import is not "
            "supported yet — please upload a positions/holdings CSV (symbol, quantity, market value) "
            "or the brokerage account statement (PDF) instead."
        )
    if schema != "positions":
        raise UnsupportedBrokerageCsvError(
            f"CSV for {institution} did not match a supported brokerage positions schema."
        )

    positions = parse_brokerage_positions_csv_rows(headers, rows, broker=broker)
    if not positions:
        raise UnsupportedBrokerageCsvError(
            f"Brokerage positions CSV detected for {institution} but no importable positions were "
            "found (need symbol, quantity, and market value columns with values)."
        )
    currency = positions[0]["currency"]
    payload: dict[str, Any] = {
        "institution": broker,
        "currency": currency,
        "positions": positions,
        "transactions": [],
        "balance_source": "brokerage_positions_csv",
    }
    row_dates = sorted(
        parsed_date.isoformat()
        for pos in positions
        if (parsed_date := _coerce_date(pos.get("snapshot_date"))) is not None
    )
    if row_dates:
        earliest_date, latest_date = row_dates[0], row_dates[-1]
        payload.update(
            {
                "snapshot_date": latest_date,
                "period_start": earliest_date,
                "period_end": latest_date,
                "statement": {
                    "period_start": earliest_date,
                    "period_end": latest_date,
                    "currency": currency,
                },
            }
        )
    return payload


def parse_brokerage_positions(
    payload: dict[str, Any],
    *,
    filename: str | None = None,
    institution: str | None = None,
    left_out: list[str] | None = None,
) -> list[BrokeragePositionSnapshot]:
    """The holdings that the source lists. One that cannot be stored is not in the result, and ``left_out`` says why."""
    statement = _statement_dict(payload)
    broker = detect_broker(
        filename=filename or str(payload.get("file") or ""),
        institution=institution or payload.get("institution") or statement.get("institution"),
        text=str(payload),
    )
    snapshot_date = _statement_date(payload)
    default_currency = _payload_currency(payload)
    snapshots: list[BrokeragePositionSnapshot] = []
    currencies: dict[str, str] = {}
    for item in _iter_structured_positions(payload):
        # Prefer ticker/symbol over free-text asset_identifier for market-data lookup (#1389).
        identifier = item.get("symbol") or item.get("ticker") or item.get("asset_identifier") or item.get("isin")
        try:
            if not identifier:
                raise ValueError("The file gives no symbol.")
            snapshot = _structured_position(item, identifier, broker, snapshot_date, default_currency)
            if currencies.setdefault(snapshot.asset_identifier, snapshot.currency) != snapshot.currency:
                raise ValueError(f"The file lists it in {currencies[snapshot.asset_identifier]} too; one is kept.")
            snapshots.append(snapshot)
        except ValueError as exc:
            if left_out is not None:
                left_out.append(f"Holding {str(identifier or '?')[:40]!r} was left out: {exc}")
    return snapshots


def brokerage_currency_balances(
    payload: dict[str, Any],
    *,
    filename: str | None = None,
    institution: str | None = None,
) -> list[dict[str, Any]]:
    """Return only source-declared brokerage balance ladders."""
    declared: dict[str, dict[str, Any]] = {}
    _ = (filename, institution)
    raw_balances = payload.get("balances")
    if isinstance(raw_balances, list):
        for entry in raw_balances:
            if not isinstance(entry, dict):
                continue
            ccy = (entry.get("currency") or "*").strip().upper() or "*"
            opening = _clean_decimal(entry.get("opening"), field=f"{ccy} opening balance")
            closing = _clean_decimal(entry.get("closing"), field=f"{ccy} closing balance")
            if opening is None or closing is None:
                continue
            declared[ccy] = {
                "currency": ccy,
                "opening": to_money(opening),
                "closing": to_money(closing),
            }
    return [declared[ccy] for ccy in sorted(declared)]
