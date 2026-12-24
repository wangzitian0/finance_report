"""Authoritative cash-touch event projection and cash-flow generation."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType, text_digest
from src.ledger import (
    NON_CASH_ASSET_CODES,
    AccountLike,
    AccountNature,
    AccountType,
    Direction,
    JournalEntryAuthorityState,
    ProcessingAccount,
    DEBT_TRANSFER_SETTLEMENT_EVENT_TYPE,
    TRANSFER_OPENING_EVENT_TYPE,
    TRANSFER_SETTLEMENT_EVENT_TYPE,
    account_service,
    has_unbacked_asset_cash_lines as _has_unbacked_asset_cash_lines,
    list_accounts_by_ids,
    list_cash_event_rows,
    list_unclassified_accounts_with_activity,
    looks_like_cash_account,
)
from src.platform import require_base_currency
from src.pricing import VALUATION_RESERVE_ACCOUNT_NAME, PrefetchedFxRates
from src.reporting.base.cash_flow_calculator import calculate_cash_flow_bridge
from src.reporting.base.cash_flow_types import CashActivity
from src.reporting.base.nature_policy import NATURE_PLACEMENTS
from src.reporting.base.types import PersonalReportingFrameworkId
from src.reporting.extension._core import (
    _line_total,
    _load_accounts,
    _prefetch_fx_rates,
    _require_prefetched_rate,
)
from src.reporting.extension.category_nature import category_nature
from src.reporting.extension.reporting_calc import ReportError, _normalize_currency, _quantize_money
from src.reporting.extension.reporting_standard import get_effective_reporting_standard

_PROCESSING_ACCOUNT = ProcessingAccount()

CASH_FLOW_UNPROVEN_FALLBACK_TEXT = (
    "Cash-flow event classification or lineage is unproven and cannot authorize a package."
)
CASH_FLOW_PROOF_REASON_TEXT: dict[str, str] = {
    "opening_coverage_starts_after_period": (
        "Your statements start after the first day of this period. "
        "Upload the earlier statements or choose a period that starts on or after your first statement."
    ),
    "opening_position_unproven": (
        "An opening balance has no confirmed source decision. Review and approve the statement that carries it."
    ),
    "cash_identity_compatibility_fallback": (
        "No bank account is marked as cash from a statement. Approve a bank statement so its account becomes cash."
    ),
    "cash_identity_missing": (
        "No cash account matches a statement custody account. Confirm the account of your bank statement."
    ),
    "cash_event_decision_unproven": (
        "A cash movement has no confirmed source decision. Review the pending statement rows."
    ),
    "cash_event_classification_ambiguous": (
        "A cash movement is not classified as operating, investing, or financing. "
        "Set the nature of the other account under Settings, Accounts. "
        "For an imported row, check its category on the statement page."
    ),
}
#: Reasons about which accounts are cash. Their text names the accounts that have no nature.
_CASH_IDENTITY_REASONS = frozenset({"cash_identity_compatibility_fallback", "cash_identity_missing"})
#: The natures that are cash under every standard.
_CASH_NATURES: frozenset[AccountNature] = frozenset(
    nature for (nature, _framework), placement in NATURE_PLACEMENTS.items() if placement.is_cash
)


def cash_flow_proof_reason_text(reason_code: str, unconfirmed_cash_accounts: Sequence[str] = ()) -> str:
    """Return the user-facing text for one cash-flow proof reason."""
    text = CASH_FLOW_PROOF_REASON_TEXT.get(reason_code, CASH_FLOW_UNPROVEN_FALLBACK_TEXT)
    if reason_code in _CASH_IDENTITY_REASONS and unconfirmed_cash_accounts:
        text += (
            " It is not confirmed which of these accounts are cash. "
            f"Set their nature under Settings, Accounts: {', '.join(unconfirmed_cash_accounts)}."
        )
    return text


_EXPLICIT_EVENT_ACTIVITIES: dict[str, CashActivity] = {
    "investment_buy": "Investing",
    "investment_sell": "Investing",
    DEBT_TRANSFER_SETTLEMENT_EVENT_TYPE: "Financing",
}
_EXPLICIT_EVENT_COMPANIONS: dict[str, frozenset[str]] = {
    "investment_buy": frozenset({"investment_buy"}),
    "investment_sell": frozenset({"investment_sell", "investment_realized_pnl"}),
    DEBT_TRANSFER_SETTLEMENT_EVENT_TYPE: frozenset({DEBT_TRANSFER_SETTLEMENT_EVENT_TYPE}),
}
# Each key classifies a counterpart line only on the account types listed with it.
_INTENT_ACTIVITIES: dict[str, tuple[CashActivity, frozenset[AccountType]]] = {
    "investment_purchase": ("Investing", frozenset({AccountType.ASSET})),
    "investment_sale": ("Investing", frozenset({AccountType.ASSET})),
    "loan_principal": ("Financing", frozenset({AccountType.LIABILITY})),
    "card_repayment": ("Financing", frozenset({AccountType.LIABILITY})),
}
_CATEGORY_ACTIVITIES: dict[str, tuple[CashActivity, frozenset[AccountType]]] = {
    "LOAN_PRINCIPAL": ("Financing", frozenset({AccountType.LIABILITY})),
    "CARD_REPAYMENT": ("Financing", frozenset({AccountType.LIABILITY})),
    "INVESTMENT_TRADE": ("Investing", frozenset({AccountType.ASSET})),
    "SETTLEMENT": ("Operating", frozenset({AccountType.ASSET, AccountType.LIABILITY})),
}
# Equity lines that state an opening stock or a statement gap, not a contribution or a withdrawal.
_STOCK_EVENT_TYPES: frozenset[str] = frozenset({"opening_balance", account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE})
_SECTIONS = ("operating", "investing", "financing")
CASH_FLOW_UNCLASSIFIED_LINE_ID = "unclassified"
CASH_FLOW_OPENING_STOCK_LINE_ID = "opening_stock"
_FIXED_LINE_IDS = frozenset({CASH_FLOW_UNCLASSIFIED_LINE_ID, CASH_FLOW_OPENING_STOCK_LINE_ID})


@dataclass(frozen=True, slots=True)
class _EntryFacts:
    id: UUID
    entry_date: date
    memo: str
    source_type: JournalEntrySourceType
    source_id: UUID | None
    decision_anchor_id: UUID | None
    decision_authority_state: JournalEntryAuthorityState
    reviewed_intent: str | None = None


@dataclass(frozen=True, slots=True)
class _LineFacts:
    id: UUID
    direction: Direction
    amount: Decimal
    currency: str
    event_type: str | None
    economic_category: str | None
    gap_start: str | None = None
    gap_end: str | None = None


def _gap_months_between(gap_start: str | None, gap_end: str | None) -> list[str]:
    if not gap_start or not gap_end:
        return []
    try:
        start_d = date.fromisoformat(gap_start) + timedelta(days=1)
        end_d = date.fromisoformat(gap_end) - timedelta(days=1)
    except ValueError:
        return []
    if start_d > end_d:
        return []
    months: list[str] = []
    year, month = start_d.year, start_d.month
    while date(year, month, 1) <= end_d and len(months) < 120:
        months.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


@dataclass(frozen=True, slots=True)
class _CashEvent:
    entry: _EntryFacts
    cash_lines: tuple[tuple[_LineFacts, AccountLike], ...]
    counterpart_lines: tuple[tuple[_LineFacts, AccountLike], ...]

    @property
    def has_authoritative_decision(self) -> bool:
        return (
            self.entry.decision_authority_state == JournalEntryAuthorityState.ANCHORED
            and self.entry.decision_anchor_id is not None
        )

    def _producer_activity(self) -> CashActivity | None:
        """Activity of a whole system event whose producer names it, e.g. a sale with its realized gain."""
        cash_event_types = {line.event_type for line, _account in self.cash_lines}
        if not (
            self.entry.source_type == JournalEntrySourceType.SYSTEM
            and self.has_authoritative_decision
            and len(cash_event_types) == 1
        ):
            return None
        event_type = next(iter(cash_event_types))
        if event_type is None:
            return None
        allowed_companions = _EXPLICIT_EVENT_COMPANIONS.get(event_type, frozenset())
        if not {line.event_type for line, _ in self.counterpart_lines} <= allowed_companions:
            return None
        return _EXPLICIT_EVENT_ACTIVITIES.get(event_type)

    @property
    def stated_by_person(self) -> bool:
        """Whether a person typed the entry or confirmed what it says."""
        return self.entry.source_type in (JournalEntrySourceType.MANUAL, JournalEntrySourceType.USER_CONFIRMED)

    def _stated_activity(self, line: _LineFacts, account: AccountLike) -> CashActivity | None:
        """What the event itself says about one counterpart line: the reviewed intent, then the line's category."""
        if not self.has_authoritative_decision:
            return None
        for key, rules in (
            (self.entry.reviewed_intent, _INTENT_ACTIVITIES),
            (line.economic_category, _CATEGORY_ACTIVITIES),
        ):
            rule = rules.get(key or "")
            if rule is not None and account.type in rule[1]:
                return rule[0]
        return None

    def _counterpart_activity(
        self,
        line: _LineFacts,
        account: AccountLike,
        framework_id: PersonalReportingFrameworkId,
        disposed: frozenset[CashActivity | None] = frozenset(),
    ) -> CashActivity | None:
        """Activity of the cash that moved against one counterpart line, or None when nothing states it.

        In this order: what a person stated on the line, the confirmed nature under the standard, then what a
        machine stated. Without any of these, equity that a person holds is financing (owner capital is the only
        nature a person can give it), an income or expense line follows the nature of its category, and a liability
        that an internal transfer paid is financing. An income or expense line that nothing places is the gain, loss
        or cost of a sale when the entry sells an asset, and else is operating. ``disposed`` holds the activities of
        the sold asset lines: the line follows them when they agree, and is unstated when they differ.
        """
        if account.type == AccountType.EQUITY and (
            # A system producer's equity line restates a balance. The reserve name also covers an adjustment that
            # reconciliation has since relabelled.
            account.is_system
            or self.entry.source_type == JournalEntrySourceType.SYSTEM
            or account.name == VALUATION_RESERVE_ACCOUNT_NAME
            or line.event_type in _STOCK_EVENT_TYPES
        ):
            return None
        stated = self._stated_activity(line, account)
        if stated is not None and self.stated_by_person:
            return stated
        if account.nature is not None:
            return NATURE_PLACEMENTS[(account.nature, framework_id)].cash_flow_activity
        if account.type == AccountType.EQUITY:
            return "Financing"
        if stated is not None:
            return stated
        if account.type in (AccountType.INCOME, AccountType.EXPENSE):
            category = line.economic_category if self.has_authoritative_decision else None
            nature = category_nature(category, account.type)
            if nature:
                return NATURE_PLACEMENTS[(nature, framework_id)].cash_flow_activity
            if not disposed:
                return "Operating"
            return next(iter(disposed)) if len(disposed) == 1 else None
        cash_event_types = {cash_line.event_type for cash_line, _account in self.cash_lines}
        if account.type == AccountType.LIABILITY and cash_event_types <= {
            "transfer_in",
            "transfer_out",
            TRANSFER_SETTLEMENT_EVENT_TYPE,
        }:
            return "Financing"
        return None

    def activity_parts(
        self, framework_id: PersonalReportingFrameworkId, *, cash_received: bool
    ) -> tuple[tuple[CashActivity | None, tuple[tuple[_LineFacts, AccountLike], ...]], ...]:
        """Group the counterpart lines by the activity each one states."""
        producer_activity = self._producer_activity()
        if producer_activity is not None or not self.counterpart_lines:
            return ((producer_activity, self.counterpart_lines),)
        # Cash comes in and a non-cash asset leaves: the entry sells that asset (IAS 7.16, ASC 230-10-45-12).
        disposed = frozenset(
            self._counterpart_activity(line, account, framework_id)
            for line, account in self.counterpart_lines
            if cash_received and account.type == AccountType.ASSET and line.direction == Direction.CREDIT
        )
        parts: dict[CashActivity | None, list[tuple[_LineFacts, AccountLike]]] = {}
        for line, account in self.counterpart_lines:
            activity = self._counterpart_activity(line, account, framework_id, disposed)
            parts.setdefault(activity, []).append((line, account))
        return tuple((activity, tuple(lines)) for activity, lines in parts.items())


