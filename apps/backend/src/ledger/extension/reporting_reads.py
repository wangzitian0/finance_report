"""Typed SQL read ports for ``reporting`` consumers of ``ledger`` ORM models."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Select, case, exists, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.audit import JournalEntrySourceType
from src.ledger.base.read_models import (
    AccountBalanceAggregateRow,
    AccountSourceTypeRow,
    AccountView,
    CashEventRowView,
    CategoryBreakdownBucketRow,
    EquityTranslationLineView,
    JournalEntryView,
    JournalLineView,
    NetIncomeBucketRow,
    NetWorthLedgerBucketRow,
)
from src.ledger.base.vocabulary import (
    NON_CASH_ASSET_CODES,
    TO_CONFIRM_TAG,
    AccountType,
    Direction,
    JournalEntryAuthorityState,
    JournalEntryStatus,
)
from src.ledger.extension.processing import TAKEN_BACK_EVENT_TAG
from src.ledger.extension.read_ports import (
    _to_account_view,
    _to_journal_entry_view,
    _to_journal_line_view,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine, active_journal_entry_filter


def _as_decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value is None:
        return Decimal("0")
    return Decimal(str(value))


def _base_ledger_lines_filter(
    stmt: Any,
    user_id: UUID,
    account_types: Sequence[AccountType] | None,
    as_of_date: date | None,
    *,
    account_id: UUID | None = None,
    start_date: date | None = None,
    start_inclusive: bool = True,
    as_of_inclusive: bool = True,
    exclude_fx_revaluation: bool = True,
) -> Any:
    """Apply canonical reporting joins and active non-revaluation filters to a JournalLine/Account select."""
    stmt = stmt.join(JournalEntry, JournalLine.journal_entry_id == JournalEntry.id).where(
        JournalEntry.user_id == user_id,
        active_journal_entry_filter(JournalEntry),
    )
    if account_types is not None:
        stmt = stmt.where(Account.user_id == user_id, Account.type.in_(account_types))
    if account_id is not None:
        stmt = stmt.where(JournalLine.account_id == account_id)
    if exclude_fx_revaluation:
        stmt = stmt.where(JournalEntry.source_type != JournalEntrySourceType.FX_REVALUATION)
    if as_of_date is not None:
        stmt = stmt.where(
            JournalEntry.entry_date <= as_of_date if as_of_inclusive else JournalEntry.entry_date < as_of_date
        )
    if start_date is not None:
        stmt = stmt.where(
            JournalEntry.entry_date >= start_date if start_inclusive else JournalEntry.entry_date > start_date
        )
    return stmt


def _ledger_lines_query(
    *columns: Any,
    user_id: UUID,
    account_types: Sequence[AccountType] | None = None,
    as_of_date: date | None = None,
    account_id: UUID | None = None,
    start_date: date | None = None,
    start_inclusive: bool = True,
    as_of_inclusive: bool = True,
    exclude_fx_revaluation: bool = True,
    join_account: bool = True,
) -> Any:
    """Build a canonical tenant-scoped JournalLine -> (Account) -> JournalEntry select."""
    stmt = select(*columns)
    if join_account:
        stmt = stmt.join(Account, JournalLine.account_id == Account.id).where(Account.user_id == user_id)
    return _base_ledger_lines_filter(
        stmt,
        user_id,
        account_types,
        as_of_date,
        account_id=account_id,
        start_date=start_date,
        start_inclusive=start_inclusive,
        as_of_inclusive=as_of_inclusive,
        exclude_fx_revaluation=exclude_fx_revaluation,
    )


async def list_user_accounts(
    db: AsyncSession,
    user_id: UUID,
    *,
    account_types: tuple[AccountType, ...] | Sequence[AccountType] | None = None,
) -> list[AccountView]:
    """Return owned accounts filtered optionally by ``account_types``."""
    stmt = select(Account).where(Account.user_id == user_id)
    if account_types is not None:
        stmt = stmt.where(Account.type.in_(account_types))
    rows = (await db.execute(stmt)).scalars().all()
    return [_to_account_view(row) for row in rows]


async def list_unclassified_accounts_with_activity(
    db: AsyncSession, user_id: UUID, *, as_of_date: date
) -> list[AccountView]:
    """Return the person's accounts without a nature that have active posted lines on or before ``as_of_date``."""
    has_activity = exists(
        select(JournalLine.id)
        .join(JournalEntry, JournalLine.journal_entry_id == JournalEntry.id)
        .where(
            JournalLine.account_id == Account.id,
            JournalEntry.user_id == user_id,
            active_journal_entry_filter(JournalEntry),
            JournalEntry.entry_date <= as_of_date,
        )
    )
    stmt = (
        select(Account)
        .where(Account.user_id == user_id, Account.nature.is_(None), Account.is_system.is_(False), has_activity)
        .order_by(Account.name, Account.id)
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [_to_account_view(row) for row in rows]


async def list_unclassified_accounts_that_move_money(
    db: AsyncSession,
    user_id: UUID,
    *,
    start_date: date,
    end_date: date,
    as_of_date: date,
    placing_categories: Mapping[AccountType, Collection[str]],
) -> list[AccountView]:
    """The unclassified accounts, among those with activity, whose missing nature changes where an amount lands.

    Every asset and liability account is one. An account of a type in ``placing_categories`` is one only when it
    has a line between ``start_date`` and ``end_date`` whose category is not one of those listed for its type. A
    line states its category only on an anchored decision. A line that waits for a person to confirm its category
    is asked about by itself, so it does not count. Any other account type is never one.
    """

    def lines_of_the_account(*conditions: ColumnElement[bool]) -> ColumnElement[bool]:
        return exists(
            select(JournalLine.id)
            .join(JournalEntry, JournalLine.journal_entry_id == JournalEntry.id)
            .where(
                JournalLine.account_id == Account.id,
                JournalEntry.user_id == user_id,
                active_journal_entry_filter(JournalEntry),
                *conditions,
            )
        )

    category = case(
        (
            (JournalEntry.decision_authority_state == JournalEntryAuthorityState.ANCHORED)
            & JournalEntry.decision_anchor_id.is_not(None),
            JournalLine.tags["economic_category"].astext,
        ),
        else_=None,
    )
    unplaced = [
        (Account.type == account_type)
        & lines_of_the_account(
            JournalEntry.entry_date >= start_date,
            JournalEntry.entry_date <= end_date,
            func.coalesce(category, "").not_in(sorted(categories)),
            func.coalesce(JournalLine.tags[TO_CONFIRM_TAG].astext, "") != "true",
        )
        for account_type, categories in placing_categories.items()
    ]
    stmt = (
        select(Account)
        .where(
            Account.user_id == user_id,
            Account.nature.is_(None),
            Account.is_system.is_(False),
            lines_of_the_account(JournalEntry.entry_date <= as_of_date),
            or_(Account.type.in_((AccountType.ASSET, AccountType.LIABILITY)), *unplaced),
        )
        .order_by(Account.name, Account.id)
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [_to_account_view(row) for row in rows]


async def list_cash_eligible_asset_account_ids(db: AsyncSession, user_id: UUID) -> frozenset[UUID]:
    """Return active non-system asset account IDs excluding non-cash investment codes."""
    stmt = select(Account.id).where(
        Account.user_id == user_id,
        Account.type == AccountType.ASSET,
        Account.is_system.is_(False),
        Account.is_active.is_(True),
        or_(Account.code.is_(None), ~func.upper(func.trim(Account.code)).in_(NON_CASH_ASSET_CODES)),
    )
    return frozenset((await db.execute(stmt)).scalars().all())


async def distinct_active_ledger_currencies(
    db: AsyncSession,
    user_id: UUID,
    account_types: Sequence[AccountType],
    as_of_date: date,
    *,
    start_date: date | None = None,
) -> set[str]:
    """Return upper-cased distinct journal line currencies for active entries."""
    stmt = _base_ledger_lines_filter(
        select(JournalLine.currency).distinct().join(Account, JournalLine.account_id == Account.id),
        user_id,
        account_types,
        as_of_date,
        start_date=start_date,
    )
    return {row[0].upper() for row in (await db.execute(stmt)).all() if row[0]}


async def aggregate_account_balances_sql(
    db: AsyncSession,
    user_id: UUID,
    account_types: Sequence[AccountType],
    target_currency: str,
    as_of_date: date,
    fx_rates: dict[str, Decimal],
    *,
    start_date: date | None = None,
    effective_base_currency: str | None = None,
    include_native_balances: bool = False,
) -> list[AccountBalanceAggregateRow]:
    """Aggregate SQL SUM/GROUP BY converted and native balances per account."""
    fx_case_parts: list[tuple[Any, Any]] = []
    if AccountType.EQUITY in account_types and fx_rates and effective_base_currency is not None:
        fx_case_parts.append(
            (
                (Account.type == AccountType.EQUITY)
                & JournalLine.currency.in_(list(fx_rates.keys()))
                & (func.upper(JournalLine.currency) != target_currency.upper())
                & (
                    func.upper(func.coalesce(JournalEntry.base_currency, literal(effective_base_currency)))
                    == target_currency.upper()
                )
                & JournalLine.fx_rate.is_not(None),
                JournalLine.fx_rate,
            )
        )
    fx_case_parts.extend((JournalLine.currency == currency, literal(rate)) for currency, rate in fx_rates.items())
    fx_rate_expr = case(*fx_case_parts, else_=literal(Decimal("0"))) if fx_case_parts else literal(Decimal("0"))

    debit_normal = Account.type.in_((AccountType.ASSET, AccountType.EXPENSE))
    credit_normal = Account.type.in_((AccountType.LIABILITY, AccountType.EQUITY, AccountType.INCOME))
    sign_expr = case(
        (debit_normal & (JournalLine.direction == Direction.DEBIT), literal(1)),
        (debit_normal & (JournalLine.direction == Direction.CREDIT), literal(-1)),
        (credit_normal & (JournalLine.direction == Direction.CREDIT), literal(1)),
        (credit_normal & (JournalLine.direction == Direction.DEBIT), literal(-1)),
        else_=literal(1),
    )
    native_expr = case(
        (func.upper(JournalLine.currency) == func.upper(Account.currency), JournalLine.amount * sign_expr),
        else_=literal(Decimal("0")),
    )

    agg_stmt = _base_ledger_lines_filter(
        select(
            Account.id.label("account_id"),
            func.sum(JournalLine.amount * fx_rate_expr * sign_expr).label("balance"),
            func.sum(native_expr).label("native_balance"),
        ).join(Account, JournalLine.account_id == Account.id),
        user_id,
        account_types,
        as_of_date,
        start_date=start_date,
    ).group_by(Account.id)
    if not include_native_balances:
        agg_stmt = agg_stmt.where(JournalLine.currency.in_(list(fx_rates.keys())))

    rows = (await db.execute(agg_stmt)).all()
    return [
        AccountBalanceAggregateRow(
            account_id=row.account_id,
            balance=_as_decimal(row.balance),
            native_balance=_as_decimal(row.native_balance),
        )
        for row in rows
    ]


async def account_balances_up_to(
    db: AsyncSession, user_id: UUID, up_to: Mapping[UUID, date]
) -> dict[UUID, dict[str, Decimal]]:
    """Debit less credit of each account per currency, of the entries up to the date given for that account."""
    if not up_to:
        return {}
    signed = case((JournalLine.direction == Direction.DEBIT, JournalLine.amount), else_=-JournalLine.amount)
    stmt = _ledger_lines_query(
        JournalLine.account_id, JournalLine.currency, func.sum(signed), user_id=user_id, join_account=False
    ).where(or_(*((JournalLine.account_id == key) & (JournalEntry.entry_date <= day) for key, day in up_to.items())))
    balances: dict[UUID, dict[str, Decimal]] = {}
    for account_id, currency, total in await db.execute(stmt.group_by(JournalLine.account_id, JournalLine.currency)):
        balances.setdefault(account_id, {})[currency] = _as_decimal(total)
    return balances


async def list_account_source_types(
    db: AsyncSession,
    user_id: UUID,
    account_types: Sequence[AccountType],
    as_of_date: date,
    *,
    start_date: date | None = None,
    included_currencies: Collection[str] | None = None,
) -> list[AccountSourceTypeRow]:
    """Return distinct (account_id, source_type) pairs for active reporting lines."""
    stmt = _base_ledger_lines_filter(
        select(Account.id.label("account_id"), JournalEntry.source_type)
        .distinct()
        .join(JournalLine, JournalLine.account_id == Account.id),
        user_id,
        account_types,
        as_of_date,
        start_date=start_date,
    )
    if included_currencies is not None:
        stmt = stmt.where(JournalLine.currency.in_(list(included_currencies)))
    return [
        AccountSourceTypeRow(account_id=row.account_id, source_type=row.source_type)
        for row in (await db.execute(stmt)).all()
    ]


async def aggregate_net_income_buckets(
    db: AsyncSession,
    user_id: UUID,
    as_of_date: date,
    *,
    start_date: date | None = None,
) -> list[NetIncomeBucketRow]:
    """Aggregate P&L amounts by (currency, account_type, direction)."""
    agg_stmt = _base_ledger_lines_filter(
        select(
            JournalLine.currency,
            Account.type,
            JournalLine.direction,
            func.sum(JournalLine.amount).label("total"),
        ).join(Account, JournalLine.account_id == Account.id),
        user_id,
        (AccountType.INCOME, AccountType.EXPENSE),
        as_of_date,
        start_date=start_date,
    ).group_by(JournalLine.currency, Account.type, JournalLine.direction)
    return [
        NetIncomeBucketRow(
            currency=row.currency,
            account_type=row.type,
            direction=row.direction,
            total=_as_decimal(row.total),
        )
        for row in (await db.execute(agg_stmt)).all()
    ]


async def list_foreign_currency_translation_lines(
    db: AsyncSession,
    user_id: UUID,
    target_currency: str,
    as_of_date: date,
    *,
    base_currency: str | None = None,
) -> list[EquityTranslationLineView]:
    """Return active lines requiring historical-vs-spot FX translation variance calculation."""
    target = target_currency.upper()
    stmt = _base_ledger_lines_filter(
        select(
            JournalLine.journal_entry_id,
            JournalLine.direction,
            JournalLine.amount,
            JournalLine.currency,
            JournalLine.fx_rate,
            JournalEntry.entry_date,
            JournalEntry.base_currency,
            Account.type,
        ).join(Account, JournalLine.account_id == Account.id),
        user_id,
        (AccountType.ASSET, AccountType.LIABILITY, AccountType.EQUITY, AccountType.INCOME, AccountType.EXPENSE),
        as_of_date,
    )
    if base_currency is not None:
        effective_base = base_currency.upper()
        stmt = stmt.where(
            (func.upper(JournalLine.currency) != target)
            | (
                func.upper(JournalLine.currency)
                != func.upper(func.coalesce(JournalEntry.base_currency, literal(effective_base)))
            )
        )
    else:
        stmt = stmt.where(JournalLine.currency != target)
    return [
        EquityTranslationLineView(
            journal_entry_id=row.journal_entry_id,
            direction=row.direction,
            amount=_as_decimal(row.amount),
            currency=row.currency,
            fx_rate=row.fx_rate,
            entry_date=row.entry_date,
            base_currency=row.base_currency,
            account_type=row.type,
        )
        for row in (await db.execute(stmt)).all()
    ]


async def latest_active_journal_entry_date(db: AsyncSession, user_id: UUID) -> date | None:
    """Return the latest entry_date among active journal entries for ``user_id``."""
    stmt = (
        select(func.max(JournalEntry.entry_date))
        .where(JournalEntry.user_id == user_id)
        .where(active_journal_entry_filter(JournalEntry))
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def list_active_ledger_lines_with_accounts(
    db: AsyncSession,
    user_id: UUID,
    *,
    account_types: Sequence[AccountType] | None = None,
    start_date: date | None = None,
    start_inclusive: bool = True,
    as_of_date: date | None = None,
    as_of_inclusive: bool = True,
    exclude_fx_revaluation: bool = True,
) -> list[tuple[JournalLineView, AccountView]]:
    """Return active (JournalLineView, AccountView) pairs for reporting calculations."""
    stmt = _ledger_lines_query(
        JournalLine,
        Account,
        user_id=user_id,
        account_types=account_types,
        start_date=start_date,
        start_inclusive=start_inclusive,
        as_of_date=as_of_date,
        as_of_inclusive=as_of_inclusive,
        exclude_fx_revaluation=exclude_fx_revaluation,
    )
    return [
        (_to_journal_line_view(line), _to_account_view(account)) for line, account in (await db.execute(stmt)).all()
    ]


async def list_active_ledger_lines_with_accounts_and_entries(
    db: AsyncSession,
    user_id: UUID,
    *,
    account_types: Sequence[AccountType] | None = None,
    start_date: date | None = None,
    start_inclusive: bool = True,
    as_of_date: date | None = None,
    as_of_inclusive: bool = True,
    exclude_fx_revaluation: bool = True,
) -> list[tuple[JournalLineView, AccountView, JournalEntryView]]:
    """Return active (JournalLineView, AccountView, JournalEntryView) triples for reporting."""
    stmt = _ledger_lines_query(
        JournalLine,
        Account,
        JournalEntry,
        user_id=user_id,
        account_types=account_types,
        start_date=start_date,
        start_inclusive=start_inclusive,
        as_of_date=as_of_date,
        as_of_inclusive=as_of_inclusive,
        exclude_fx_revaluation=exclude_fx_revaluation,
    )
    return [
        (_to_journal_line_view(line), _to_account_view(account), _to_journal_entry_view(entry))
        for line, account, entry in (await db.execute(stmt)).all()
    ]


async def list_account_lineage_lines(
    db: AsyncSession,
    user_id: UUID,
    account_id: UUID,
    *,
    as_of_date: date,
    start_date: date | None = None,
) -> list[tuple[JournalLineView, JournalEntryView]]:
    """Return disaggregated active lines for ``account_id`` ordered newest first."""
    stmt = _ledger_lines_query(
        JournalLine,
        JournalEntry,
        user_id=user_id,
        account_id=account_id,
        start_date=start_date,
        as_of_date=as_of_date,
        join_account=False,
        exclude_fx_revaluation=True,
    ).order_by(JournalEntry.entry_date.desc(), JournalLine.created_at.desc())
    return [
        (_to_journal_line_view(line), _to_journal_entry_view(entry)) for line, entry in (await db.execute(stmt)).all()
    ]


async def aggregate_net_worth_ledger_buckets(
    db: AsyncSession,
    user_id: UUID,
    *,
    as_of_date: date,
    as_of_inclusive: bool = True,
    start_date: date | None = None,
    group_by_entry_date: bool = False,
) -> list[NetWorthLedgerBucketRow]:
    """Aggregate asset/liability movements for net-worth opening or daily series."""
    signed_columns = (JournalLine.account_id, Account.type, Account.name, JournalLine.currency, JournalLine.direction)
    extra_columns: tuple[Any, ...] = (JournalEntry.entry_date,) if group_by_entry_date else ()
    stmt = _ledger_lines_query(
        *signed_columns,
        *extra_columns,
        func.sum(JournalLine.amount).label("total"),
        user_id=user_id,
        account_types=(AccountType.ASSET, AccountType.LIABILITY),
        start_date=start_date,
        as_of_date=as_of_date,
        as_of_inclusive=as_of_inclusive,
    ).group_by(*signed_columns, *extra_columns)
    return [
        NetWorthLedgerBucketRow(
            account_id=row.account_id,
            account_type=row.type,
            account_name=row.name,
            currency=row.currency,
            direction=row.direction,
            total=_as_decimal(row.total),
            entry_date=row.entry_date if group_by_entry_date else None,
        )
        for row in (await db.execute(stmt)).all()
    ]


async def aggregate_category_breakdown_buckets(
    db: AsyncSession,
    user_id: UUID,
    breakdown_type: AccountType,
    *,
    start_date: date,
    as_of_date: date,
) -> list[CategoryBreakdownBucketRow]:
    """Aggregate income or expense totals per (account_id, currency, direction)."""
    stmt = _ledger_lines_query(
        Account.id.label("account_id"),
        JournalLine.currency,
        JournalLine.direction,
        func.sum(JournalLine.amount).label("total"),
        user_id=user_id,
        account_types=(breakdown_type,),
        start_date=start_date,
        as_of_date=as_of_date,
        exclude_fx_revaluation=True,
    ).group_by(Account.id, JournalLine.currency, JournalLine.direction)
    return [
        CategoryBreakdownBucketRow(
            account_id=row.account_id,
            currency=row.currency,
            direction=row.direction,
            total=_as_decimal(row.total),
        )
        for row in (await db.execute(stmt)).all()
    ]


async def list_anchored_pnl_lines_with_accounts(
    db: AsyncSession,
    user_id: UUID,
    *,
    start_date: date,
    end_date: date,
) -> list[tuple[JournalLineView, AccountView]]:
    """Return active anchored P&L (JournalLineView, AccountView) pairs for policy checks."""
    stmt = (
        select(JournalLine, Account)
        .join(JournalEntry, JournalLine.journal_entry_id == JournalEntry.id)
        .join(Account, JournalLine.account_id == Account.id)
        .where(
            JournalEntry.user_id == user_id,
            Account.user_id == user_id,
            active_journal_entry_filter(JournalEntry),
            JournalEntry.decision_authority_state == JournalEntryAuthorityState.ANCHORED,
            JournalEntry.decision_anchor_id.is_not(None),
            JournalEntry.entry_date >= start_date,
            JournalEntry.entry_date <= end_date,
            Account.type.in_((AccountType.INCOME, AccountType.EXPENSE)),
        )
    )
    return [
        (_to_journal_line_view(line), _to_account_view(account)) for line, account in (await db.execute(stmt)).all()
    ]


async def count_posted_journal_entries(db: AsyncSession, user_id: UUID) -> int:
    """Count journal entries currently in POSTED status for ``user_id``."""
    stmt = (
        select(func.count())
        .select_from(JournalEntry)
        .where(JournalEntry.user_id == user_id, JournalEntry.status == JournalEntryStatus.POSTED)
    )
    return int((await db.execute(stmt)).scalar_one() or 0)


async def count_distinct_account_currencies(db: AsyncSession, user_id: UUID) -> int:
    """Count distinct account currencies owned by ``user_id``."""
    stmt = select(func.count(func.distinct(Account.currency))).where(Account.user_id == user_id)
    return int((await db.execute(stmt)).scalar_one() or 0)


def build_cash_event_rows_statement(
    user_id: UUID,
    *,
    end_date: date,
    cash_account_ids: frozenset[UUID] | None = None,
) -> Select[tuple[Any, ...]]:
    """Build the complete-entry query so tenant predicates remain directly provable."""
    foreign_line = aliased(JournalLine)
    foreign_account = aliased(Account)
    cash_line = aliased(JournalLine)
    has_foreign_account = exists(
        select(foreign_line.id)
        .join(foreign_account, foreign_line.account_id == foreign_account.id)
        .where(foreign_line.journal_entry_id == JournalEntry.id)
        .where(foreign_account.user_id != user_id)
    )
    stmt = (
        select(
            JournalLine.id.label("line_id"),
            JournalLine.direction,
            JournalLine.amount,
            JournalLine.currency,
            # An entry that takes a repeated row back is the same kind of event as that row.
            func.coalesce(JournalLine.tags[TAKEN_BACK_EVENT_TAG].astext, JournalLine.event_type).label("event_type"),
            JournalLine.tags["economic_category"].astext.label("economic_category"),
            JournalLine.tags["gap_start"].astext.label("gap_start"),
            JournalLine.tags["gap_end"].astext.label("gap_end"),
            Account.id.label("account_id"),
            JournalEntry.id.label("entry_id"),
            JournalEntry.entry_date,
            JournalEntry.memo,
            JournalEntry.source_type,
            JournalEntry.source_id,
            JournalEntry.decision_anchor_id,
            JournalEntry.decision_authority_state,
        )
        .join(Account, JournalLine.account_id == Account.id)
        .join(JournalEntry, JournalLine.journal_entry_id == JournalEntry.id)
        .where(JournalEntry.user_id == user_id)
        .where(Account.user_id == user_id)
        .where(~has_foreign_account)
        .where(active_journal_entry_filter(JournalEntry))
        .where(JournalEntry.entry_date <= end_date)
        .order_by(JournalEntry.entry_date, JournalEntry.id, JournalLine.id)
    )
    if cash_account_ids is not None:
        has_cash_leg = exists(
            select(cash_line.id).where(
                cash_line.journal_entry_id == JournalEntry.id,
                cash_line.account_id.in_(cash_account_ids),
            )
        )
        stmt = stmt.where(has_cash_leg)
    return stmt


async def list_cash_event_rows(
    db: AsyncSession,
    user_id: UUID,
    *,
    end_date: date,
    cash_account_ids: frozenset[UUID] | None = None,
) -> list[CashEventRowView]:
    """Load complete cash-touching entries belonging solely to ``user_id``."""
    stmt = build_cash_event_rows_statement(user_id, end_date=end_date, cash_account_ids=cash_account_ids)
    return [
        CashEventRowView(
            line_id=row.line_id,
            direction=row.direction,
            amount=_as_decimal(row.amount),
            currency=row.currency,
            event_type=row.event_type,
            economic_category=row.economic_category,
            gap_start=row.gap_start,
            gap_end=row.gap_end,
            account_id=row.account_id,
            entry_id=row.entry_id,
            entry_date=row.entry_date,
            memo=row.memo,
            source_type=row.source_type,
            source_id=row.source_id,
            decision_anchor_id=row.decision_anchor_id,
            decision_authority_state=row.decision_authority_state,
        )
        for row in (await db.execute(stmt)).all()
    ]


async def has_unbacked_asset_cash_lines(db: AsyncSession, user_id: UUID, *, end_date: date) -> bool:
    """Return True when active non-investment non-system asset accounts have lines on or before ``end_date``."""
    foreign_line = aliased(JournalLine)
    foreign_account = aliased(Account)
    has_foreign_account = exists(
        select(foreign_line.id)
        .join(foreign_account, foreign_line.account_id == foreign_account.id)
        .where(foreign_line.journal_entry_id == JournalEntry.id)
        .where(foreign_account.user_id != user_id)
    )
    stmt = (
        select(JournalLine.id)
        .join(Account, JournalLine.account_id == Account.id)
        .join(JournalEntry, JournalLine.journal_entry_id == JournalEntry.id)
        .where(
            JournalEntry.user_id == user_id,
            Account.user_id == user_id,
            ~has_foreign_account,
            active_journal_entry_filter(JournalEntry),
            JournalEntry.entry_date <= end_date,
            Account.type == AccountType.ASSET,
            Account.is_system.is_(False),
            or_(Account.code.is_(None), ~func.upper(func.trim(Account.code)).in_(NON_CASH_ASSET_CODES)),
        )
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none() is not None


__all__ = [
    "account_balances_up_to",
    "aggregate_account_balances_sql",
    "aggregate_category_breakdown_buckets",
    "aggregate_net_income_buckets",
    "aggregate_net_worth_ledger_buckets",
    "build_cash_event_rows_statement",
    "count_distinct_account_currencies",
    "count_posted_journal_entries",
    "distinct_active_ledger_currencies",
    "has_unbacked_asset_cash_lines",
    "latest_active_journal_entry_date",
    "list_account_lineage_lines",
    "list_account_source_types",
    "list_active_ledger_lines_with_accounts",
    "list_active_ledger_lines_with_accounts_and_entries",
    "list_anchored_pnl_lines_with_accounts",
    "list_cash_eligible_asset_account_ids",
    "list_cash_event_rows",
    "list_foreign_currency_translation_lines",
    "list_user_accounts",
]
