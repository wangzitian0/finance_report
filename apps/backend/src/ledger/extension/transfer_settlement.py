"""Keep the transfer settlements of a book equal to what ``settle_transfers`` derives from the whole book.

A settlement is an entry beside the entry of the row, which stays as it was posted. When the book changes, the
settlements that no longer follow from it are voided and the missing ones are posted. So a statement that is
rejected or removed leaves nothing to put back: the next derivation does it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import and_, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.audit import STATEMENT_SOURCE_TYPES
from src.audit.money import Currency
from src.ledger.base.memo import fit_journal_memo
from src.ledger.base.transfer_settlement import (
    MovedMoney,
    Periods,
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
    TRANSFER_OPENING_EVENT_TYPE,
    TRANSFER_SETTLEMENT_EVENT_TYPE,
    find_processing_account,
    get_or_create_processing_account,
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

_LEG_EVENT_TYPES = ("transfer_in", "transfer_out")
_SETTLEMENT_EVENT_TYPES = (
    TRANSFER_SETTLEMENT_EVENT_TYPE,
    DEBT_TRANSFER_SETTLEMENT_EVENT_TYPE,
    TRANSFER_OPENING_EVENT_TYPE,
)
_REVERSED = {Direction.DEBIT: Direction.CREDIT, Direction.CREDIT: Direction.DEBIT}
_MEMO = {
    TransferOutcome.OWN_TRANSFER: "Between own accounts",
    TransferOutcome.IN_OPENING_BALANCE: "Already in an opening balance",
    TransferOutcome.LEFT_THE_BOOKS: "No other side in the books",
}


@dataclass(frozen=True, slots=True)
class LegEvidence:
    """What is known of some transfer legs, by the ids of their entries."""

    paired: Collection[UUID] = frozenset()
    # They name where their money went.
    named: Collection[UUID] = frozenset()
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
    parted_entry_ids: Collection[UUID],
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
        if lines_of_entry[row.id] == 1 and row.id not in legs.paired and row.id not in parted_entry_ids
    }


@dataclass(slots=True)
class _Booked:
    entry_id: UUID
    account_ids: set[UUID]


@dataclass(frozen=True, slots=True)
class _Refused:
    """What a person refused by voiding settlements: the rows they parted, the rows that wait, and the accounts."""

    parted: set[UUID] = field(default_factory=set)
    waiting: set[UUID] = field(default_factory=set)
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


async def settle_open_transfers(
    db: AsyncSession,
    user_id: UUID,
    *,
    base_currency: str,
    periods_by_account: Mapping[UUID, Periods],
    unnamed_categories: Collection[str],
    rows_that_came_in: Callable[[set[UUID]], Awaitable[set[UUID]]],
    evidence_of_legs: Callable[[set[UUID]], Awaitable[LegEvidence]],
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
    rows = await _rows(
        db,
        user_id,
        processing_id=processing.id if processing is not None else None,
        base_currency=base,
        statement_account_ids=periods_by_account.keys(),
        unnamed_categories=unnamed_categories,
        parted_entry_ids=refused.parted,
        rows_that_came_in=rows_that_came_in,
        evidence_of_legs=evidence_of_legs,
    )
    wanted = [
        settlement
        for settlement in settle_transfers((row.money for row in rows.values()), periods_by_account)
        if settlement.other_entry_id is not None or settlement.entry_id not in refused.waiting
    ]
    stale = booked.keys() - set(wanted)
    missing = [settlement for settlement in wanted if settlement not in booked]
    touched = refused.account_ids.union(*(booked[settlement].account_ids for settlement in stale))
    touched.update(rows[settlement.entry_id].account_id for settlement in missing)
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
        processing = processing or await get_or_create_processing_account(db, user_id, currency=base)
        commands = [
            await _command(db, user_id, settlement, rows[settlement.entry_id], processing.id, base)
            for settlement in missing
        ]
        await submit_system_journal_entries(db, user_id=user_id, commands=commands, base_currency=base)
    if stale or missing:
        logger.info(
            "Transfers settled from the whole book",
            user_id=str(user_id),
            voided=len(stale),
            posted=dict(Counter(settlement.outcome.value for settlement in missing)),
        )
    return touched