def _cash_delta(line: _LineFacts) -> Decimal:
    return line.amount if line.direction == Direction.DEBIT else -line.amount


def _event_lineage(
    event: _CashEvent,
    *,
    activity: CashActivity | None,
    reason_code: str | None,
    counterpart_lines: tuple[tuple[_LineFacts, AccountLike], ...] | None = None,
) -> dict[str, object]:
    all_lines = (*event.cash_lines, *(event.counterpart_lines if counterpart_lines is None else counterpart_lines))
    return {
        "journal_entry_id": event.entry.id,
        "journal_line_ids": [line.id for line, _account in all_lines],
        "source_type": event.entry.source_type.value,
        "source_id": event.entry.source_id,
        "decision_anchor_id": event.entry.decision_anchor_id,
        "decision_authority_state": event.entry.decision_authority_state.value,
        "event_types": sorted({line.event_type for line, _account in all_lines if line.event_type is not None}),
        "activity": activity,
        "reason_code": reason_code,
    }


async def _load_cash_events(
    db: AsyncSession,
    user_id: UUID,
    *,
    end_date: date,
    cash_account_ids: frozenset[UUID],
    account_by_id: dict[UUID, AccountLike],
    start_date: date = date.min,
) -> tuple[_CashEvent, ...]:
    """Load complete cash-touching entries belonging solely to the tenant (#2583)."""
    rows = await list_cash_event_rows(db, user_id, end_date=end_date, cash_account_ids=cash_account_ids)
    missing_account_ids = {row.account_id for row in rows}.difference(account_by_id)
    if missing_account_ids:
        account_by_id.update(await list_accounts_by_ids(db, user_id=user_id, account_ids=missing_account_ids))
    grouped: dict[UUID, tuple[_EntryFacts, list[tuple[_LineFacts, AccountLike]]]] = {}
    for row in rows:
        group = grouped.get(row.entry_id)
        if group is None:
            group = grouped[row.entry_id] = (
                _EntryFacts(
                    id=row.entry_id,
                    entry_date=row.entry_date,
                    memo=row.memo,
                    source_type=row.source_type,
                    source_id=row.source_id,
                    decision_anchor_id=row.decision_anchor_id,
                    decision_authority_state=row.decision_authority_state,
                ),
                [],
            )
        group[1].append(
            (
                _LineFacts(
                    id=row.line_id,
                    direction=row.direction,
                    amount=row.amount,
                    currency=row.currency,
                    event_type=row.event_type,
                    economic_category=row.economic_category,
                    gap_start=row.gap_start,
                    gap_end=row.gap_end,
                ),
                account_by_id[row.account_id],
            )
        )

    # Only a balance-sheet counterpart needs the reviewed intent; income, expense and equity speak for themselves.
    # Earlier entries move the opening cash and claim no activity, so their intent is not read either.
    intent_anchor_ids = {
        entry.decision_anchor_id
        for entry, lines in grouped.values()
        if entry.decision_anchor_id is not None
        and entry.entry_date >= start_date
        and entry.decision_authority_state == JournalEntryAuthorityState.ANCHORED
        and any(
            account.id not in cash_account_ids and account.type in (AccountType.ASSET, AccountType.LIABILITY)
            for _line, account in lines
        )
    }
    intents = {}
    if intent_anchor_ids:
        from src.extraction import reviewed_intents_by_anchor

        intents = await reviewed_intents_by_anchor(db, user_id=user_id, anchor_ids=intent_anchor_ids)

    events: list[_CashEvent] = []
    for entry, lines in grouped.values():
        if (intent := intents.get(entry.decision_anchor_id)) is not None:
            entry = replace(entry, reviewed_intent=intent.value)
        cash_lines = tuple(pair for pair in lines if pair[1].id in cash_account_ids)
        if not cash_lines:
            continue
        events.append(
            _CashEvent(
                entry=entry,
                cash_lines=cash_lines,
                counterpart_lines=tuple(pair for pair in lines if pair[1].id not in cash_account_ids),
            )
        )
    return tuple(events)


