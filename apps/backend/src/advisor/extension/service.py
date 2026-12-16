"""AIAdvisorService + chat stream/error types."""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import json
import re
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, cast
from uuid import UUID

from infra2_sdk.llm import DecodingSpec
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import src.config
from src.advisor.base.constants import CHAT_METADATA_SAFE_HREFS, MAX_CONTEXT_MESSAGES
from src.advisor.base.guardrails import (
    StreamRedactor,
    detect_language,
    ensure_disclaimer,
    normalize_question,
    redact_sensitive,
)
from src.advisor.base.prompt import get_ai_advisor_prompt
from src.advisor.extension import app_reads
from src.advisor.extension.cache import _CACHE
from src.advisor.extension.tools import AdvisorToolDeps, build_advisor_tools
from src.advisor.orm.chat import ChatMessage, ChatMessageRole, ChatSession, ChatSessionStatus
from src.audit import to_money
from src.ledger import (
    AccountType,
    latest_income_expense_entry_date_before,
    worst_confidence_tier,
)
from src.llm import (
    LLMError,
    ModelCallFailed,
    ModelFailureKind,
    estimate_tokens,
)
from src.llm.extension.agent import CallSite, iterate_text, model_call_failed
from src.observability import get_logger, record_core_loop_degraded
from src.platform import require_base_currency
from src.platform.base.errors import DomainError
from src.portfolio import (
    PortfolioNotFoundError,
    PortfolioService,
    active_stock_symbols,
    load_portfolio_positions,
)
from src.pricing import MarketDataScopeStatus, get_market_data_status
from src.reconciliation import get_reconciliation_stats
from src.reporting import (
    PersonalReportPackageSnapshotStatus,
    ReportError,
    current_package_readiness,
    generate_balance_sheet,
    generate_income_statement,
    get_category_breakdown,
)
from src.advisor.base.types import AdvisorSuggestion, ChatActionChip, ChatCitation, ChatResponseMetadata
from src.workflow import get_workflow_status, read_or_compute_package_readiness, stored_package_readiness

settings = src.config.settings
logger = get_logger("src.advisor")
_DEFAULT_CURRENT_PACKAGE_READINESS = current_package_readiness

_BALANCE_TOKENS = ("net worth", "assets", "asset", "liabilities", "liability", "balance", "equity", "worth")
_CASH_FLOW_TOKENS = ("expense", "expenses", "spending", "income", "cash flow", "cash-flow", "cashflow", "month")
_WRITE_INTENT_VERBS = (
    "create ",
    "add ",
    "post ",
    "record ",
    "book ",
    "delete ",
    "void ",
    "insert ",
    "update ",
    "edit ",
)
_WRITE_INTENT_NOUNS = ("journal entry", "journal_entry", "transaction", "entry", "account", "statement")
_GENERAL_CONCEPT_PREFIXES = ("what is a ", "what is an ", "what is double-", "define ", "explain ")
_CHITCHAT_PREFIXES = ("tell me a joke", "tell a joke")
_PERSONAL_SCOPE_TOKENS = (" my ", " our ", " i ", " this ", " current ", " pending", "我", "我的")


def _asks_for_user_financial_data(message: str) -> bool:
    """Return True for personal data/drilldown queries while skipping write prompts, definitions, and jokes."""
    stripped = message.strip().lower()
    lower = f" {stripped} "
    if any(v in lower for v in _WRITE_INTENT_VERBS) and any(n in lower for n in _WRITE_INTENT_NOUNS):
        return False
    if stripped.startswith(_CHITCHAT_PREFIXES):
        return False
    if stripped.startswith(_GENERAL_CONCEPT_PREFIXES) and not any(tok in lower for tok in _PERSONAL_SCOPE_TOKENS):
        return False
    return bool(stripped)


class AIAdvisorError(DomainError):
    """Raised when AI advisor fails."""


@dataclass
class ChatStream:
    session_id: UUID
    stream: AsyncIterator[str]
    model_name: str | None
    cached: bool
    metadata: ChatResponseMetadata = field(default_factory=ChatResponseMetadata)


def _advisor_decoding() -> DecodingSpec:
    """The answers of the advisor use the large role with its reasoning effort (#2572). One chunk may take 2 minutes.

    The SDK sends no ``reasoning_effort`` when ``thinking`` is None (measured on the wire, 2026-11-24): the effort of the
    role is set here, from the one setting of the role.
    """
    return DecodingSpec(decoding_version="advisor.chat.v1", thinking="high", timeout=120.0)


def _split_conversation(messages: list[dict[str, str]]) -> tuple[str | None, list[dict[str, str]], str]:
    """Return the system prompt, the earlier turns and the last user message of a chat message list."""
    system = messages[0]["content"] if messages and messages[0]["role"] == "system" else None
    turns = messages[1:] if system is not None else messages
    if not turns or turns[-1]["role"] != "user":
        raise ValueError("A chat message list ends with a user message")
    return system, turns[:-1], turns[-1]["content"]


