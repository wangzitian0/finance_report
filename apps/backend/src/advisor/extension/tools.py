"""Read-only PydanticAI tools for the financial AI advisor (#3302)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.advisor.base.guardrails import redact_sensitive
from src.extraction import list_user_statement_summaries
from src.llm import AgentRunContext, AgentTool
from src.platform import require_base_currency
from src.platform.base.errors import DomainError
from src.portfolio import PortfolioNotFoundError, PortfolioService
from src.reconciliation import get_reconciliation_stats
from src.reporting import (
    ReportError,
    generate_balance_sheet,
    generate_cash_flow,
    generate_income_statement,
)


@dataclass(frozen=True, slots=True)
class AdvisorToolDeps:
    """User-scoped read dependencies injected into advisor tools."""

    user_id: UUID
    base_currency: str
    session_maker: async_sessionmaker[AsyncSession] | None = None
    db: AsyncSession | None = None


@asynccontextmanager
async def _open_read_db(deps: AdvisorToolDeps) -> AsyncIterator[AsyncSession]:
    """Open a short-lived read session per tool call (router closes setup_db before streaming)."""
    if deps.session_maker is not None:
        async with deps.session_maker() as session:
            yield session
        return
    if deps.db is not None:
        yield deps.db
        return
    raise RuntimeError("AdvisorToolDeps requires session_maker or db")


def _parse_iso_date(raw: str | None, *, default: date) -> date:
    if not raw or not raw.strip():
        return default
    return date.fromisoformat(raw.strip())


def _serialize_tool_payload(payload: Any) -> str:
    def _default(value: Any) -> Any:
        if hasattr(value, "model_dump"):
            return value.model_dump(mode="json")
        if hasattr(value, "__dataclass_fields__"):
            return {k: getattr(value, k) for k in value.__dataclass_fields__}
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, date | datetime | UUID):
            return str(value)
        if isinstance(value, Enum):
            return value.value
        raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")

    raw_json = json.dumps(payload, default=_default, sort_keys=True, ensure_ascii=False)
    return redact_sensitive(raw_json)


async def get_balance_sheet(
    ctx: AgentRunContext[AdvisorToolDeps],
    as_of_date: str | None = None,
    currency: str | None = None,
) -> str:
    """Read the user's balance sheet as of ``YYYY-MM-DD`` in ``currency`` (defaults to today and base currency)."""
    deps = ctx.deps
    try:
        resolved_date = _parse_iso_date(as_of_date, default=date.today())
        resolved_currency = require_base_currency(currency or deps.base_currency)
        async with _open_read_db(deps) as db:
            report = await generate_balance_sheet(
                db,
                deps.user_id,
                as_of_date=resolved_date,
                currency=resolved_currency,
                base_currency=deps.base_currency,
            )
    except (ValueError, DomainError, ReportError) as exc:
        return _serialize_tool_payload({"error": str(exc)})
    return _serialize_tool_payload(report)


async def get_income_statement(
    ctx: AgentRunContext[AdvisorToolDeps],
    start_date: str | None = None,
    end_date: str | None = None,
    currency: str | None = None,
) -> str:
    """Read the user's income statement for ``[start_date, end_date]`` (defaults to month-to-date)."""
    deps = ctx.deps
    today = date.today()
    try:
        resolved_start = _parse_iso_date(start_date, default=today.replace(day=1))
        resolved_end = _parse_iso_date(end_date, default=today)
        resolved_currency = require_base_currency(currency or deps.base_currency)
        async with _open_read_db(deps) as db:
            report = await generate_income_statement(
                db,
                deps.user_id,
                start_date=resolved_start,
                end_date=resolved_end,
                currency=resolved_currency,
                base_currency=deps.base_currency,
            )
    except (ValueError, DomainError, ReportError) as exc:
        return _serialize_tool_payload({"error": str(exc)})
    if not report.get("income") and not report.get("expenses"):
        return _serialize_tool_payload(
            {
                "start_date": resolved_start.isoformat(),
                "end_date": resolved_end.isoformat(),
                "currency": resolved_currency,
                "has_records": False,
                "message": (
                    f"No recorded income or expense transactions exist between "
                    f"{resolved_start.isoformat()} and {resolved_end.isoformat()}. "
                    "Do not state 0.00 or any monetary amount for this period; "
                    "tell the user that no records cover this period."
                ),
            }
        )
    return _serialize_tool_payload(report)