@dataclass(frozen=True, slots=True)
class _LineRecord:
    line_id: str
    entry_date: date
    memo: str
    amount: Decimal
    lineage: dict[str, object]

    def event(self) -> dict[str, object]:
        return {**self.lineage, "entry_date": self.entry_date, "memo": self.memo, "amount": self.amount}


@dataclass(frozen=True, slots=True)
class _CashFlowBuild:
    document: dict[str, object]
    records: tuple[_LineRecord, ...]


def cash_flow_period(start_date: date | None, end_date: date | None) -> tuple[date, date]:
    """Return the requested cash-flow period (defaults to year-to-date of end_date)."""
    resolved_end_date = end_date or date.today()
    return start_date or date(resolved_end_date.year, 1, 1), resolved_end_date


def cash_flow_line_id(item: Mapping[str, Any]) -> str:
    """Return deterministic statement line ID for an activity item (#2583)."""
    category = str(item["category"])
    key = "\x1f".join((category, str(item.get("description") or ""), str(item.get("account_id") or "")))
    return f"{category.lower()}-{text_digest(key)[:16]}"


async def generate_cash_flow(
    db: AsyncSession,
    user_id: UUID,
    *,
    start_date: date,
    end_date: date,
    currency: str | None = None,
    cash_account_ids: frozenset[UUID] | None = None,
    empty_custody_proven: bool | None = None,
    framework_id: PersonalReportingFrameworkId | None = None,
) -> dict[str, object]:
    """Generate cash flow from journal-entry cash-touch events, never account-period inference.

    ``framework_id`` defaults to the reporting standard of the user.
    """
    return (
        await _build_cash_flow(
            db,
            user_id,
            start_date=start_date,
            end_date=end_date,
            currency=currency,
            cash_account_ids=cash_account_ids,
            empty_custody_proven=empty_custody_proven,
            framework_id=framework_id,
        )
    ).document