def _line_confidence_tier(line: dict[str, Any]) -> str | None:
    if explicit := line.get("confidence_tier"):
        return str(explicit)
    prov = str(line.get("provenance") or "").strip().lower()
    if prov == "manual":
        return "MANUAL_TRUSTED"
    return "DETERMINISTIC" if prov in ("imported", "derived") else None


def _worst_lines_tier(lines: list[dict[str, Any]]) -> str:
    return (
        worst_confidence_tier([_line_confidence_tier(line) for line in lines], default="DETERMINISTIC")
        or "DETERMINISTIC"
    )


class AIAdvisorService:
    """AI advisor service to answer financial questions."""

    def __init__(self) -> None:
        self.api_key = settings.ai_api_key
        self.base_url = settings.ai_base_url
        self.large_model = settings.large_model
        self._current_tool_deps: AdvisorToolDeps | None = None

    async def chat_stream(
        self,
        db: AsyncSession,
        user_id: UUID,
        message: str,
        session_id: UUID | None = None,
        *,
        base_currency: str | None = None,
        session_maker: async_sessionmaker[AsyncSession] | None = None,
    ) -> ChatStream:
        message = redact_sensitive(message.strip())
        language = detect_language(message)

        session = await self._get_or_create_session(db, user_id, session_id, message)
        await self._record_message(db, session, ChatMessageRole.USER, message)

        context_kwargs = {"base_currency": base_currency} if base_currency is not None else {}
        context = await self.get_financial_context(db, user_id, **context_kwargs)
        metadata = self.build_chat_grounding_metadata(context, message)
        context_hash = hashlib.sha256(json.dumps(context, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        model_key = self.large_model
        cache_key = f"{user_id}:{language}:{normalize_question(message)}:{context_hash}:{model_key}"
        _CACHE.prune()
        if cached := _CACHE.get(cache_key):
            cached = ensure_disclaimer(cached, language)
            await self._record_message(db, session, ChatMessageRole.ASSISTANT, cached, model_name="cache")
            return self._cached_stream(session.id, cached, model_name="cache", metadata=metadata)

        messages = [
            {"role": "system", "content": get_ai_advisor_prompt(context, language)},
            *(await self._load_history(db, session.id)),
            {"role": "user", "content": message},
        ]
        if not self.api_key:
            raise AIAdvisorError("AI provider API key not configured", status_code=503)

        resolved_base = require_base_currency(base_currency or context.get("currency"))
        tool_deps = AdvisorToolDeps(
            user_id=user_id,
            base_currency=resolved_base,
            session_maker=session_maker,
            db=None if session_maker is not None else db,
        )
        stream_kwargs: dict[str, Any] = {"tool_deps": tool_deps}
        if session_maker is not None:
            stream_kwargs["session_maker"] = session_maker
        return ChatStream(
            session_id=session.id,
            stream=self._stream_and_store(
                None if session_maker is not None else db,
                session.id if session_maker is not None else session,
                messages,
                language,
                cache_key,
                **stream_kwargs,
            ),
            model_name=model_key,
            cached=False,
            metadata=metadata,
        )

    async def get_financial_context(
        self, db: AsyncSession, user_id: UUID, *, base_currency: str | None = None
    ) -> dict[str, str]:
        context = await self._get_financial_summary_context(db, user_id, base_currency=base_currency)
        advisor_context = await self.get_advisor_context(
            db, user_id, financial_context=context, base_currency=base_currency
        )
        context["advisor_context"] = json.dumps(advisor_context, sort_keys=True, default=str)
        context["advisor_suggestions"] = (
            "; ".join(f"{item['basis']} [{item['confidence_tier']}]" for item in advisor_context["suggestions"])
            or "N/A"
        )
        return context

    async def _get_financial_summary_context(
        self, db: AsyncSession, user_id: UUID, *, base_currency: str | None = None
    ) -> dict[str, str]:
        today = date.today()
        start_date = today.replace(day=1)
        resolved_base = require_base_currency(base_currency)
        total_assets: Decimal | None = None
        total_liabilities: Decimal | None = None
        opening_equity: Decimal | None = None
        net_income_bs: Decimal | None = None
        net_worth: Decimal | None = None
        ending_unrealized_fx: Decimal | None = None
        try:
            balance = cast(
                dict[str, Any],
                await generate_balance_sheet(
                    db,
                    user_id,
                    as_of_date=today,
                    currency=resolved_base,
                    base_currency=resolved_base,
                    include_trust_signals=False,
                ),
            )
            total_assets = Decimal(str(balance["total_assets"]))
            total_liabilities = Decimal(str(balance["total_liabilities"]))
            opening_equity = Decimal(str(balance["total_equity"]))
            net_income_bs = Decimal(str(balance.get("net_income") or "0.00"))
            net_worth = total_assets - total_liabilities
            currency = str(balance.get("currency") or resolved_base)
            bs_lines = [
                *cast(list[dict[str, Any]], balance.get("assets") or []),
                *cast(list[dict[str, Any]], balance.get("liabilities") or []),
            ]
            bs_tier = str(balance["confidence_tier"]) if balance.get("confidence_tier") else _worst_lines_tier(bs_lines)
            ending_unrealized_fx = Decimal(str(balance["unrealized_fx_gain_loss"]))
        except ReportError:
            currency = resolved_base
            bs_tier = "UNAVAILABLE"

        async def _load_inc(
            s_date: date, e_date: date, fx: Decimal | None = None
        ) -> tuple[Decimal, Decimal, list[dict[str, Any]], list[dict[str, Any]]]:
            inc = cast(
                dict[str, Any],
                await generate_income_statement(
                    db,
                    user_id,
                    start_date=s_date,
                    end_date=e_date,
                    currency=currency,
                    base_currency=resolved_base,
                    ending_unrealized_fx_gain_loss=fx,
                ),
            )
            return (
                Decimal(str(inc["total_income"])),
                Decimal(str(inc["total_expenses"])),
                cast(list[dict[str, Any]], inc.get("income") or []),
                cast(list[dict[str, Any]], inc.get("expenses") or []),
            )

        monthly_income: Decimal | None = None
        monthly_expenses: Decimal | None = None
        try:
            monthly_income, monthly_expenses, inc_lines, exp_lines = await _load_inc(
                start_date, today, ending_unrealized_fx
            )
            if monthly_income == Decimal("0") and monthly_expenses == Decimal("0"):
                latest_pnl_date = await latest_income_expense_entry_date_before(
                    db,
                    user_id=user_id,
                    before_date=start_date,
                )
                if latest_pnl_date is not None:
                    hist_end = latest_pnl_date.replace(
                        day=calendar.monthrange(latest_pnl_date.year, latest_pnl_date.month)[1]
                    )
                    monthly_income, monthly_expenses, inc_lines, exp_lines = await _load_inc(
                        latest_pnl_date.replace(day=1), hist_end
                    )
            inc_tier = _worst_lines_tier([*inc_lines, *exp_lines])
        except ReportError:
            exp_lines = []
            inc_tier = "UNAVAILABLE"

        try:
            breakdown = cast(
                dict[str, Any],
                await get_category_breakdown(
                    db, user_id, breakdown_type=AccountType.EXPENSE, period="monthly", currency=currency
                ),
            )
            top_items = cast(list[dict[str, Any]], breakdown.get("items") or [])[:3]
            if not top_items and exp_lines:
                sorted_exp = sorted(exp_lines, key=lambda line: Decimal(str(line.get("amount") or "0")), reverse=True)[
                    :3
                ]
                top_items = [
                    {"category_name": line["name"], "total": line["amount"]}
                    for line in sorted_exp
                    if Decimal(str(line.get("amount") or "0")) != Decimal("0")
                ]
            top_expenses = ", ".join(f"{item['category_name']}: {currency} {item['total']}" for item in top_items)
        except ReportError:
            top_expenses = "N/A"

        def _fmt(amt: Decimal | None) -> str:
            return "unavailable" if amt is None else self._format_money(amt, currency)

        return {
            "total_assets": _fmt(total_assets),
            "total_liabilities": _fmt(total_liabilities),
            "net_worth": _fmt(net_worth),
            "equity": _fmt(net_worth),
            "opening_equity": _fmt(opening_equity),
            "net_income": _fmt(net_income_bs),
            "monthly_income": _fmt(monthly_income),
            "monthly_expenses": _fmt(monthly_expenses),
            "top_expenses": top_expenses or "N/A",
            **(await self._get_reconciliation_summary(db, user_id)),
            "balance_sheet_confidence_tier": bs_tier,
            "income_statement_confidence_tier": inc_tier,
        }

    async def _get_reconciliation_summary(self, db: AsyncSession, user_id: UUID) -> dict[str, str]:
        stats = await get_reconciliation_stats(db, user_id)
        return {
            "unmatched_count": str(stats.unmatched_transactions),
            "match_rate": f"{stats.match_rate}%",
            "pending_review": str(stats.pending_review),
        }

    async def get_advisor_context(
        self,
        db: AsyncSession,
        user_id: UUID,
        *,
        financial_context: dict[str, str] | None = None,
        base_currency: str | None = None,
    ) -> dict[str, Any]:
        resolved_base = require_base_currency(base_currency)
        summary = financial_context or await self._get_financial_summary_context(
            db, user_id, base_currency=resolved_base
        )
        context = await self._load_advisor_facts(db, user_id, summary, base_currency=resolved_base)
        context["suggestions"] = [s.model_dump() for s in self._build_advisor_suggestions(context)]
        return self._redact_context(context)

    async def get_advisor_suggestions(
        self, db: AsyncSession, user_id: UUID, *, base_currency: str | None = None
    ) -> list[dict[str, Any]]:
        resolved_base = require_base_currency(base_currency)
        context = await self._load_advisor_facts(
            db,
            user_id,
            await self._get_reconciliation_summary(db, user_id),
            base_currency=resolved_base,
            compute_readiness_if_missing=False,
            lightweight_portfolio=True,
        )
        suggestions = [s.model_dump() for s in self._build_advisor_suggestions(context)]
        return cast(list[dict[str, Any]], self._redact_context({"suggestions": suggestions})["suggestions"])

    async def _load_advisor_facts(
        self,
        db: AsyncSession,
        user_id: UUID,
        financial_summary: dict[str, str],
        *,
        base_currency: str | None = None,
        compute_readiness_if_missing: bool = True,
        lightweight_portfolio: bool = False,
    ) -> dict[str, Any]:
        readiness = await self._load_report_readiness(
            db, user_id, base_currency=base_currency, compute_if_missing=compute_readiness_if_missing
        )
        workflow = await self._load_workflow_status(
            db, user_id, synced_package_readiness=readiness, base_currency=base_currency
        )
        market_data = await self._load_market_data_status(db, user_id)
        portfolio = await self._load_portfolio_summary(
            db, user_id, base_currency=base_currency, lightweight=lightweight_portfolio
        )
        return self._assemble_advisor_facts(
            financial_summary, readiness=readiness, workflow=workflow, market_data=market_data, portfolio=portfolio
        )

    def _assemble_advisor_facts(
        self,
        financial_summary: dict[str, str],
        *,
        readiness: dict[str, Any],
        workflow: dict[str, Any],
        market_data: dict[str, Any],
        portfolio: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "financial_summary": financial_summary,
            "report_readiness": self._advisor_readiness(readiness),
            "authority_coverage": self._advisor_authority_coverage(readiness),
            "workflow": workflow,
            "market_data": market_data,
            "portfolio": portfolio,
            "cash_flow": {
                k: financial_summary.get(k, "N/A")
                for k in ("monthly_income", "monthly_expenses", "top_expenses", "unmatched_count", "pending_review")
            },
        }

    async def _load_report_readiness(
        self,
        db: AsyncSession,
        user_id: UUID,
        *,
        base_currency: str | None = None,
        compute_if_missing: bool = True,
    ) -> dict[str, Any]:
        try:
            if not compute_if_missing:
                readiness = await stored_package_readiness(db, user_id=user_id, base_currency=base_currency)
                if readiness is None:
                    readiness = {
                        "state": "draft",
                        "status": "draft",
                        "label": "Draft",
                        "action_href": "/reports?tab=package",
                        "blocking_count": 0,
                        "blockers": [],
                        "input_coverage": {
                            "manifest_decision_count": 0,
                            "authoritative_input_count": 0,
                            "unproven_input_count": 0,
                        },
                    }
            elif current_package_readiness is _DEFAULT_CURRENT_PACKAGE_READINESS:
                readiness = await read_or_compute_package_readiness(db, user_id=user_id, base_currency=base_currency)
            else:
                readiness = await stored_package_readiness(db, user_id=user_id, base_currency=base_currency)
                if readiness is None:
                    readiness = (
                        await current_package_readiness(db, user_id=user_id, base_currency=base_currency)
                    ).model_dump(mode="json")
            readiness["document_status"] = PersonalReportPackageSnapshotStatus.DRAFT.value
            return readiness
        except (SQLAlchemyError, DomainError, ValidationError, ValueError, RuntimeError, TimeoutError) as exc:
            record_core_loop_degraded(stage="advisor_report_readiness", reason=type(exc).__name__)
            logger.warning("Failed to load advisor report readiness", error=str(exc), error_type=type(exc).__name__)
            return {
                "state": "unavailable",
                "status": "unavailable",
                "unavailable": True,
                "error_type": type(exc).__name__,
                "label": "Unavailable",
                "action_href": "/reports?tab=package",
                "blocking_count": 0,
                "blockers": [],
                "input_coverage": {
                    "manifest_decision_count": 0,
                    "authoritative_input_count": 0,
                    "unproven_input_count": 0,
                },
                "document_status": PersonalReportPackageSnapshotStatus.DRAFT.value,
            }

    async def _load_workflow_status(
        self,
        db: AsyncSession,
        user_id: UUID,
        *,
        synced_package_readiness: dict[str, Any] | None = None,
        base_currency: str | None = None,
    ) -> dict[str, Any]:
        try:
            return self._jsonable(
                await get_workflow_status(
                    db,
                    user_id=user_id,
                    synced_package_readiness=synced_package_readiness,
                    base_currency=base_currency,
                )
            )
        except (SQLAlchemyError, DomainError, ValidationError, ValueError, RuntimeError, TimeoutError) as exc:
            record_core_loop_degraded(stage="advisor_workflow_status", reason=type(exc).__name__)
            logger.warning("Failed to load advisor workflow status", error=str(exc), error_type=type(exc).__name__)
            return {
                "status": "unavailable",
                "unavailable": True,
                "error_type": type(exc).__name__,
                "primary_state": "unavailable",
                "next_action": None,
                "event_counts": {"unread": 0, "action_required": 0, "blocked": 0},
                "report_readiness": {"state": "unavailable", "blocking_count": 0, "href": "/reports"},
            }

    async def _load_market_data_status(self, db: AsyncSession, user_id: UUID) -> dict[str, Any]:
        try:
            fx_pairs = await app_reads.fx_pairs()(db, user_id, include_default=True)
            statuses = await get_market_data_status(db, pairs=fx_pairs, symbols=await active_stock_symbols(db, user_id))
        except (SQLAlchemyError, DomainError, ValueError, RuntimeError, TimeoutError) as exc:
            record_core_loop_degraded(stage="advisor_market_data_status", reason=type(exc).__name__)
            logger.warning("Failed to load advisor market data status", error=str(exc), error_type=type(exc).__name__)
            return {
                "status": "unavailable",
                "unavailable": True,
                "error_type": type(exc).__name__,
                "statuses": [],
                "stale_count": 0,
                "stale_scopes": [],
            }
        rows = [self._jsonable(s) for s in statuses]
        stale = [r for r in rows if r.get("fresh") is False]
        return {"statuses": rows, "stale_count": len(stale), "stale_scopes": [str(r.get("scope")) for r in stale]}

    async def _load_portfolio_summary(
        self,
        db: AsyncSession,
        user_id: UUID,
        *,
        base_currency: str | None = None,
        lightweight: bool = False,
    ) -> dict[str, Any]:
        try:
            if lightweight and not await load_portfolio_positions(db, user_id):
                return {
                    "available": False,
                    "holdings_count": 0,
                    "active_positions_count": 0,
                    "total_market_value": "0.00",
                    "currency": require_base_currency(base_currency),
                }
            payload = self._jsonable(
                await PortfolioService().get_portfolio_summary(db, user_id, base_currency=base_currency)
            )
            payload["available"] = True
            return payload
        except PortfolioNotFoundError:
            return {
                "available": False,
                "holdings_count": 0,
                "active_positions_count": 0,
                "total_market_value": "0.00",
                "currency": require_base_currency(base_currency),
            }
        except (SQLAlchemyError, DomainError, ValueError, RuntimeError, TimeoutError) as exc:
            record_core_loop_degraded(stage="advisor_portfolio_summary", reason=type(exc).__name__)
            logger.warning("Failed to load advisor portfolio summary", error=str(exc), error_type=type(exc).__name__)
            return {
                "available": False,
                "status": "unavailable",
                "unavailable": True,
                "error_type": type(exc).__name__,
                "limitation": "Portfolio summary is unavailable.",
            }

    def _advisor_readiness(self, readiness: dict[str, Any]) -> dict[str, Any]:
        state = str(readiness.get("state", "draft"))
        result: dict[str, Any] = {
            "package_id": readiness.get("package_id"),
            "state": state,
            "label": readiness.get("label", state),
            "trusted": readiness.get("document_status") == "trusted",
            "blocking_count": int(readiness.get("blocking_count") or 0),
            "blockers": readiness.get("blockers", []),
            "action_href": readiness.get("action_href", "/reports?tab=package"),
            "generated_at": readiness.get("generated_at"),
            "stale_since": readiness.get("stale_since"),
        }
        if readiness.get("unavailable"):
            result["unavailable"] = True
            result["status"] = readiness.get("status", "unavailable")
        return result

    def _advisor_authority_coverage(self, readiness: dict[str, Any]) -> dict[str, Any]:
        cov = readiness.get("input_coverage") or {}
        return {
            "manifest_decision_count": int(cov.get("manifest_decision_count") or 0),
            "authoritative_input_count": int(cov.get("authoritative_input_count") or 0),
            "unproven_input_count": int(cov.get("unproven_input_count") or 0),
            "blocker_codes": [str(b.get("code")) for b in readiness.get("blockers") or []],
        }

    def _build_advisor_suggestions(self, context: dict[str, Any]) -> list[AdvisorSuggestion]:
        suggestions: list[AdvisorSuggestion] = []
        readiness, workflow, market_data, portfolio, cash_flow = (
            context["report_readiness"],
            context["workflow"],
            context["market_data"],
            context["portfolio"],
            context["cash_flow"],
        )

        def add(basis: str, tier: str, refs: list[str], limitation: str, href: str) -> None:
            suggestions.append(
                AdvisorSuggestion(
                    basis=basis,
                    confidence_tier=tier,
                    source_refs=refs,
                    limitation=limitation,
                    next_action_href=href,
                )
            )

        if readiness["blocking_count"]:
            add(
                f"Report readiness is {readiness['state']} with {readiness['blocking_count']} blocker(s).",
                "blocked",
                ["report_readiness", "authority_coverage"],
                "Do not describe the report package as trusted until blockers are resolved.",
                str(readiness["action_href"]),
            )
        if action_required := int(workflow.get("event_counts", {}).get("action_required") or 0):
            add(
                f"Workflow has {action_required} action-required event(s).",
                "review_required",
                ["workflow"],
                "Pending review items may affect report readiness and advisory conclusions.",
                str((workflow.get("next_action") or {}).get("href") or "/audit"),
            )
        if market_data["stale_count"]:
            add(
                f"Market data is stale for {market_data['stale_count']} observed scope(s).",
                "stale",
                ["market_data"],
                "Portfolio valuation and market-sensitive report facts should be refreshed before relying on them.",
                "/portfolio?panel=prices",
            )
        if portfolio.get("available") and int(portfolio.get("active_positions_count") or 0):
            add(
                f"Portfolio has {portfolio.get('active_positions_count')} active position(s) "
                f"and market value {portfolio.get('total_market_value')} {portfolio.get('currency')}.",
                "deterministic",
                ["portfolio"],
                "This is a factual portfolio summary, not trading, tax, legal, or regulated investment advice.",
                "/portfolio",
            )
        if cash_flow.get("pending_review") not in {None, "0", "N/A"}:
            add(
                f"Cash-flow context has {cash_flow['pending_review']} pending reconciliation review item(s).",
                "review_required",
                ["cash_flow", "reconciliation"],
                "Unreviewed reconciliation items should not be used as trusted cash-flow conclusions.",
                "/reconciliation?tab=review-queue",
            )
        unavailable_sources = [
            name
            for name, payload in (
                ("report_readiness", readiness),
                ("workflow", workflow),
                ("market_data", market_data),
                ("portfolio", portfolio),
            )
            if payload.get("unavailable")
        ]
        if unavailable_sources:
            add(
                f"Advisor context is partially unavailable ({', '.join(unavailable_sources)}).",
                "unavailable",
                unavailable_sources,
                "Do not treat unavailable context sections as empty or healthy until source loaders recover.",
                "/reports",
            )
        if not suggestions:
            add(
                "No blocking advisor facts were found in the current application state.",
                "deterministic",
                ["financial_summary"],
                "The advisor remains read-only and should cite source limitations when the user asks for detail.",
                "/reports",
            )
        return suggestions

    def build_chat_grounding_metadata(self, context: dict[str, str], message: str) -> ChatResponseMetadata:
        citations: list[ChatCitation] = []
        actions: list[ChatActionChip] = []
        seen_citations: set[str] = set()
        seen_actions: set[tuple[str, str]] = set()

        def add_citation(label: str, source_ref: str, confidence_tier: str | None, href: str) -> None:
            safe_href = self._safe_chat_href(href)
            if source_ref not in seen_citations and safe_href != "/":
                seen_citations.add(source_ref)
                citations.append(
                    ChatCitation(
                        label=label,
                        source_ref=source_ref,
                        confidence_tier=self._display_confidence_tier(confidence_tier),
                        href=safe_href,
                    )
                )

        def add_action(kind: str, label: str, href: str, count: int | None = None) -> None:
            safe_href = self._safe_chat_href(href)
            if safe_href != "/" and (kind, safe_href) not in seen_actions:
                seen_actions.add((kind, safe_href))
                actions.append(ChatActionChip(kind=kind, label=label, href=safe_href, count=count))

        if not _asks_for_user_financial_data(message):
            return ChatResponseMetadata(citations=[], actions=[])

        lower_message = message.lower()
        pending_review = self._parse_positive_int(context.get("pending_review"))
        if any(t in lower_message for t in _BALANCE_TOKENS):
            add_citation(
                "Balance Sheet",
                "balance_sheet.total_equity",
                context.get("balance_sheet_confidence_tier"),
                "/reports?tab=balance-sheet",
            )
        if any(t in lower_message for t in _CASH_FLOW_TOKENS) or pending_review:
            add_citation(
                "Income Statement",
                "income_statement.current_month",
                context.get("income_statement_confidence_tier"),
                "/reports?tab=income-statement",
            )
        if pending_review:
            add_action(
                "reconciliation_review", f"Review {pending_review}", "/reconciliation?tab=review-queue", pending_review
            )

        suggestions = self._parse_advisor_context(context.get("advisor_context")).get("suggestions")
        if isinstance(suggestions, list):
            for suggestion in suggestions:
                if not isinstance(suggestion, dict):
                    continue
                tier = str(suggestion.get("confidence_tier") or "DETERMINISTIC")
                href = str(suggestion.get("next_action_href") or "/reports")
                refs = suggestion.get("source_refs")
                if isinstance(refs, list):
                    for ref in refs[:2]:
                        if isinstance(ref, str) and ref:
                            add_citation(self._label_for_source_ref(ref), ref, tier, href)
                            if len(citations) >= 4:
                                break
                if len(citations) >= 4:
                    break

        if "financial_summary" not in seen_citations and len(citations) < 4:
            add_citation("Financial Summary", "financial_summary", "DETERMINISTIC", "/reports")
        return ChatResponseMetadata(citations=citations[:4], actions=actions[:3])

    def _display_confidence_tier(self, value: str | None) -> str:
        return str(value).upper() if value else "DETERMINISTIC"

    def _parse_positive_int(self, value: str | None) -> int:
        try:
            return max(int(str(value)), 0)
        except (TypeError, ValueError):
            return 0

    def _parse_advisor_context(self, raw: str | None) -> dict[str, Any]:
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _safe_chat_href(self, href: str) -> str:
        trimmed = href.strip()
        for route in CHAT_METADATA_SAFE_HREFS:
            seps = ("&", "#") if "?" in route else ("?", "#")
            if trimmed == route or any(trimmed.startswith(f"{route}{sep}") for sep in seps):
                return route
        return "/"

    def _label_for_source_ref(self, source_ref: str) -> str:
        return re.sub(r"[_\\.]+", " ", source_ref).strip().title() or "Application Fact"

    def _jsonable(self, value: Any) -> Any:
        if hasattr(value, "model_dump"):
            return value.model_dump(mode="json")
        if isinstance(value, MarketDataScopeStatus):
            return value.to_dict()
        if isinstance(value, dict):
            return {str(k): self._jsonable(v) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [self._jsonable(v) for v in value]
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, date | datetime):
            return value.isoformat()
        if isinstance(value, Enum):
            return value.value
        if hasattr(value, "__dict__"):
            return {str(k): self._jsonable(v) for k, v in vars(value).items() if not k.startswith("_")}
        return value

    def _redact_context(self, context: dict[str, Any]) -> dict[str, Any]:
        return json.loads(redact_sensitive(json.dumps(context, sort_keys=True, default=str)))

    async def _get_or_create_session(
        self, db: AsyncSession, user_id: UUID, session_id: UUID | None, message: str
    ) -> ChatSession:
        if session_id:
            session = await db.scalar(
                select(ChatSession).where(
                    ChatSession.id == session_id,
                    ChatSession.user_id == user_id,
                    ChatSession.status == ChatSessionStatus.ACTIVE,
                )
            )
            if not session:
                raise AIAdvisorError("Chat session not found", status_code=404)
            session.last_active_at = datetime.now(UTC)
        else:
            session = ChatSession(
                user_id=user_id,
                title=message[:60].strip() or None,
                status=ChatSessionStatus.ACTIVE,
                last_active_at=datetime.now(UTC),
            )
            db.add(session)
        await db.flush()
        await db.refresh(session)
        return session

    async def _record_message(
        self,
        db: AsyncSession,
        session: ChatSession,
        role: ChatMessageRole,
        content: str,
        model_name: str | None = None,
    ) -> ChatMessage:
        message = ChatMessage(
            session_id=session.id,
            role=role,
            content=content,
            tokens_in=estimate_tokens(content) if role == ChatMessageRole.USER else None,
            tokens_out=estimate_tokens(content) if role == ChatMessageRole.ASSISTANT else None,
            model_name=model_name,
        )
        session.last_active_at = datetime.now(UTC)
        if session.title is None and role == ChatMessageRole.USER:
            session.title = content[:60].strip() or None
        db.add(message)
        await db.flush()
        try:
            await db.refresh(message)
        except (SQLAlchemyError, RuntimeError):
            logger.warning("Failed to refresh message after flush", exc_info=True)
        return message

    async def _load_history(self, db: AsyncSession, session_id: UUID) -> list[dict[str, str]]:
        rows = list(
            (
                await db.scalars(
                    select(ChatMessage)
                    .where(ChatMessage.session_id == session_id)
                    .order_by(ChatMessage.created_at.desc())
                    .limit(MAX_CONTEXT_MESSAGES)
                )
            ).all()
        )
        return [
            {"role": m.role.value, "content": m.content} for m in reversed(rows) if m.role != ChatMessageRole.SYSTEM
        ]

    async def _stream_and_store(
        self,
        db: AsyncSession | None,
        session: ChatSession | UUID,
        messages: list[dict[str, str]],
        language: str,
        cache_key: str,
        *,
        session_maker: async_sessionmaker[AsyncSession] | None = None,
        tool_deps: AdvisorToolDeps | None = None,
    ) -> AsyncIterator[str]:
        redactor = StreamRedactor()
        chunks: list[str] = []
        model_used: str | None = None
        previous_tool_deps = self._current_tool_deps
        self._current_tool_deps = tool_deps
        try:
            async for chunk, model_name in self._stream_openrouter(messages):
                model_used = model_name
                if safe_chunk := redactor.process(chunk):
                    chunks.append(safe_chunk)
                    yield safe_chunk
        except LLMError as exc:
            # A failed model call (`ModelCallFailed`, counted and logged at the entry point) or a bad configuration.
            # The status follows the kind of the failure; the text of the failure stays out of the answer.
            raise AIAdvisorError("AI service temporarily unavailable.", status_code=exc.status_code or 503) from exc
        finally:
            self._current_tool_deps = previous_tool_deps

        if tail := redactor.flush():
            chunks.append(tail)
            yield tail

        raw_response = "".join(chunks)
        if not raw_response.strip():
            raise AIAdvisorError("AIStreamError: provider returned empty response", status_code=503)

        response_text = ensure_disclaimer(raw_response, language)
        if extra := response_text[len(raw_response) :]:
            yield extra

        _CACHE.set(cache_key, response_text)
        target_session_id = session if isinstance(session, UUID) else session.id
        if session_maker is not None:
            async with session_maker() as write_db, write_db.begin():
                chat_session = await write_db.get(ChatSession, target_session_id)
                if chat_session is not None:
                    await self._record_message(
                        write_db,
                        chat_session,
                        ChatMessageRole.ASSISTANT,
                        response_text,
                        model_name=model_used or self.large_model,
                    )
        elif db is not None and not isinstance(session, UUID):
            await self._record_message(
                db, session, ChatMessageRole.ASSISTANT, response_text, model_name=model_used or self.large_model
            )
            await db.flush()

    def _cached_stream(
        self,
        session_id: UUID,
        response: str,
        model_name: str | None,
        metadata: ChatResponseMetadata | None = None,
    ) -> ChatStream:
        async def generator() -> AsyncIterator[str]:
            for chunk in self._chunk_text(response):
                yield chunk
                await asyncio.sleep(0.01)

        return ChatStream(
            session_id=session_id,
            stream=generator(),
            model_name=model_name,
            cached=True,
            metadata=metadata or ChatResponseMetadata(),
        )

    async def _stream_openrouter(self, messages: list[dict[str, str]]) -> AsyncIterator[tuple[str, str]]:
        from src.observability import ErrorIds

        try:
            async for chunk in self._stream_model(messages):
                yield chunk, self.large_model
        except ModelCallFailed as exc:
            # `ModelCallFailed` is a `ValueError` too: it is caught before the programming errors below.
            logger.warning(
                "AI model failed",
                error_id=ErrorIds.AI_ALL_MODELS_FAILED,
                model=self.large_model,
                kind=exc.kind.value,
                retryable=exc.retryable,
            )
            raise
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            logger.exception(
                "Programming error in AI streaming",
                error_id=ErrorIds.AI_STREAMING_FAILED,
                model=self.large_model,
                error_type=type(exc).__name__,
            )
            raise AIAdvisorError(f"Internal error: {type(exc).__name__}") from exc

    async def _stream_model(self, messages: list[dict[str, str]]) -> AsyncIterator[str]:
        """Stream the answer of the large role through the one model entry point."""
        system, history, prompt = _split_conversation(messages)
        try:
            decoding = _advisor_decoding()
        except ValueError as exc:  # an empty provider or model of the LLM settings: the same fault as a missing key
            raise model_call_failed(CallSite.ADVISOR_CHAT, ModelFailureKind.NOT_CONFIGURED, str(exc)) from exc
        # `iterate_text`, not `stream_text`: the router reads the first chunk in the task of the request and the rest in
        # the task of the response, and `stream_text` cannot be entered and left in different tasks (review of #3203).
        # `aclosing` closes it in the task that closes this generator; the close is safe from any task.
        tool_deps = getattr(self, "_current_tool_deps", None)
        agent_kwargs: dict[str, Any] = {}
        if tool_deps is not None:
            agent_kwargs = {
                "deps_type": AdvisorToolDeps,
                "deps": tool_deps,
                "tools": build_advisor_tools(),
            }
        async with aclosing(
            iterate_text(
                CallSite.ADVISOR_CHAT,
                "large",
                prompt,
                system=system,
                history=history,
                decoding=decoding,
                **agent_kwargs,
            )
        ) as pieces:
            async for piece in pieces:
                yield piece

    def _format_money(self, amount: Decimal, currency: str) -> str:
        return f"{currency} {to_money(amount)}"

    def _chunk_text(self, text: str, size: int = 48) -> list[str]:
        return [text[i : i + size] for i in range(0, len(text), size)]