async def get_cash_flow(
    ctx: AgentRunContext[AdvisorToolDeps],
    start_date: str | None = None,
    end_date: str | None = None,
    currency: str | None = None,
) -> str:
    """Read the user's cash flow statement for ``[start_date, end_date]`` (defaults to month-to-date)."""
    deps = ctx.deps
    today = date.today()
    try:
        resolved_start = _parse_iso_date(start_date, default=today.replace(day=1))
        resolved_end = _parse_iso_date(end_date, default=today)
        resolved_currency = require_base_currency(currency or deps.base_currency)
        async with _open_read_db(deps) as db:
            report = await generate_cash_flow(
                db,
                deps.user_id,
                start_date=resolved_start,
                end_date=resolved_end,
                currency=resolved_currency,
            )
    except (ValueError, DomainError, ReportError) as exc:
        return _serialize_tool_payload({"error": str(exc)})
    return _serialize_tool_payload(report)


async def get_portfolio_holdings(
    ctx: AgentRunContext[AdvisorToolDeps],
    as_of_date: str | None = None,
    include_disposed: bool = False,
) -> str:
    """Read the user's current or point-in-time portfolio holdings with cost basis, market value, and verification state."""
    deps = ctx.deps
    try:
        resolved_date = _parse_iso_date(as_of_date, default=date.today()) if as_of_date else None
        async with _open_read_db(deps) as db:
            holdings = await PortfolioService().get_holdings(
                db,
                deps.user_id,
                as_of_date=resolved_date,
                include_disposed=include_disposed,
                base_currency=deps.base_currency,
            )
    except PortfolioNotFoundError:
        return _serialize_tool_payload({"holdings": []})
    except (ValueError, DomainError) as exc:
        return _serialize_tool_payload({"error": str(exc)})
    return _serialize_tool_payload({"holdings": list(holdings)})


async def get_statements_overview(
    ctx: AgentRunContext[AdvisorToolDeps],
    status: str | None = None,
    limit: int = 20,
) -> str:
    """Read uploaded bank/brokerage statement summaries and review statuses owned by the user."""
    deps = ctx.deps
    try:
        async with _open_read_db(deps) as db:
            rows = await list_user_statement_summaries(db, deps.user_id, status=status, limit=limit)
    except (ValueError, DomainError) as exc:
        return _serialize_tool_payload({"error": str(exc)})
    items = [
        {
            "id": str(row.id),
            "institution": row.institution,
            "currency": row.currency,
            "status": row.status.value,
            "stage1_status": row.stage1_status.value if row.stage1_status else None,
            "period_start": row.period_start.isoformat() if row.period_start else None,
            "period_end": row.period_end.isoformat() if row.period_end else None,
            "opening_balance": str(row.opening_balance) if row.opening_balance is not None else None,
            "closing_balance": str(row.closing_balance) if row.closing_balance is not None else None,
            "balance_validated": row.balance_validated,
        }
        for row in rows
    ]
    return _serialize_tool_payload({"statements": items})


async def get_reconciliation_status(ctx: AgentRunContext[AdvisorToolDeps]) -> str:
    """Read transaction reconciliation match rate, pending review count, and unmatched count for the user."""
    deps = ctx.deps
    try:
        async with _open_read_db(deps) as db:
            stats = await get_reconciliation_stats(db, user_id=deps.user_id)
    except (ValueError, DomainError) as exc:
        return _serialize_tool_payload({"error": str(exc)})
    return _serialize_tool_payload(stats)


def build_advisor_tools() -> tuple[AgentTool[AdvisorToolDeps], ...]:
    """Return the read-only PydanticAI tool suite for AIAdvisorService."""
    return (
        AgentTool(get_balance_sheet),
        AgentTool(get_income_statement),
        AgentTool(get_cash_flow),
        AgentTool(get_portfolio_holdings),
        AgentTool(get_statements_overview),
        AgentTool(get_reconciliation_status),
    )


__all__ = [
    "AdvisorToolDeps",
    "build_advisor_tools",
    "get_balance_sheet",
    "get_cash_flow",
    "get_income_statement",
    "get_portfolio_holdings",
    "get_reconciliation_status",
    "get_statements_overview",
]