async def cash_flow_line_events(
    db: AsyncSession,
    user_id: UUID,
    *,
    line_id: str,
    start_date: date,
    end_date: date,
    currency: str | None = None,
    cash_account_ids: frozenset[UUID] | None = None,
    framework_id: PersonalReportingFrameworkId | None = None,
) -> list[dict[str, object]] | None:
    """Return lineage records of one statement line in document order, or None for unknown line (#2583)."""
    build = await _build_cash_flow(
        db,
        user_id,
        start_date=start_date,
        end_date=end_date,
        currency=currency,
        cash_account_ids=cash_account_ids,
        framework_id=framework_id,
    )
    events = [record.event() for record in build.records if record.line_id == line_id]
    return None if not events and line_id not in _FIXED_LINE_IDS else events


async def cash_flow_line_events_page(
    db: AsyncSession,
    user_id: UUID,
    *,
    line_id: str,
    start_date: date,
    end_date: date,
    currency: str | None = None,
    cash_account_ids: frozenset[UUID] | None = None,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, object]], int] | None:
    """Return one page of cash-flow lineage records and total count, or None for unknown line."""
    events = await cash_flow_line_events(
        db,
        user_id,
        line_id=line_id,
        start_date=start_date,
        end_date=end_date,
        currency=currency,
        cash_account_ids=cash_account_ids,
    )
    if events is None:
        return None
    return events[offset : offset + limit], len(events)


