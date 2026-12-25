"""Keep the transfer settlements of a book equal to what ``settle_transfers`` derives from the whole book.

A settlement is an entry beside the entry of the row, which stays as it was posted. When the book changes, the
settlements that no longer follow from it are voided and the missing ones are posted. So a statement that is
rejected or removed leaves nothing to put back: the next derivation does it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from functools import partial
from typing import Any
from uuid import UUID

from sqlalchemy import and_, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.audit import STATEMENT_SOURCE_TYPES, JournalEntrySourceType
from src.audit.money import Currency
from src.ledger.base.memo import fit_journal_memo
from src.ledger.base.transfer_settlement import (
    MovedMoney,
    Periods,
    RepeatedRows,
    TransferOutcome,
    TransferSettlement,
    settle_transfers,
)
from src.ledger.base.vocabulary import AccountType, general_account_name
from src.ledger.extension import account_service
from src.ledger.extension.anchored_posting import SystemJournalCommandSpec, submit_system_journal_entries
from src.ledger.extension.processing import (
    DEBT_TRANSFER_SETTLEMENT_EVENT_TYPE,
    NAMED_BY_TAG,
    REPEATED_ROW_EVENT_TYPE,
    TAKEN_BACK_EVENT_TAG,
    TRANSFER_OPENING_EVENT_TYPE,
    TRANSFER_SETTLEMENT_EVENT_TYPE,
    find_processing_account,
    get_or_create_processing_account,
    settle_fx_transfer_pair,
    void_linked_fx_settlement_entries,
)
from src.ledger.extension.repository import void_journal_entry
from src.ledger.orm.account import Account
from src.ledger.orm.journal import (
    Direction,
    JournalEntry,
    JournalLine,
    active_journal_entry_filter,
    not_void_reversal_filter,
)
from src.observability import get_logger

logger = get_logger(__name__)

STALE_SETTLEMENT_VOID_REASON = "The statements in the books show another side of this transfer"

_REPEATED_ROW_TAG = "repeated_row_id"
_LEG_EVENT_TYPES = ("transfer_in", "transfer_out")
_SETTLEMENT_EVENT_TYPES = (
    TRANSFER_SETTLEMENT_EVENT_TYPE,
    DEBT_TRANSFER_SETTLEMENT_EVENT_TYPE,
    TRANSFER_OPENING_EVENT_TYPE,
    REPEATED_ROW_EVENT_TYPE,
)
_REVERSED = {Direction.DEBIT: Direction.CREDIT, Direction.CREDIT: Direction.DEBIT}
_MEMO = {
    TransferOutcome.OWN_TRANSFER: "Between own accounts",
    TransferOutcome.IN_OPENING_BALANCE: "Already in an opening balance",
    TransferOutcome.LEFT_THE_BOOKS: "No other side in the books",
    TransferOutcome.ALREADY_BOOKED: "On another statement too",
}


@dataclass(frozen=True, slots=True)
class LegEvidence:
    """What is known of some transfer legs, by the ids of their entries."""

    # Each leg that was matched with the other side, and the entry of that side.
    paired: Mapping[UUID, UUID] = field(default_factory=dict)
    # They name where their money went.
    named: Collection[UUID] = frozenset()
    # A person said that they are transfers.
    said_by_a_person: Collection[UUID] = frozenset()
    # The model was not sure that they are transfers.
    guessed: Collection[UUID] = frozenset()


@dataclass(frozen=True, slots=True)
class _Row:
    money: MovedMoney
    # The statement is the one of a card or a loan.
    is_of_a_debt: bool
    # The line on the other side of the statement's account.
    account_id: UUID
    direction: Direction
    amount: Decimal
    tags: Mapping[str, str]
    memo: str


@dataclass(slots=True)
class _RowEntry:
    """The entry of a statement row, with all of its lines."""

    entry_id: UUID
    row_id: UUID
    on: date
    memo: str
    booked_at: datetime
    lines: list[JournalLine] = field(default_factory=list)
    account_names: set[str] = field(default_factory=set)


async def _entries_of_rows(db: AsyncSession, user_id: UUID, row_ids: Collection[UUID]) -> list[_RowEntry]:
    found = await db.execute(
        select(JournalEntry, JournalLine, Account.name)
        .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
        .join(Account, Account.id == JournalLine.account_id)
        .where(
            JournalEntry.user_id == user_id,
            active_journal_entry_filter(JournalEntry),
            JournalEntry.source_type.in_((*STATEMENT_SOURCE_TYPES, JournalEntrySourceType.SYSTEM)),
            JournalEntry.source_id.in_(row_ids),
        )
        .order_by(JournalEntry.entry_date, JournalEntry.id, JournalLine.line_no, JournalLine.id)
    )
    entries: dict[UUID, _RowEntry] = {}
    for entry, line, account_name in found:
        kept = entries.setdefault(
            entry.id, _RowEntry(entry.id, entry.source_id, entry.entry_date, entry.memo, entry.created_at)
        )
        kept.lines.append(line)
        kept.account_names.add(account_name)
    return list(entries.values())


async def _entries_that_repeat(
    db: AsyncSession,
    user_id: UUID,
    groups: Collection[RepeatedRows],
    *,
    kept_apart: Collection[UUID],
    general_names: Collection[str],
    unnamed_categories: Collection[str],
    evidence_of_legs: Callable[[set[UUID]], Awaitable[LegEvidence]],
    covered_rows: Callable[[set[UUID]], Awaitable[Mapping[UUID, UUID]]],
    matched_rows: Callable[[set[UUID]], Awaitable[Collection[tuple[UUID, UUID]]]],
) -> dict[UUID, _RowEntry]:
    """The entries of the rows beyond the number of the events. The row whose entry says most about it stays.

    ``kept_apart`` are the rows of which a person said that they are events of their own: they say nothing about the
    events of the others. ``covered_rows`` answers for rows without an entry of their own: the entry that a person
    matched with the row, or the row itself when a person voided its entry. That event is settled, and no other
    statement books it. ``matched_rows`` answers with each of the entries and a row that it was matched with. An entry that is also another row, such as the receipt on the bill
    of a card, stays before any other: without it, the books lose that row too.
    """
    row_ids = {row_id for group in groups for row_id in group.row_ids}
    by_row: dict[UUID, list[_RowEntry]] = {}
    for entry in await _entries_of_rows(db, user_id, row_ids):
        by_row.setdefault(entry.row_id, []).append(entry)
    if not by_row:
        return {}
    covered = await covered_rows(row_ids - by_row.keys() - set(kept_apart))
    posted_from = {entry.entry_id: entry.row_id for entries in by_row.values() for entry in entries}
    legs = await evidence_of_legs(set(posted_from))
    is_also_another_row = {
        entry_id for entry_id, row_id in await matched_rows(set(posted_from)) if row_id != posted_from[entry_id]
    }

    paired = {row_id for row_id, entries in by_row.items() for entry in entries if entry.entry_id in legs.paired}

    called_a_transfer = {
        row_id: max(entry.booked_at.timestamp() for entry in entries)
        for row_id, entries in by_row.items()
        if any(entry.entry_id in legs.said_by_a_person for entry in entries)
    }

    def doubt(row_id: UUID, *, told_beside_a_pair: float | None) -> tuple[int, float]:
        """What a person said last counts. A person who calls a row a transfer speaks for its pair, if there is one:
        ``told_beside_a_pair`` is when."""
        entries = by_row[row_id]
        entry_ids = {entry.entry_id for entry in entries}
        if entry_ids & is_also_another_row:
            return -1, 0
        tags = [line.tags or {} for entry in entries for line in entry.lines]
        if any(NAMED_BY_TAG in of_line for of_line in tags):
            return 0, -max(entry.booked_at.timestamp() for entry in entries)
        if row_id in paired:
            return (1, 0) if told_beside_a_pair is None else (0, -told_beside_a_pair)
        if row_id in called_a_transfer and told_beside_a_pair is None:
            return 0, -called_a_transfer[row_id]
        is_unnamed = any(entry.account_names & set(general_names) for entry in entries) or any(
            of_line.get("economic_category") in unnamed_categories for of_line in tags
        )
        return (3 if is_unnamed or entry_ids & legs.guessed else 2), 0

    repeated: dict[UUID, _RowEntry] = {}
    for group in groups:
        booked = [row_id for row_id in group.row_ids if row_id in by_row and row_id not in kept_apart]
        own_entry_ids = {entry.entry_id for row_id in group.row_ids for entry in by_row.get(row_id, ())}
        elsewhere = {row_id: entry_id for row_id, entry_id in covered.items() if entry_id not in own_entry_ids}
        needed = max(0, group.events - group.events_covered(elsewhere))
        told = [called_a_transfer[row_id] for row_id in booked if row_id in called_a_transfer]
        has_a_pair = not paired.isdisjoint(booked)
        order = partial(doubt, told_beside_a_pair=max(told) if told and has_a_pair else None)
        for row_id in sorted(booked, key=order)[needed:]:
            repeated |= {entry.entry_id: entry for entry in by_row[row_id]}
    return repeated


def _moved(row: Any) -> Decimal:
    """What the account of the row gave to the other line, or got from it. A split entry has more such lines."""
    amount = row.amount if row.currency == row.own_currency else row.own_amount
    return amount if row.direction == Direction.CREDIT else -amount


async def _rows(
    db: AsyncSession,
    user_id: UUID,
    *,
    processing_id: UUID | None,
    base_currency: str,
    statement_account_ids: Collection[UUID],
    unnamed_categories: Collection[str],
    parted: Collection[UUID],
    taken_back: Collection[UUID],
    rows_that_came_in: Callable[[set[UUID]], Awaitable[set[UUID]]],
    evidence_of_legs: Callable[[set[UUID]], Awaitable[LegEvidence]],
) -> dict[UUID, _Row]:
    own, line, own_account = aliased(JournalLine), aliased(JournalLine), aliased(Account)
    general = [general_account_name(kind, base_currency) for kind in (AccountType.INCOME, AccountType.EXPENSE)]
    is_leg = (
        and_(line.account_id == processing_id, line.event_type.in_(_LEG_EVENT_TYPES))
        if processing_id is not None
        else false()
    )
    is_unnamed = and_(
        or_(line.tags["economic_category"].astext.in_(unnamed_categories), Account.name.in_(general)),
        line.tags[NAMED_BY_TAG].astext.is_(None),
    )
    names_own_account = and_(
        own.account_id.in_(statement_account_ids),
        line.account_id.in_(statement_account_ids),
        JournalEntry.source_type.in_(STATEMENT_SOURCE_TYPES),
    )
    # A row in another currency has no one amount in the base currency: matching by exchange rate decides it.
    is_in_base = and_(line.event_type == "bank_txn", line.currency == base_currency, own.currency == base_currency)
    found = (
        await db.execute(
            select(
                JournalEntry.id,
                JournalEntry.entry_date,
                JournalEntry.memo,
                JournalEntry.source_id,
                own.account_id.label("own_account_id"),
                own.amount.label("own_amount"),
                own.currency.label("own_currency"),
                own_account.type.label("own_account_type"),
                line.account_id,
                line.direction,
                line.amount,
                line.currency,
                line.tags,
                names_own_account.label("names_own_account"),
            )
            .join(line, line.journal_entry_id == JournalEntry.id)
            .join(Account, Account.id == line.account_id)
            .join(own, and_(own.journal_entry_id == JournalEntry.id, own.id != line.id))
            .join(own_account, own_account.id == own.account_id)
            .where(
                JournalEntry.user_id == user_id,
                active_journal_entry_filter(JournalEntry),
                or_(
                    is_leg,
                    and_(is_in_base, or_(is_unnamed, names_own_account)),
                ),
            )
        )
    ).all()
    # An entry between two own accounts is found from both ends. Its row says which end is its own account.
    ends = {row.source_id for row in found if row.names_own_account}
    came_in = await rows_that_came_in(ends) if ends else set()
    found = [
        row
        for row in found
        if not row.names_own_account or (row.direction == Direction.CREDIT) == (row.source_id in came_in)
    ]
    leg_ids = {row.id for row in found if row.account_id == processing_id}
    legs = await evidence_of_legs(leg_ids) if leg_ids else LegEvidence()
    # A leg waits for its other side again when the books took that one back.
    left_out = {leg_id for leg_id, other_id in legs.paired.items() if other_id not in taken_back}
    left_out |= {*parted, *taken_back}
    lines_of_entry = Counter(row.id for row in found)
    return {
        row.id: _Row(
            money=MovedMoney(
                entry_id=row.id,
                account_id=row.own_account_id,
                on=row.entry_date,
                amount=_moved(row),
                currency=row.own_currency,
                is_leg=row.account_id == processing_id,
                in_transit=row.amount,
                is_named=row.id in legs.named,
                is_guess=row.id in legs.guessed,
                other_account_id=row.account_id if row.names_own_account else None,
            ),
            is_of_a_debt=row.own_account_type == AccountType.LIABILITY,
            account_id=row.account_id,
            direction=row.direction,
            amount=row.amount,
            tags=row.tags or {},
            memo=row.memo,
        )
        for row in found
        # A settlement names an entry, so an entry with two open lines stays as it is.
        if lines_of_entry[row.id] == 1 and row.id not in left_out
    }


@dataclass(slots=True)
class _Booked:
    entry_id: UUID
    account_ids: set[UUID]


@dataclass(frozen=True, slots=True)
class _Refused:
    """What a person refused by voiding settlements, and the accounts of it."""

    # The entries that they parted from their other side, and those that wait for it.
    parted: set[UUID] = field(default_factory=set)
    waiting: set[UUID] = field(default_factory=set)
    # The rows that are events of their own, whatever entry they get later.
    kept_apart: set[UUID] = field(default_factory=set)
    account_ids: set[UUID] = field(default_factory=set)


async def _booked_settlements(db: AsyncSession, user_id: UUID) -> tuple[dict[TransferSettlement, _Booked], _Refused]:
    """The live settlements, and what a person refused by voiding one."""
    found = await db.execute(
        select(
            JournalEntry.id,
            JournalEntry.entry_date,
            JournalEntry.void_reason,
            JournalLine.tags,
            JournalLine.account_id,
        )
        .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
        .where(
            JournalEntry.user_id == user_id,
            not_void_reversal_filter(JournalEntry),
            JournalLine.event_type.in_(_SETTLEMENT_EVENT_TYPES),
            JournalEntry.void_reason.is_distinct_from(STALE_SETTLEMENT_VOID_REASON),
        )
    )
    live: dict[TransferSettlement, _Booked] = {}
    refused = _Refused()
    for entry_id, on, void_reason, tags, account_id in found:
        settlement = _from_tags(tags, on)
        if void_reason is None:
            live.setdefault(settlement, _Booked(entry_id, set())).account_ids.add(account_id)
            continue
        refused.account_ids.add(account_id)
        if settlement.outcome is TransferOutcome.ALREADY_BOOKED:
            refused.kept_apart.add(UUID(tags[_REPEATED_ROW_TAG]))
        else:
            (refused.waiting if settlement.other_entry_id is None else refused.parted).add(settlement.entry_id)
    return live, refused


def _tags(settlement: TransferSettlement) -> dict[str, str]:
    tags = {"settled_entry_id": str(settlement.entry_id), "outcome": settlement.outcome.value}
    return tags | ({"other_entry_id": str(settlement.other_entry_id)} if settlement.other_entry_id else {})


def _from_tags(tags: Mapping[str, str], on: date) -> TransferSettlement:
    other = tags.get("other_entry_id")
    return TransferSettlement(
        UUID(tags["settled_entry_id"]), TransferOutcome(tags["outcome"]), on, UUID(other) if other else None
    )


def _take_back(entry: _RowEntry) -> SystemJournalCommandSpec:
    """Undo every line of the entry on its own day."""
    settlement = _repeated(entry)
    return SystemJournalCommandSpec(
        entry_date=entry.on,
        memo=fit_journal_memo(f"{_MEMO[settlement.outcome]}: {entry.memo}"),
        lines_data=[
            {
                "account_id": line.account_id,
                "direction": _REVERSED[line.direction],
                "amount": line.amount,
                "currency": line.currency,
                "fx_rate": line.fx_rate,
                "event_type": REPEATED_ROW_EVENT_TYPE,
                "tags": {
                    **(line.tags or {}),
                    **_tags(settlement),
                    _REPEATED_ROW_TAG: str(entry.row_id),
                    **({TAKEN_BACK_EVENT_TAG: line.event_type} if line.event_type else {}),
                },
            }
            for line in entry.lines
        ],
        operation="repeated-statement-row",
    )


def _repeated(entry: _RowEntry) -> TransferSettlement:
    return TransferSettlement(entry.entry_id, TransferOutcome.ALREADY_BOOKED, entry.on)


async def _command(
    db: AsyncSession, user_id: UUID, settlement: TransferSettlement, row: _Row, processing_id: UUID, base: str
) -> SystemJournalCommandSpec:
    """Undo the line on the other side, and book its amount where the whole book shows that it belongs."""
    event_type, new_tags = TRANSFER_SETTLEMENT_EVENT_TYPE, {}
    if settlement.outcome is TransferOutcome.OWN_TRANSFER:
        account_id = processing_id
        if row.is_of_a_debt:
            event_type = DEBT_TRANSFER_SETTLEMENT_EVENT_TYPE
    elif settlement.outcome is TransferOutcome.IN_OPENING_BALANCE:
        event_type = TRANSFER_OPENING_EVENT_TYPE
        account_id = (await account_service.get_or_create_opening_balance_equity_account(db, user_id, base)).id
    else:
        account_type = AccountType.EXPENSE if row.money.amount < 0 else AccountType.INCOME
        account = await account_service.get_or_create_default_account(
            db, user_id=user_id, account_type=account_type, currency=base, nature=None
        )
        account_id, new_tags = account.id, {"economic_category": "UNCLASSIFIED"}

    def moved(to: UUID, direction: Direction, tags: Mapping[str, str]) -> dict[str, Any]:
        return {
            "account_id": to,
            "direction": direction,
            "amount": row.amount,
            "currency": base,
            "event_type": event_type,
            "tags": {**tags, **_tags(settlement)},
        }

    return SystemJournalCommandSpec(
        entry_date=settlement.on,
        memo=fit_journal_memo(f"{_MEMO[settlement.outcome]}: {row.memo}"),
        lines_data=[
            moved(row.account_id, _REVERSED[row.direction], row.tags),
            moved(account_id, row.direction, new_tags),
        ],
        operation="transfer-settlement",
    )


async def _settle_exchanges(
    db: AsyncSession,
    user_id: UUID,
    *,
    taken_back: Collection[UUID],
    returned: set[UUID],
    evidence_of_legs: Callable[[set[UUID]], Awaitable[LegEvidence]],
    base_currency: str,
) -> None:
    """Two matched legs in two currencies book the difference of their values, while both of them stand."""
    await void_linked_fx_settlement_entries(
        db,
        user_id=user_id,
        voided_entry_ids=list(taken_back),
        reason=STALE_SETTLEMENT_VOID_REASON,
        base_currency=base_currency,
    )
    pairs = (await evidence_of_legs(returned)).paired if returned else {}
    for leg_id, other_id in pairs.items():
        if other_id in taken_back:
            continue
        for sent, received in ((leg_id, other_id), (other_id, leg_id)):
            # It does nothing for a pair the wrong way round, or one that is settled.
            await settle_fx_transfer_pair(
                db, user_id=user_id, out_entry_id=sent, in_entry_id=received, base_currency=base_currency
            )


async def settle_open_transfers(
    db: AsyncSession,
    user_id: UUID,
    *,
    base_currency: str,
    periods_by_account: Mapping[UUID, Periods],
    unnamed_categories: Collection[str],
    rows_that_came_in: Callable[[set[UUID]], Awaitable[set[UUID]]],
    evidence_of_legs: Callable[[set[UUID]], Awaitable[LegEvidence]],
    repeated_rows: Collection[RepeatedRows],
    covered_rows: Callable[[set[UUID]], Awaitable[Mapping[UUID, UUID]]],
    matched_rows: Callable[[set[UUID]], Awaitable[Collection[tuple[UUID, UUID]]]],
) -> set[UUID]:
    """Post and void settlements until they are what the whole book gives.

    It returns the accounts whose balance this changed, or that a person changed by voiding a settlement.

    ``rows_that_came_in`` answers which of the given statement rows brought money into their account. The caller lets
    one derivation run at a time for a user, because two at once would each post what the other one posts.
    """
    await db.flush()
    processing = await find_processing_account(db, user_id)
    # The transit account keeps the currency in which it was opened, also when the user reports in another one.
    base = Currency.of(processing.currency if processing is not None else base_currency).code
    booked, refused = await _booked_settlements(db, user_id)
    repeated = (
        await _entries_that_repeat(
            db,
            user_id,
            repeated_rows,
            kept_apart=refused.kept_apart,
            general_names=[general_account_name(kind, base) for kind in (AccountType.INCOME, AccountType.EXPENSE)],
            unnamed_categories=unnamed_categories,
            evidence_of_legs=evidence_of_legs,
            covered_rows=covered_rows,
            matched_rows=matched_rows,
        )
        if repeated_rows
        else {}
    )
    rows = await _rows(
        db,
        user_id,
        processing_id=processing.id if processing is not None else None,
        base_currency=base,
        statement_account_ids=periods_by_account.keys(),
        unnamed_categories=unnamed_categories,
        parted=refused.parted,
        taken_back=repeated.keys(),
        rows_that_came_in=rows_that_came_in,
        evidence_of_legs=evidence_of_legs,
    )
    wanted = [
        settlement
        for settlement in settle_transfers((row.money for row in rows.values()), periods_by_account)
        if settlement.other_entry_id is not None or settlement.entry_id not in refused.waiting
    ]
    wanted += [_repeated(entry) for entry in repeated.values()]
    stale = booked.keys() - set(wanted)
    missing = [settlement for settlement in wanted if settlement not in booked]
    touched = refused.account_ids.union(*(booked[settlement].account_ids for settlement in stale))
    for settlement in missing:
        if settlement.outcome is TransferOutcome.ALREADY_BOOKED:
            touched.update(line.account_id for line in repeated[settlement.entry_id].lines)
        else:
            touched.add(rows[settlement.entry_id].account_id)
    for settlement in stale:
        await void_journal_entry(
            db,
            booked[settlement].entry_id,
            reason=STALE_SETTLEMENT_VOID_REASON,
            user_id=user_id,
            allow_reconciled=True,
            base_currency=base,
        )
    if missing:
        commands = []
        for settlement in missing:
            if settlement.outcome is TransferOutcome.ALREADY_BOOKED:
                commands.append(_take_back(repeated[settlement.entry_id]))
                continue
            processing = processing or await get_or_create_processing_account(db, user_id, currency=base)
            commands.append(await _command(db, user_id, settlement, rows[settlement.entry_id], processing.id, base))
        await submit_system_journal_entries(db, user_id=user_id, commands=commands, base_currency=base)
    await _settle_exchanges(
        db,
        user_id,
        taken_back=repeated.keys(),
        returned={old.entry_id for old in stale if old.outcome is TransferOutcome.ALREADY_BOOKED} - repeated.keys(),
        evidence_of_legs=evidence_of_legs,
        base_currency=base,
    )
    if stale or missing:
        logger.info(
            "Transfers settled from the whole book",
            user_id=str(user_id),
            voided=len(stale),
            posted=dict(Counter(settlement.outcome.value for settlement in missing)),
        )
    return touched
