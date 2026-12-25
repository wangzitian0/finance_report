"""Typed SQL read/lock ports for ``ledger`` ORM models."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import ScalarSelect, Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.audit import STATEMENT_SOURCE_TYPES, JournalEntrySourceType
from src.ledger.base.read_models import (
    AccountLike,
    AccountView,
    DividendJournalLineView,
    JournalEntryView,
    JournalLineEntryPairView,
    JournalLineView,
)
from src.ledger.base.vocabulary import (
    NAMED_BY_TAG,
    NON_CASH_ASSET_CODES,
    TO_CONFIRM_TAG,
    AccountType,
    JournalEntryAuthorityState,
    JournalEntryStatus,
)
from src.ledger.extension.anchored_posting import current_anchored_journal_entries
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine, active_journal_entry_filter, not_void_reversal_filter
from src.ledger.orm.opening_position import OpeningPositionRecord
from src.platform import get_owned_or_raise


def _to_account_view(row: Account) -> AccountView:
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
        nature=getattr(row, "nature", None),
    )


def _wrap_account_like(row: AccountLike) -> AccountLike:
    if not isinstance(row, Account):
        return row
    return _to_account_view(row)


def _to_journal_line_view(row: JournalLine, *, include_account: bool = False) -> JournalLineView:
    account_obj = getattr(row, "account", None) if include_account else None
    account_view = _to_account_view(account_obj) if isinstance(account_obj, Account) else None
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
        account=account_view,
    )


def _to_journal_entry_view(
    row: JournalEntry,
    *,
    include_lines: bool = False,
    include_line_accounts: bool = False,
) -> JournalEntryView:
    raw_lines = getattr(row, "lines", ()) if include_lines else ()
    lines = tuple(_to_journal_line_view(line, include_account=include_line_accounts) for line in (raw_lines or ()))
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
        decision_authority_state=getattr(row, "decision_authority_state", JournalEntryAuthorityState.LEGACY_UNPROVEN),
        decision_anchor_id=getattr(row, "decision_anchor_id", None),
    )


def cash_custody_account_ids_subquery(user_id: UUID) -> Select[tuple[UUID]]:
    """Return selectable active non-system asset account IDs excluding non-cash investment codes."""
    return select(Account.id).where(
        Account.user_id == user_id,
        Account.type == AccountType.ASSET,
        Account.is_system.is_(False),
        Account.is_active.is_(True),
        or_(Account.code.is_(None), ~func.upper(func.trim(Account.code)).in_(NON_CASH_ASSET_CODES)),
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
    return _wrap_account_like(row) if row is not None else None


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
    return _wrap_account_like(row) if row is not None else None


async def get_owned_account_or_raise(
    db: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
) -> AccountView:
    """Return an owned account snapshot or raise the standard 404 error."""
    row = await get_owned_or_raise(db, Account, account_id, user_id, name="Account")
    return _to_account_view(row)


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
    include_system: bool = True,
) -> list[AccountView]:
    """Return active asset/liability accounts ordered by name up to ``limit``.

    ``include_system=False`` leaves out the accounts that only the system keeps, such as Processing.
    """
    conditions = [
        Account.user_id == user_id,
        Account.is_active.is_(True),
        Account.type.in_((AccountType.ASSET, AccountType.LIABILITY)),
    ]
    if not include_system:
        conditions.append(Account.is_system.is_(False))
    stmt = select(Account).where(*conditions).order_by(Account.name, Account.currency, Account.id).limit(limit)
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
    for_key_share: bool = False,
) -> dict[UUID, AccountView]:
    """Return ``account_id -> AccountView`` mapping for owned accounts in ``account_ids``."""
    if not account_ids:
        return {}
    stmt = select(Account).where(
        Account.user_id == user_id,
        Account.id.in_(account_ids),
    )
    if for_key_share:
        stmt = stmt.order_by(Account.id).with_for_update(key_share=True)
    rows = (await db.execute(stmt)).scalars().all()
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


@dataclass(frozen=True, slots=True)
class VoidedAnswer:
    """What a person named in the last entry of a statement row, which is void now."""

    entry_id: UUID
    booked_at: datetime
    #: Account, its type, amount, category.
    legs: tuple[tuple[UUID, AccountType, Decimal, str | None], ...]


async def voided_answers_of_a_person(
    db: AsyncSession, *, user_id: UUID, source_ids: Collection[UUID]
) -> dict[UUID, VoidedAnswer]:
    """By statement row, for the rows that have no entry now and whose last one a person had named."""
    if not source_ids:
        return {}
    last: dict[UUID, JournalEntry] = {}
    entries = await db.scalars(
        select(JournalEntry)
        .options(selectinload(JournalEntry.lines).selectinload(JournalLine.account))
        .where(
            JournalEntry.user_id == user_id,
            JournalEntry.source_id.in_(source_ids),
            JournalEntry.source_type.in_(STATEMENT_SOURCE_TYPES),
        )
        .order_by(JournalEntry.created_at, JournalEntry.id)
    )
    live: set[UUID] = set()
    for entry in entries:
        if entry.source_id is None:
            continue
        last[entry.source_id] = entry
        if entry.status is not JournalEntryStatus.VOID:
            live.add(entry.source_id)
    answers = {}
    for row, entry in last.items():
        named = [
            (line.account_id, line.account.type, line.amount, (line.tags or {}).get("economic_category"))
            for line in entry.lines
            if line.event_type == "bank_txn" and NAMED_BY_TAG in (line.tags or {})
        ]
        if named and row not in live:
            answers[row] = VoidedAnswer(entry.id, entry.created_at, tuple(named))
    return answers


@dataclass(frozen=True, slots=True)
class RowToConfirm:
    """A statement row that is in the books with a category that nobody is sure of."""

    row_id: UUID
    description: str
    amount: Decimal
    currency: str


async def rows_to_confirm(
    db: AsyncSession, user_id: UUID, *, as_of_date: date | None = None, row_ids: Collection[UUID] | None = None
) -> list[RowToConfirm]:
    """The largest first. A correction posts a new entry without the mark, so the row leaves this list by itself."""
    stmt = (
        select(JournalEntry.source_id, JournalEntry.memo, JournalLine.amount, JournalLine.currency)
        .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
        .where(
            JournalEntry.user_id == user_id,
            JournalEntry.source_id.is_not(None),
            active_journal_entry_filter(JournalEntry),
            JournalLine.tags[TO_CONFIRM_TAG].astext == "true",
        )
        .order_by(JournalLine.amount.desc(), JournalEntry.entry_date, JournalEntry.id)
    )
    if as_of_date is not None:
        stmt = stmt.where(JournalEntry.entry_date <= as_of_date)
    if row_ids is not None:
        stmt = stmt.where(JournalEntry.source_id.in_(row_ids))
    return [RowToConfirm(*row) for row in await db.execute(stmt)]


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


# The reasons that the system writes when it replaces its own opening or gap adjustment entries. A void
# with any other reason is a removal by a person, and no approval derives that entry again.
OPENING_SUPERSEDED_VOID_REASON = "Superseded by earlier statement opening balance"
CHAIN_SUPERSEDED_VOID_REASON = "Superseded by statement chain reconciliation"
CHAIN_RETIRED_VOID_REASON = "All statements for account retired or rejected"
_SYSTEM_VOID_REASONS = (OPENING_SUPERSEDED_VOID_REASON, CHAIN_SUPERSEDED_VOID_REASON, CHAIN_RETIRED_VOID_REASON)


async def list_gap_plug_lines_voided_by_a_person(
    db: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    event_type: str,
) -> list[JournalLineEntryPairView]:
    """Return the gap-plug entry/line pairs on ``account_id`` that a person voided."""
    rows = (
        await db.execute(
            select(JournalEntry, JournalLine)
            .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
            .where(
                JournalEntry.user_id == user_id,
                JournalEntry.source_type == JournalEntrySourceType.SYSTEM,
                JournalEntry.status == JournalEntryStatus.VOID,
                func.coalesce(JournalEntry.void_reason, "").notin_(_SYSTEM_VOID_REASONS),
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


async def opening_balance_voided_by_a_person(
    db: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    effective_date: date,
    amount: Decimal,
    currency: str,
) -> bool:
    """The last opening entry with this account, date, amount and currency was voided by a person.

    The latest record decides: a user who set the same opening again after voiding it has it back.
    """
    latest = (
        await db.execute(
            select(JournalEntry.status, JournalEntry.void_reason)
            .join(OpeningPositionRecord, OpeningPositionRecord.journal_entry_id == JournalEntry.id)
            .where(
                OpeningPositionRecord.user_id == user_id,
                OpeningPositionRecord.account_id == account_id,
                OpeningPositionRecord.effective_date == effective_date,
                OpeningPositionRecord.amount == amount,
                OpeningPositionRecord.currency == currency,
            )
            .order_by(OpeningPositionRecord.version.desc())
            .limit(1)
        )
    ).first()
    return (
        latest is not None
        and latest.status == JournalEntryStatus.VOID
        and (latest.void_reason or "") not in _SYSTEM_VOID_REASONS
    )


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


async def list_owned_journal_entries_by_ids(
    db: AsyncSession,
    *,
    user_id: UUID,
    entry_ids: Collection[UUID],
    include_lines: bool = False,
) -> list[JournalEntryView]:
    """Return owned journal entry snapshots matching ``entry_ids``."""
    if not entry_ids:
        return []
    stmt = select(JournalEntry).where(
        JournalEntry.id.in_(entry_ids),
        JournalEntry.user_id == user_id,
    )
    if include_lines:
        stmt = stmt.options(selectinload(JournalEntry.lines))
    rows = (await db.execute(stmt)).scalars().all()
    return [_to_journal_entry_view(row, include_lines=include_lines) for row in rows]


async def list_journal_entry_owners_by_ids(
    db: AsyncSession,
    *,
    entry_ids: Collection[UUID],
) -> list[tuple[UUID, UUID]]:
    """Return ``(entry_id, user_id)`` pairs for ``entry_ids``."""
    if not entry_ids:
        return []
    rows = (await db.execute(select(JournalEntry.id, JournalEntry.user_id).where(JournalEntry.id.in_(entry_ids)))).all()
    return [(eid, e_uid) for eid, e_uid in rows]


async def list_non_void_entry_ids_for_transaction(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
) -> list[UUID]:
    """Return non-VOID entry IDs linked to ``transaction_id`` via decision anchor or source_id."""
    anchored_stmt = current_anchored_journal_entries(
        user_id=user_id,
        target_kind="journal_command",
        target_id=f"statement-transaction:{transaction_id}",
    ).where(JournalEntry.status != JournalEntryStatus.VOID)
    source_stmt = (
        select(JournalEntry)
        .where(JournalEntry.user_id == user_id)
        .where(JournalEntry.source_id == transaction_id)
        .where(JournalEntry.status != JournalEntryStatus.VOID)
    )
    ordered_ids: list[UUID] = []
    seen: set[UUID] = set()
    for stmt in (anchored_stmt, source_stmt):
        for entry in (await db.execute(stmt)).scalars().all():
            if entry.id not in seen:
                seen.add(entry.id)
                ordered_ids.append(entry.id)
    return ordered_ids


def posted_statement_source_ids_subquery(
    user_id: UUID,
    *,
    source_types: Sequence[JournalEntrySourceType],
) -> Select[tuple[UUID | None]]:
    """Select statement transaction IDs that already have a live statement-posted journal entry."""
    return (
        current_anchored_journal_entries(
            user_id=user_id,
            target_kind="journal_command",
            target_id=func.concat("statement-transaction:", JournalEntry.source_id),
        )
        .with_only_columns(JournalEntry.source_id)
        .where(JournalEntry.source_type.in_(source_types))
        .where(JournalEntry.status != JournalEntryStatus.VOID)
    )


async def list_journal_match_candidates(
    db: AsyncSession,
    *,
    user_id: UUID,
    start_date: date,
    end_date: date,
    matched_entry_ids_query: Select[tuple[UUID]],
    source_types: Sequence[JournalEntrySourceType] | None = None,
) -> list[JournalEntryView]:
    """Return the entry views that a statement row can match, with lines and line accounts.

    Void entries, void reversals, settlements and what those took back are never candidates. A reconciled entry stays
    a candidate while a journal match holds it, because a match takes one account side of the entry and the other
    sides are open. ``source_types`` keeps only entries from those sources; None keeps every source.
    """
    from src.ledger.extension.processing import is_money_of_a_row_filter

    query = (
        select(JournalEntry)
        .where(JournalEntry.user_id == user_id)
        .where(JournalEntry.entry_date.between(start_date, end_date))
        .where(JournalEntry.status != JournalEntryStatus.VOID)
        .where(not_void_reversal_filter(JournalEntry))
        .where(is_money_of_a_row_filter(user_id))
        .where(
            or_(
                JournalEntry.status != JournalEntryStatus.RECONCILED,
                JournalEntry.id.in_(matched_entry_ids_query),
            )
        )
        .options(selectinload(JournalEntry.lines).selectinload(JournalLine.account))
    )
    if source_types is not None:
        query = query.where(JournalEntry.source_type.in_(source_types))
    rows = (await db.execute(query)).scalars().all()
    return [_to_journal_entry_view(row, include_lines=True, include_line_accounts=True) for row in rows]


async def list_anchored_non_void_entries_for_transactions(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction_ids: Collection[UUID],
    for_update: bool = False,
    include_lines_with_account: bool = False,
) -> list[JournalEntryView]:
    """Return anchored non-VOID journal entry views targeting ``transaction_ids``."""
    if not transaction_ids:
        return []
    stmt = (
        current_anchored_journal_entries(
            user_id=user_id,
            target_kind="journal_command",
            target_ids=[f"statement-transaction:{tid}" for tid in transaction_ids],
        )
        .where(JournalEntry.status != JournalEntryStatus.VOID)
        .order_by(JournalEntry.created_at, JournalEntry.id)
    )
    if include_lines_with_account:
        stmt = stmt.options(selectinload(JournalEntry.lines).selectinload(JournalLine.account))
    if for_update:
        stmt = stmt.with_for_update(of=JournalEntry)
    rows = (await db.execute(stmt)).scalars().all()
    return [
        _to_journal_entry_view(
            row,
            include_lines=include_lines_with_account,
            include_line_accounts=include_lines_with_account,
        )
        for row in rows
    ]


async def list_anchored_entries_by_ids(
    db: AsyncSession,
    *,
    user_id: UUID,
    entry_ids: Collection[UUID],
    include_lines_with_account: bool = False,
) -> list[JournalEntryView]:
    """Return anchored journal entry views for ``entry_ids``."""
    if not entry_ids:
        return []
    stmt = current_anchored_journal_entries(user_id=user_id).where(JournalEntry.id.in_(entry_ids))
    if include_lines_with_account:
        stmt = stmt.options(selectinload(JournalEntry.lines).selectinload(JournalLine.account))
    rows = (await db.execute(stmt)).scalars().all()
    return [
        _to_journal_entry_view(
            row,
            include_lines=include_lines_with_account,
            include_line_accounts=include_lines_with_account,
        )
        for row in rows
    ]


async def list_non_void_processing_entry_ids(
    db: AsyncSession,
    *,
    user_id: UUID,
    source_id: UUID,
    processing_account_id: UUID,
) -> list[UUID]:
    """Return non-VOID entry IDs with a line touching ``processing_account_id`` for ``source_id``."""
    rows = (
        (
            await db.execute(
                select(JournalEntry.id)
                .join(JournalLine, JournalEntry.id == JournalLine.journal_entry_id)
                .where(JournalEntry.user_id == user_id)
                .where(JournalEntry.source_id == source_id)
                .where(JournalEntry.status != JournalEntryStatus.VOID)
                .where(JournalLine.account_id == processing_account_id)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


async def lock_anchored_non_void_entry_for_transaction(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
) -> JournalEntryView | None:
    """Lock and return the current anchored non-VOID journal entry view for ``transaction_id``."""
    row = (
        await db.execute(
            current_anchored_journal_entries(
                user_id=user_id,
                target_kind="journal_command",
                target_id=f"statement-transaction:{transaction_id}",
            )
            .where(JournalEntry.status != JournalEntryStatus.VOID)
            .limit(1)
            .with_for_update()
        )
    ).scalar_one_or_none()
    return _to_journal_entry_view(row, include_lines=False) if row is not None else None


async def lock_legacy_unproven_source_entry(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
    source_types: Sequence[JournalEntrySourceType],
) -> JournalEntryView | None:
    """Lock and return the legacy unproven non-VOID statement entry view for ``transaction_id``."""
    row = (
        await db.execute(
            select(JournalEntry)
            .where(JournalEntry.user_id == user_id)
            .where(JournalEntry.source_type.in_(source_types))
            .where(JournalEntry.source_id == transaction_id)
            .where(JournalEntry.decision_authority_state == JournalEntryAuthorityState.LEGACY_UNPROVEN)
            .where(JournalEntry.status != JournalEntryStatus.VOID)
            .limit(1)
            .with_for_update()
        )
    ).scalar_one_or_none()
    return _to_journal_entry_view(row, include_lines=False) if row is not None else None


__all__ = [
    "CHAIN_RETIRED_VOID_REASON",
    "CHAIN_SUPERSEDED_VOID_REASON",
    "OPENING_SUPERSEDED_VOID_REASON",
    "list_gap_plug_lines_voided_by_a_person",
    "opening_balance_voided_by_a_person",
    "account_name_scalar_subquery",
    "active_asset_account_ids_subquery",
    "cash_custody_account_ids_subquery",
    "get_account_by_id",
    "get_journal_entry_by_id",
    "get_journal_line_and_entry_by_line_id",
    "get_owned_account_or_none",
    "get_owned_account_or_raise",
    "get_owned_journal_entry_view",
    "has_posted_entries_for_source_ids_query",
    "latest_income_expense_entry_date_before",
    "list_account_names_by_ids",
    "list_accounts_by_ids",
    "list_active_account_movement_lines_between",
    "list_active_custody_accounts",
    "list_active_gap_plug_lines_for_account",
    "list_active_statement_journal_entry_ids",
    "list_anchored_entries_by_ids",
    "list_anchored_non_void_entries_for_transactions",
    "list_custody_accounts",
    "list_dividend_income_lines",
    "list_journal_entries_by_source_id",
    "list_journal_entry_owners_by_ids",
    "list_legacy_unproven_statement_source_ids",
    "VoidedAnswer",
    "voided_answers_of_a_person",
    "list_non_void_anchored_source_ids",
    "list_non_void_entry_ids_for_transaction",
    "list_non_void_processing_entry_ids",
    "list_non_void_source_ids",
    "list_owned_journal_entries_by_ids",
    "list_journal_match_candidates",
    "lock_anchored_non_void_entry_for_transaction",
    "lock_legacy_unproven_source_entry",
    "owned_account_ids_subquery",
    "posted_journal_entry_ids_subquery",
    "posted_statement_source_ids_subquery",
]