def cash_flow_preview(document: Mapping[str, Any]) -> dict[str, object]:
    """Project a cash-flow document to its bounded preview (#2583)."""
    preview: dict[str, object] = {
        key: value for key, value in document.items() if key not in (*_SECTIONS, "event_lineage")
    }
    for section in _SECTIONS:
        lines: dict[str, dict[str, Any]] = {}
        for item in document.get(section) or ():
            line_id = cash_flow_line_id(item)
            amount = Decimal(str(item["amount"]))
            if (line := lines.get(line_id)) is None:
                lines[line_id] = {**item, "line_id": line_id, "amount": amount, "event_count": 1}
            else:
                line["amount"] += amount
                line["event_count"] += 1
        for line in lines.values():
            line["amount"] = _quantize_money(line["amount"])
        preview[section] = sorted(lines.values(), key=lambda line: (-abs(line["amount"]), line["line_id"]))
    reasons = Counter(record["reason_code"] for record in document.get("event_lineage") or ())
    preview["lineage_summary"] = {
        "event_count": sum(reasons.values()),
        "classified_event_count": reasons[None],
        "unclassified_event_count": reasons["cash_event_classification_ambiguous"],
        "opening_stock_event_count": reasons["opening_stock"],
    }
    return preview


def _line_record(event: _CashEvent, line_id: str, amount: Decimal, lineage: dict[str, object]) -> _LineRecord:
    return _LineRecord(
        line_id=line_id,
        entry_date=event.entry.entry_date,
        memo=event.entry.memo,
        amount=_quantize_money(amount),
        lineage=lineage,
    )


def _is_processing_account(account: AccountLike) -> bool:
    return account.is_system and account.code == _PROCESSING_ACCOUNT.code and account.type == AccountType.ASSET


def _is_non_cash_code(account: AccountLike) -> bool:
    return (account.code or "").strip().upper() in NON_CASH_ASSET_CODES


def _select_cash_account_ids(
    accounts: Sequence[AccountLike], cash_account_ids: frozenset[UUID] | None
) -> tuple[frozenset[UUID], frozenset[UUID]]:
    """Return effective cash account IDs (including system Processing) and exact selected IDs.

    Cash is the approved custody selection and every asset account confirmed as cash, with or without a
    statement. An account without a nature follows the code and name rule only when the user has no statement
    at all (``None``): statements that bind no cash account (an empty set) leave it out.
    """
    account_ids = {account.id for account in accounts}
    exact_selected_ids = {account_id for account_id in cash_account_ids or () if account_id in account_ids}
    selected_ids = exact_selected_ids | {
        account.id
        for account in accounts
        if account.type == AccountType.ASSET
        and not _is_processing_account(account)
        and (
            account.nature in _CASH_NATURES
            if account.nature is not None
            else cash_account_ids is None and looks_like_cash_account(name=account.name, code=account.code)
        )
    }

    if selected_ids:
        selected_ids.update(account.id for account in accounts if _is_processing_account(account))
    return frozenset(selected_ids), frozenset(exact_selected_ids)


async def cash_opening_positions(
    db: AsyncSession, user_id: UUID, *, as_of: date, cash_account_ids: frozenset[UUID]
) -> tuple[Any, ...]:
    """Return opening positions of cash accounts effective on or before as_of."""
    from src.ledger import list_opening_positions

    return tuple(
        position
        for position in await list_opening_positions(db, user_id=user_id, as_of=as_of)
        if position.account_id in cash_account_ids
    )


def opening_coverage_start(opening_positions: Iterable[Any]) -> date | None:
    """Return the latest effective date among opening positions (#2646)."""
    return max((position.effective_date for position in opening_positions), default=None)


def earliest_opening_start(opening_positions: Iterable[Any]) -> date | None:
    """Return the earliest effective date among opening positions (#3128)."""
    return min((position.effective_date for position in opening_positions), default=None)


@dataclass(frozen=True, slots=True)
class CashCoverage:
    start: date | None
    limiting_account_names: tuple[str, ...]
    latest_statement_end: date | None = None
    earliest_start: date | None = None


