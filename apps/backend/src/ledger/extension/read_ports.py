"""Typed SQL read/lock ports for ``ledger`` ORM models."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import ScalarSelect, Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.audit import JournalEntrySourceType
from src.ledger.base.read_models import (
    AccountLike,
    AccountView,
    DividendJournalLineView,
    JournalEntryView,
    JournalLineEntryPairView,
    JournalLineView,
)
from src.ledger.base.vocabulary import (
    AccountType,
    JournalEntryAuthorityState,
    JournalEntryStatus,
)
from src.ledger.extension.anchored_posting import current_anchored_journal_entries
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine, active_journal_entry_filter


def _to_account_view(row: AccountLike) -> AccountLike:
    if not isinstance(row, Account):
        return row
    return AccountView(
        id=row.id,
        user_id=row.user_id,
        name=row.name,
        type=row.type,
        currency=row.currency,
        is_active=row.is_active,
        is_system=row.is_system,
        code=getattr(row, "code", None),
        parent_id=getattr(row, "parent_id", None),
        description=getattr(row, "description", None),
    )


def _to_journal_line_view(row: JournalLine) -> JournalLineView:
    return JournalLineView(
        id=row.id,
        journal_entry_id=row.journal_entry_id,
        account_id=row.account_id,
        direction=row.direction,
        amount=row.amount,
        currency=row.currency,
        fx_rate=getattr(row, "fx_rate", None),
        event_type=getattr(row, "event_type", None),
        tags=getattr(row, "tags", None),
    )


def _to_journal_entry_view(row: JournalEntry, *, include_lines: bool = False) -> JournalEntryView:
    raw_lines = getattr(row, "lines", ()) if include_lines else ()
    lines = tuple(_to_journal_line_view(line) for line in (raw_lines or ()))
    return JournalEntryView(
        id=row.id,
        user_id=row.user_id,
        entry_date=row.entry_date,
        memo=row.memo,
        source_type=row.source_type,
        source_id=getattr(row, "source_id", None),
        status=row.status,
        base_currency=getattr(row, "base_currency", None),
        lines=lines,
    )


def cash_custody_account_ids_subquery(user_id: UUID) -> Select[tuple[UUID]]:
    """Return selectable active non-system asset account IDs excluding investments ('1300')."""
    return select(Account.id).where(
        Account.user_id == user_id,
        Account.type == AccountType.ASSET,
        Account.is_system.is_(False),
        Account.is_active.is_(True),
        or_(Account.code.is_(None), Account.code != "1300"),
    )


def active_asset_account_ids_subquery(user_id: UUID) -> Select[tuple[UUID]]:
    """Return selectable active asset account IDs owned by ``user_id``."""
    return select(Account.id).where(
        Account.user_id == user_id,
        Account.type == AccountType.ASSET,
        Account.is_active.is_(True),
    )


def owned_account_ids_subquery(user_id: UUID) -> Select[tuple[UUID]]:
    """Return selectable account IDs owned by ``user_id``."""
    return select(Account.id).where(Account.user_id == user_id)


def account_name_scalar_subquery(account_id_col: Any, *, user_id: UUID) -> ScalarSelect[str | None]:
    """Return correlated scalar subquery resolving owned account name."""
    return (
        select(Account.name).where(Account.id == account_id_col, Account.user_id == user_id).limit(1).scalar_subquery()
    )


def posted_journal_entry_ids_subquery(user_id: UUID) -> Select[tuple[UUID]]:
    """Return selectable IDs of POSTED/RECONCILED journal entries owned by ``user_id``."""
    return select(JournalEntry.id).where(
        JournalEntry.user_id == user_id,
        JournalEntry.status.in_((JournalEntryStatus.POSTED, JournalEntryStatus.RECONCILED)),
    )


async def get_account_by_id(db: AsyncSession, account_id: UUID) -> AccountView | None:
    """Return an account snapshot by ID without user filtering, or None."""
    row = await db.get(Account, account_id)
    return _to_account_view(row) if row is not None else None


async def get_owned_account_or_none(
    db: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    for_key_share: bool = False,
) -> AccountLike | None:
    """Return an owned account snapshot, optionally locking ``FOR KEY SHARE``."""
    stmt = select(Account).where(Account.id == account_id, Account.user_id == user_id)
    if for_key_share:
        stmt = stmt.with_for_update(read=True, key_share=True)
    if hasattr(db, "execute"):
        row = (await db.execute(stmt)).scalar_one_or_none()
    else:
        row = await db.scalar(stmt)
    return _to_account_view(row) if row is not None else None


async def find_account_id_by_name(
    db: AsyncSession,
    *,
    user_id: UUID,
    name: str,
    account_type: AccountType,
) -> UUID | None:
    """Return the matching account ID by name and type, or None."""
    stmt = select(Account.id).where(
        Account.user_id == user_id,
        Account.name == name,
        Account.type == account_type,
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def list_custody_accounts(db: AsyncSession, *, user_id: UUID) -> list[AccountView]:
    """Return active non-system asset/liability custody accounts ordered by name and ID."""
    stmt = (
        select(Account)
        .where(
            Account.user_id == user_id,
            Account.type.in_((AccountType.ASSET, AccountType.LIABILITY)),
            Account.is_system.is_(False),
            Account.is_active.is_(True),
        )
        .order_by(Account.name, Account.id)
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [_to_account_view(row) for row in rows]


async def list_active_custody_accounts(
    db: AsyncSession,
    *,
    user_id: UUID,
    limit: int = 20,
) -> list[AccountView]:
    """Return active asset/liability accounts ordered by name up to ``limit``."""
    stmt = (
        select(Account)
        .where(
            Account.user_id == user_id,
            Account.is_active.is_(True),
            Account.type.in_((AccountType.ASSET, AccountType.LIABILITY)),
        )
        .order_by(Account.name)
        .limit(limit)
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [_to_account_view(row) for row in rows]


async def list_account_names_by_ids(
    db: AsyncSession,
    *,
    user_id: UUID,
    account_ids: Collection[UUID],
) -> dict[UUID, str]:
    """Return ``account_id -> name`` mapping for owned accounts in ``account_ids``."""
    if not account_ids:
        return {}
    rows = (
        await db.execute(
            select(Account.id, Account.name).where(
                Account.user_id == user_id,
                Account.id.in_(account_ids),
            )
        )
    ).all()
    return {aid: name for aid, name in rows}


async def list_accounts_by_ids(
    db: AsyncSession,
    *,
    user_id: UUID,
    account_ids: Collection[UUID],
) -> dict[UUID, AccountView]:
    """Return ``account_id -> AccountView`` mapping for owned accounts in ``account_ids``."""
    if not account_ids:
        return {}
    rows = (
        (
            await db.execute(
                select(Account).where(
                    Account.user_id == user_id,
                    Account.id.in_(account_ids),
                )
            )
        )
        .scalars()
        .all()
    )
    return {row.id: _to_account_view(row) for row in rows}


async def get_journal_entry_by_id(
    db: AsyncSession,
    entry_id: UUID,
    *,
    include_lines: bool = False,
) -> JournalEntryView | None:
    """Return a journal entry snapshot by ID without user filtering, or None."""
    if not include_lines:
        row = await db.get(JournalEntry, entry_id)
        return _to_journal_entry_view(row, include_lines=False) if row is not None else None
    stmt = select(JournalEntry).where(JournalEntry.id == entry_id).options(selectinload(JournalEntry.lines))
    row = (await db.execute(stmt)).scalar_one_or_none()
    return _to_journal_entry_view(row, include_lines=True) if row is not None else None


async def get_owned_journal_entry_view(
    db: AsyncSession,
    *,
    user_id: UUID,
    entry_id: UUID,
    include_lines: bool = False,
) -> JournalEntryView | None:
    """Return an owned journal entry snapshot, or None."""
    stmt = select(JournalEntry).where(JournalEntry.user_id == user_id, JournalEntry.id == entry_id)
    if include_lines:
        stmt = stmt.options(selectinload(JournalEntry.lines))
    row = (await db.execute(stmt)).scalar_one_or_none()
    return _to_journal_entry_view(row, include_lines=include_lines) if row is not None else None


async def get_journal_line_and_entry_by_line_id(
    db: AsyncSession,
    line_id: UUID,
) -> tuple[JournalLineView, JournalEntryView] | None:
    """Return ``(JournalLineView, JournalEntryView)`` for ``line_id`` without user filtering."""
    row = (
        await db.execute(
            select(JournalLine, JournalEntry)
            .join(JournalEntry, JournalLine.journal_entry_id == JournalEntry.id)
            .where(JournalLine.id == line_id)
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    line, entry = row
    return _to_journal_line_view(line), _to_journal_entry_view(entry, include_lines=False)


async def list_journal_entries_by_source_id(
    db: AsyncSession,
    *,
    user_id: UUID,
    source_id: UUID,
    include_lines: bool = False,
) -> list[JournalEntryView]:
    """Return owned journal entries matching ``source_id``."""
    stmt = select(JournalEntry).where(JournalEntry.user_id == user_id, JournalEntry.source_id == source_id)
    if include_lines:
        stmt = stmt.options(selectinload(JournalEntry.lines))
    rows = (await db.execute(stmt)).scalars().all()
    return [_to_journal_entry_view(row, include_lines=include_lines) for row in rows]


async def list_non_void_source_ids(
    db: AsyncSession,
    *,
    user_id: UUID,
    source_ids: Sequence[UUID],
) -> list[UUID]:
    """Return non-VOID journal entry source IDs present among ``source_ids``."""
    if not source_ids:
        return []
    rows = (
        (
            await db.execute(
                select(JournalEntry.source_id).where(
                    JournalEntry.user_id == user_id,
                    JournalEntry.source_id.in_(source_ids),
                    JournalEntry.status != JournalEntryStatus.VOID,
                )
            )
        )
        .scalars()
        .all()
    )
    return [sid for sid in rows if sid is not None]


async def has_posted_entries_for_source_ids_query(
    db: AsyncSession,
    *,
    user_id: UUID,
    source_types: Sequence[JournalEntrySourceType],
    source_ids_query: Select[tuple[UUID]],
) -> bool:
    """Return True when any POSTED/RECONCILED journal entry references ``source_ids_query``."""
    found = (
        await db.execute(
            select(JournalEntry.id)
            .where(
                JournalEntry.user_id == user_id,
                JournalEntry.source_type.in_(source_types),
                JournalEntry.source_id.in_(source_ids_query),
                JournalEntry.status.in_((JournalEntryStatus.POSTED, JournalEntryStatus.RECONCILED)),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return found is not None


async def list_non_void_anchored_source_ids(
    db: AsyncSession,
    *,
    user_id: UUID,
    target_kind: str,
    target_ids: Sequence[str],
) -> list[UUID]:
    """Return non-VOID ``source_id`` values anchored to ``(target_kind, target_ids)``."""
    if not target_ids:
        return []
    rows = (
        (
            await db.execute(
                current_anchored_journal_entries(
                    user_id=user_id,
                    target_kind=target_kind,
                    target_ids=set(target_ids),
                ).where(JournalEntry.status != JournalEntryStatus.VOID)
            )
        )
        .scalars()
        .all()
    )
    return [entry.source_id for entry in rows if entry.source_id is not None]


async def list_legacy_unproven_statement_source_ids(
    db: AsyncSession,
    *,
    user_id: UUID,
    source_types: Sequence[JournalEntrySourceType],
    source_ids: Sequence[UUID],
) -> list[UUID]:
    """Return non-VOID ``LEGACY_UNPROVEN`` statement entry source IDs."""
    if not source_ids:
        return []
    rows = (
        (
            await db.execute(
                select(JournalEntry.source_id).where(
                    JournalEntry.user_id == user_id,
                    JournalEntry.source_type.in_(source_types),
                    JournalEntry.source_id.in_(list(source_ids)),
                    JournalEntry.decision_authority_state == JournalEntryAuthorityState.LEGACY_UNPROVEN,
                    JournalEntry.status != JournalEntryStatus.VOID,
                )
            )
        )
        .scalars()
        .all()
    )
    return [sid for sid in rows if sid is not None]


async def list_active_statement_journal_entry_ids(
    db: AsyncSession,
    *,
    user_id: UUID,
    source_ids: Sequence[UUID],
    source_types: Sequence[JournalEntrySourceType],
) -> list[UUID]:
    """Return IDs of active non-reversal entries linked to ``source_ids`` ordered by date and ID."""
    if not source_ids:
        return []
    rows = (
        (
            await db.execute(
                select(JournalEntry.id)
                .where(
                    JournalEntry.user_id == user_id,
                    JournalEntry.source_id.in_(source_ids),
                    JournalEntry.source_type.in_(source_types),
                    JournalEntry.status.in_([JournalEntryStatus.POSTED, JournalEntryStatus.RECONCILED]),
                    ~JournalEntry.memo.startswith("VOID: "),
                )
                .order_by(JournalEntry.entry_date, JournalEntry.id)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


async def list_active_gap_plug_lines_for_account(
    db: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    event_type: str,
) -> list[JournalLineEntryPairView]:
    """Return active SYSTEM gap-plug entry/line pairs targeting ``account_id``."""
    rows = (
        await db.execute(
            select(JournalEntry, JournalLine)
            .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
            .where(
                JournalEntry.user_id == user_id,
                JournalEntry.source_type == JournalEntrySourceType.SYSTEM,
                JournalEntry.status.in_([JournalEntryStatus.POSTED, JournalEntryStatus.RECONCILED]),
                ~JournalEntry.memo.startswith("VOID: "),
                JournalLine.account_id == account_id,
                JournalLine.event_type == event_type,
            )
            .order_by(JournalEntry.entry_date, JournalEntry.id)
        )
    ).all()
    return [
        JournalLineEntryPairView(
            entry=_to_journal_entry_view(entry, include_lines=False),
            line=_to_journal_line_view(line),
        )
        for entry, line in rows
    ]


async def list_active_account_movement_lines_between(
    db: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    after_date: date,
    before_date: date,
) -> list[JournalLineEntryPairView]:
    """Return active non-voided entry/line pairs for ``account_id`` strictly between dates."""
    rows = (
        await db.execute(
            select(JournalEntry, JournalLine)
            .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
            .where(
                JournalEntry.user_id == user_id,
                active_journal_entry_filter(JournalEntry),
                JournalLine.account_id == account_id,
                JournalEntry.entry_date > after_date,
                JournalEntry.entry_date < before_date,
            )
        )
    ).all()
    return [
        JournalLineEntryPairView(
            entry=_to_journal_entry_view(entry, include_lines=False),
            line=_to_journal_line_view(line),
        )
        for entry, line in rows
    ]


async def latest_income_expense_entry_date_before(
    db: AsyncSession,
    *,
    user_id: UUID,
    before_date: date,
) -> date | None:
    """Return latest active income/expense journal entry date strictly before ``before_date``."""
    stmt = (
        select(func.max(JournalEntry.entry_date))
        .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
        .join(Account, JournalLine.account_id == Account.id)
        .where(
            JournalEntry.user_id == user_id,
            Account.user_id == user_id,
            Account.type.in_((AccountType.INCOME, AccountType.EXPENSE)),
            active_journal_entry_filter(JournalEntry),
            JournalEntry.entry_date < before_date,
        )
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def list_dividend_income_lines(
    db: AsyncSession,
    *,
    user_id: UUID,
    start_date: date,
    end_date: date,
) -> list[DividendJournalLineView]:
    """Return active dividend-named income journal lines within ``[start_date, end_date]``."""
    rows = (
        await db.execute(
            select(JournalLine, Account, JournalEntry.entry_date)
            .join(JournalEntry, JournalLine.journal_entry_id == JournalEntry.id)
            .join(Account, JournalLine.account_id == Account.id)
            .where(
                JournalEntry.user_id == user_id,
                Account.user_id == user_id,
                active_journal_entry_filter(JournalEntry),
                Account.type == AccountType.INCOME,
                func.lower(Account.name).like("%dividend%"),
                JournalEntry.entry_date >= start_date,
                JournalEntry.entry_date <= end_date,
            )
        )
    ).all()
    return [
        DividendJournalLineView(
            line_currency=line.currency,
            account_currency=account.currency,
            amount=line.amount,
            direction=line.direction,
            entry_date=entry_date,
        )
        for line, account, entry_date in rows
    ]


__all__ = [
    "account_name_scalar_subquery",
    "active_asset_account_ids_subquery",
    "cash_custody_account_ids_subquery",
    "find_account_id_by_name",
    "get_account_by_id",
    "get_journal_entry_by_id",
    "get_journal_line_and_entry_by_line_id",
    "get_owned_account_or_none",
    "get_owned_journal_entry_view",
    "has_posted_entries_for_source_ids_query",
    "latest_income_expense_entry_date_before",
    "list_account_names_by_ids",
    "list_accounts_by_ids",
    "list_active_account_movement_lines_between",
    "list_active_custody_accounts",
    "list_active_gap_plug_lines_for_account",
    "list_active_statement_journal_entry_ids",
    "list_custody_accounts",
    "list_dividend_income_lines",
    "list_journal_entries_by_source_id",
    "list_legacy_unproven_statement_source_ids",
    "list_non_void_anchored_source_ids",
    "list_non_void_source_ids",
    "owned_account_ids_subquery",
    "posted_journal_entry_ids_subquery",
]