async def cash_coverage(
    db: AsyncSession,
    user_id: UUID,
    *,
    as_of: date,
    cash_account_id_sets: Sequence[frozenset[UUID] | None],
    latest_statement_end: date | None = None,
) -> CashCoverage:
    """Return coverage start over the union of cash accounts selected by each ID set."""
    accounts = await _load_accounts(db, user_id)
    cash_ids: set[UUID] = set()
    for ids in cash_account_id_sets:
        cash_ids.update(_select_cash_account_ids(accounts, ids)[0])
    positions = await cash_opening_positions(db, user_id, as_of=as_of, cash_account_ids=frozenset(cash_ids))
    start = opening_coverage_start(positions)
    earliest = earliest_opening_start(positions)
    names = {account.id: account.name for account in accounts}
    limiting = sorted({names[p.account_id] for p in positions if p.effective_date == start and p.account_id in names})
    return CashCoverage(
        start=start,
        limiting_account_names=tuple(limiting),
        latest_statement_end=latest_statement_end,
        earliest_start=earliest,
    )


async def _build_cash_flow(
    db: AsyncSession,
    user_id: UUID,
    *,
    start_date: date,
    end_date: date,
    currency: str | None,
    cash_account_ids: frozenset[UUID] | None,
    empty_custody_proven: bool | None = None,
    framework_id: PersonalReportingFrameworkId | None = None,
) -> _CashFlowBuild:
    """Build the cash-flow document and its line records in one pass over cash events."""
    if start_date > end_date:
        raise ReportError("start_date must be before end_date")
    target_currency = _normalize_currency(require_base_currency(currency))
    standard = framework_id or await get_effective_reporting_standard(db, user_id=user_id)

    accounts = await _load_accounts(db, user_id)
    account_by_id = {account.id: account for account in accounts}
    effective_cash_ids, exact_selected_ids = _select_cash_account_ids(accounts, cash_account_ids)
    events = await _load_cash_events(
        db,
        user_id,
        start_date=start_date,
        end_date=end_date,
        cash_account_ids=effective_cash_ids,
        account_by_id=account_by_id,
    )
    opening_positions = await cash_opening_positions(db, user_id, as_of=end_date, cash_account_ids=effective_cash_ids)
    proven_openings = {
        (position.journal_entry_id, position.account_id): position
        for position in opening_positions
        if position.state == "authoritative" and position.decision is not None
    }

    prior_date = start_date - timedelta(days=1) if start_date > date.min else start_date
    fx_needs: set[tuple[str, str, date, date | None, date | None]] = set()
    for event in events:
        for line, _account in event.cash_lines:
            source = line.currency.upper()
            if source == target_currency:
                continue
            fx_needs.add((source, target_currency, end_date, None, None))
            if event.entry.entry_date < start_date:
                fx_needs.add((source, target_currency, prior_date, None, None))
            elif event.entry.entry_date <= end_date:
                fx_needs.add((source, target_currency, event.entry.entry_date, None, None))

    fx_rates = await _prefetch_fx_rates(db, list(fx_needs), "cash flow", prefetched_cls=PrefetchedFxRates)

    def converted_delta(line: _LineFacts, rate_date: date) -> Decimal:
        rate = _require_prefetched_rate(fx_rates, line.currency, target_currency, rate_date)
        return _cash_delta(line) * rate

    beginning_cash = Decimal("0")
    ending_cash = Decimal("0")
    activity_items: dict[CashActivity, list[dict[str, object]]] = {
        "Operating": [],
        "Investing": [],
        "Financing": [],
    }
    event_lineage: list[dict[str, object]] = []
    records: list[_LineRecord] = []
    unclassified_cash = Decimal("0")
    opening_stock_adjustment = Decimal("0")
    fx_conversion_spread = Decimal("0")
    unrounded_classified = Decimal("0")
    opening_gap_months: set[str] = set()
    proof_reasons: set[str] = set()
    unconfirmed_cash_accounts: list[str] = []
    if not cash_account_ids and any(
        account.type == AccountType.ASSET and account.nature is None and not account.is_system for account in accounts
    ):
        # No statement binds a cash account, so what these accounts hold is open. The statement names them.
        unconfirmed_cash_accounts = [
            account.name
            for account in await list_unclassified_accounts_with_activity(db, user_id, as_of_date=end_date)
            if account.type == AccountType.ASSET and not _is_non_cash_code(account)
        ]
    if cash_account_ids is None:
        if unconfirmed_cash_accounts or not effective_cash_ids:
            proof_reasons.add("cash_identity_compatibility_fallback")
    elif cash_account_ids:
        if not exact_selected_ids:
            proof_reasons.add("cash_identity_missing")
    elif unconfirmed_cash_accounts:
        proof_reasons.add("cash_identity_missing")
    elif not effective_cash_ids:
        is_proven_empty = empty_custody_proven
        if is_proven_empty is None:
            from src.extraction import list_statement_contributions

            has_auth_stmt = any(
                c.is_authoritative for c in await list_statement_contributions(db, user_id=user_id, as_of=end_date)
            )
            is_proven_empty = has_auth_stmt and not await _has_unbacked_asset_cash_lines(db, user_id, end_date=end_date)
        if not is_proven_empty:
            proof_reasons.add("cash_identity_missing")

    if any(position.state != "authoritative" or position.decision is None for position in opening_positions):
        proof_reasons.add("opening_position_unproven")
    earliest_opening = earliest_opening_start(opening_positions)
    earliest_by_account: dict[UUID, date] = {}
    for position in opening_positions:
        existing = earliest_by_account.get(position.account_id)
        if existing is None or position.effective_date < existing:
            earliest_by_account[position.account_id] = position.effective_date
    if earliest_opening is not None and earliest_opening > start_date:
        proof_reasons.add("opening_coverage_starts_after_period")
    elif any(
        (acct_open := earliest_by_account.get(account.id)) is not None and event.entry.entry_date < acct_open
        for event in events
        for _line, account in event.cash_lines
    ):
        proof_reasons.add("opening_coverage_starts_after_period")

    for event in events:
        beginning_movement = (
            sum((converted_delta(line, prior_date) for line, _ in event.cash_lines), Decimal("0"))
            if event.entry.entry_date < start_date
            else Decimal("0")
        )
        beginning_cash += beginning_movement
        ending_movement = sum((converted_delta(line, end_date) for line, _ in event.cash_lines), Decimal("0"))
        ending_cash += ending_movement
        if not event.has_authoritative_decision and (beginning_movement or ending_movement):
            proof_reasons.add("cash_event_decision_unproven")
        if not (start_date <= event.entry.entry_date <= end_date):
            continue

        true_opening_lines = tuple(
            (line, account)
            for line, account in event.cash_lines
            if (
                (position := proven_openings.get((event.entry.id, account.id))) is not None
                and position.effective_date == event.entry.entry_date
                and position.currency == line.currency
                and position.amount == _cash_delta(line)
            )
        )
        gap_plug_lines = tuple(
            (line, account)
            for line, account in event.cash_lines
            if (
                line.event_type in (account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE, TRANSFER_OPENING_EVENT_TYPE)
                and event.entry.source_type == JournalEntrySourceType.SYSTEM
                and event.has_authoritative_decision
            )
        )
        if true_opening_lines:
            opening_amount = sum(
                (converted_delta(line, event.entry.entry_date) for line, _ in true_opening_lines), Decimal("0")
            )
            if event.entry.entry_date == start_date:
                beginning_cash += opening_amount
            else:
                opening_stock_adjustment += opening_amount
            lineage = _event_lineage(event, activity=None, reason_code="opening_stock")
            event_lineage.append(lineage)
            records.append(_line_record(event, CASH_FLOW_OPENING_STOCK_LINE_ID, opening_amount, lineage))
        if gap_plug_lines:
            gap_amount = sum(
                (converted_delta(line, event.entry.entry_date) for line, _ in gap_plug_lines), Decimal("0")
            )
            opening_stock_adjustment += gap_amount
            for line, _account in gap_plug_lines:
                opening_gap_months.update(_gap_months_between(line.gap_start, line.gap_end))
            lineage = _event_lineage(event, activity=None, reason_code="opening_stock")
            event_lineage.append(lineage)
            records.append(_line_record(event, CASH_FLOW_OPENING_STOCK_LINE_ID, gap_amount, lineage))

        opening_line_ids = {line.id for line, _ in (*true_opening_lines, *gap_plug_lines)}
        movement = sum(
            (
                converted_delta(line, event.entry.entry_date)
                for line, _ in event.cash_lines
                if line.id not in opening_line_ids
            ),
            Decimal("0"),
        )
        if movement == Decimal("0"):
            continue
        parts = event.activity_parts(standard, cash_received=movement > 0)
        split = [(activity, lines, movement) for activity, lines in parts]
        if len(parts) > 1:
            exact = len({line.currency.upper() for line, _ in (*event.cash_lines, *event.counterpart_lines)}) == 1
            if exact:
                split = [
                    (
                        activity,
                        lines,
                        -sum((converted_delta(line, event.entry.entry_date) for line, _ in lines), Decimal("0")),
                    )
                    for activity, lines in parts
                ]
                # Each line has its own booked rate and the ledger tolerates a cent, so the parts can miss the cash.
                exact = sum((amount for _activity, _lines, amount in split), Decimal("0")) == movement
            if not exact:
                # The cash cannot be split across the counterpart lines: claim no activity for any of it.
                split = [(None, event.counterpart_lines, movement)]
        for activity, counterpart_lines, amount in split:
            if amount == Decimal("0"):
                continue
            if activity is None:
                is_cross_ccy_cash_conversion = (
                    not counterpart_lines
                    and len(event.cash_lines) >= 2
                    and len({line.currency.upper() for line, _ in event.cash_lines}) > 1
                )
                if is_cross_ccy_cash_conversion:
                    fx_conversion_spread += amount
                    event_lineage.append(_event_lineage(event, activity=None, reason_code="fx_conversion_spread"))
                    continue
                unclassified_cash += amount
                proof_reasons.add("cash_event_classification_ambiguous")
                lineage = _event_lineage(
                    event,
                    activity=None,
                    reason_code="cash_event_classification_ambiguous",
                    counterpart_lines=counterpart_lines,
                )
                event_lineage.append(lineage)
                records.append(_line_record(event, CASH_FLOW_UNCLASSIFIED_LINE_ID, amount, lineage))
                continue
            unrounded_classified += amount
            counterpart_accounts = {account.id: account for _line, account in counterpart_lines}
            names_label = ", ".join(sorted(account.name for account in counterpart_accounts.values()))
            item = {
                "category": activity,
                "subcategory": names_label,
                "amount": _quantize_money(amount),
                "description": f"{'Inflow' if amount > 0 else 'Outflow'} - {names_label}",
                "account_id": next(iter(counterpart_accounts)) if len(counterpart_accounts) == 1 else None,
            }
            lineage = _event_lineage(event, activity=activity, reason_code=None, counterpart_lines=counterpart_lines)
            event_lineage.append(lineage)
            records.append(_line_record(event, cash_flow_line_id(item), amount, lineage))
            activity_items[activity].append(item)

    operating_items = activity_items["Operating"]
    investing_items = activity_items["Investing"]
    financing_items = activity_items["Financing"]
    for items in (operating_items, investing_items, financing_items):
        items.sort(key=lambda item: abs(Decimal(str(item["amount"]))), reverse=True)

    operating_total = _line_total(operating_items)
    investing_total = _line_total(investing_items)
    financing_total = _line_total(financing_items)
    calculated_fx_effect = fx_conversion_spread
    if fx_needs:
        for event in events:
            ref_date = prior_date if event.entry.entry_date < start_date else event.entry.entry_date
            if ref_date <= end_date:
                for line, _ in event.cash_lines:
                    if line.currency.upper() != target_currency:
                        calculated_fx_effect += converted_delta(line, end_date) - converted_delta(line, ref_date)
    fx_effect = _quantize_money(calculated_fx_effect)

    bridge = calculate_cash_flow_bridge(
        beginning_cash=beginning_cash,
        ending_cash=ending_cash,
        operating_total=operating_total,
        investing_total=investing_total,
        financing_total=financing_total,
        unclassified_cash=unclassified_cash,
        opening_stock_adjustment=opening_stock_adjustment,
        fx_effect=fx_effect,
    )
    unrounded_delta = (ending_cash - beginning_cash) - (
        unrounded_classified + unclassified_cash + opening_stock_adjustment + calculated_fx_effect
    )
    if fx_needs and bridge.discrepancy != Decimal("0.00"):
        from src.reporting.base.balance_sheet_calculator import absorb_translation_rounding

        adjusted_fx_effect = absorb_translation_rounding(
            cta_adjustment=fx_effect,
            residual=bridge.discrepancy,
            rounded_figure_count=len(operating_items) + len(investing_items) + len(financing_items) + 4,
            unrounded_delta=unrounded_delta,
        )
        if adjusted_fx_effect != fx_effect:
            bridge = calculate_cash_flow_bridge(
                beginning_cash=beginning_cash,
                ending_cash=ending_cash,
                operating_total=operating_total,
                investing_total=investing_total,
                financing_total=financing_total,
                unclassified_cash=unclassified_cash,
                opening_stock_adjustment=opening_stock_adjustment,
                fx_effect=adjusted_fx_effect,
            )

    return _CashFlowBuild(
        document={
            "start_date": start_date,
            "end_date": end_date,
            "currency": target_currency,
            "operating": operating_items,
            "investing": investing_items,
            "financing": financing_items,
            "summary": {
                "operating_activities": bridge.operating_total,
                "investing_activities": bridge.investing_total,
                "financing_activities": bridge.financing_total,
                "net_cash_flow": bridge.net_cash_flow,
                "beginning_cash": _quantize_money(beginning_cash),
                "ending_cash": _quantize_money(ending_cash),
            },
            "cash_bridge": {
                "classified_activity": bridge.classified_activity,
                "unclassified_cash": _quantize_money(unclassified_cash),
                "fx_effect": bridge.fx_effect,
                "opening_stock_adjustment": _quantize_money(opening_stock_adjustment),
                **({"opening_gap_months": sorted(opening_gap_months)} if opening_gap_months else {}),
                "cash_delta": bridge.cash_delta,
                "discrepancy": bridge.discrepancy,
                "reconciles": bridge.reconciles,
            },
            "event_lineage": event_lineage,
            "proof_state": "proven" if not proof_reasons else "unproven",
            "proof_reasons": sorted(proof_reasons),
            **({"unconfirmed_cash_accounts": unconfirmed_cash_accounts} if unconfirmed_cash_accounts else {}),
        },
        records=tuple(records),
    )
