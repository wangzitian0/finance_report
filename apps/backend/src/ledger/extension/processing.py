"""Persistence, transfer-leg posting, pairing, and balance projections for the Processing account."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy import ColumnElement, Select, String, and_, cast, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from src.audit import JournalEntrySourceType
from src.audit.money import Currency, Money, to_money
from src.ledger.base.memo import fit_journal_memo
from src.ledger.base.nature import AccountNature
from src.ledger.base.processing import (
    AUTO_PAIR_THRESHOLD,
    MAX_DATE_DIFF_DAYS,
    PROCESSING_ACCOUNT_CODE,
    PROCESSING_ACCOUNT_DESCRIPTION,
    PROCESSING_ACCOUNT_NAME,
    PROCESSING_ACCOUNT_TYPE,
    ProcessingCurrencyConflictError,
    TransferAccountCurrencyMismatchError,
    TransferPair,
    _calculate_pair_confidence,
    _validate_transfer_params,
)
from src.ledger.base.read_models import AccountLike
from src.ledger.base.types.entry import Entry
from src.ledger.base.validators import ValidationError
from src.ledger.extension import account_service
from src.ledger.extension.anchored_posting import (
    BalancedPostingCommand,
    SystemJournalCommandSpec,
    submit_balanced_posting_command,
    submit_system_journal_entries,
)
from src.ledger.extension.post import post_entry
from src.ledger.extension.read_ports import list_accounts_by_ids
from src.ledger.extension.repository import void_journal_entry
from src.ledger.orm.account import Account
from src.ledger.orm.journal import Direction, JournalEntry, JournalLine, active_journal_entry_filter
from src.observability import get_logger

logger = get_logger(__name__)

FX_TRANSFER_SETTLEMENT_EVENT_TYPE = "fx_transfer_settlement"
TRANSFER_SETTLEMENT_EVENT_TYPE = "transfer_settlement"
#: The same for a row of a card or a loan account: its money paid back a debt, or was borrowed.
DEBT_TRANSFER_SETTLEMENT_EVENT_TYPE = "debt_transfer_settlement"
#: A settlement that corrects what an account started with, so it is no movement of the period.
TRANSFER_OPENING_EVENT_TYPE = "transfer_in_opening_balance"
#: Takes back the entry of a row that another statement of the same account lists too.
REPEATED_ROW_EVENT_TYPE = "repeated_statement_row"
#: On its lines: the event type of the line that it takes back.
TAKEN_BACK_EVENT_TAG = "taken_back_event_type"
#: On the lines of an entry whose other side a person chose. The whole book does not name such a row again.
NAMED_BY_TAG = "named_by"
#: The tags of each settlement line that name the transfer legs it closes.
_SETTLED_LEG_TAGS = {
    FX_TRANSFER_SETTLEMENT_EVENT_TYPE: ("settled_out_entry_id", "settled_in_entry_id"),
    TRANSFER_SETTLEMENT_EVENT_TYPE: ("settled_entry_id", "other_entry_id"),
    DEBT_TRANSFER_SETTLEMENT_EVENT_TYPE: ("settled_entry_id", "other_entry_id"),
    TRANSFER_OPENING_EVENT_TYPE: ("settled_entry_id",),
    REPEATED_ROW_EVENT_TYPE: ("settled_entry_id",),
}


def taken_back_entry_ids(user_id: UUID) -> Select[tuple[str]]:
    """Select the entries, as text, whose rows another statement lists too and which the books took back."""
    settlement = aliased(JournalEntry)
    return (
        select(JournalLine.tags["settled_entry_id"].astext)
        .join(settlement, settlement.id == JournalLine.journal_entry_id)
        .where(
            settlement.user_id == user_id,
            active_journal_entry_filter(settlement),
            JournalLine.event_type == REPEATED_ROW_EVENT_TYPE,
        )
    )


def is_money_of_a_row_filter(user_id: UUID) -> ColumnElement[bool]:
    """Leave out what cannot be the money of one more statement row: settlements, and what one of them took back."""
    line = aliased(JournalLine)
    return and_(
        ~exists().where(line.journal_entry_id == JournalEntry.id, line.event_type.in_(_SETTLED_LEG_TAGS)),
        cast(JournalEntry.id, String).not_in(taken_back_entry_ids(user_id)),
    )


async def is_taken_back_as_a_repeat(db: AsyncSession, *, user_id: UUID, entry_id: UUID) -> bool:
    """Whether another statement lists the row of the entry too, and the books took the entry back."""
    return str(entry_id) in set(await db.scalars(taken_back_entry_ids(user_id)))


def _is_leg_line() -> ColumnElement[bool]:
    return or_(JournalLine.event_type.is_(None), JournalLine.event_type.not_in(_SETTLED_LEG_TAGS))


async def _settled_transfer_entry_ids(
    db: AsyncSession, user_id: UUID, processing_id: UUID, event_types: Collection[str] = tuple(_SETTLED_LEG_TAGS)
) -> set[UUID]:
    lines = (
        (
            await db.execute(
                select(JournalLine)
                .join(JournalEntry, JournalLine.journal_entry_id == JournalEntry.id)
                .where(
                    JournalLine.account_id == processing_id,
                    JournalEntry.user_id == user_id,
                    active_journal_entry_filter(JournalEntry),
                    JournalEntry.source_type == JournalEntrySourceType.SYSTEM,
                    JournalLine.event_type.in_(event_types),
                )
            )
        )
        .scalars()
        .all()
    )
    settled: set[UUID] = set()
    for line in lines:
        tags = line.tags if isinstance(line.tags, dict) else {}
        for key in _SETTLED_LEG_TAGS[line.event_type or ""]:
            raw = tags.get(key)
            if raw:
                try:
                    settled.add(UUID(str(raw)))
                except (TypeError, ValueError):
                    continue
    return settled


async def get_or_create_processing_account(
    db: AsyncSession,
    user_id: UUID,
    *,
    currency: str,
) -> Account:
    """Get or create the per-user Processing virtual account."""
    return await account_service.find_or_create_account(
        db,
        user_id=user_id,
        find=lambda session: find_processing_account(session, user_id),
        build=lambda: Account(
            user_id=user_id,
            name=PROCESSING_ACCOUNT_NAME,
            code=PROCESSING_ACCOUNT_CODE,
            type=PROCESSING_ACCOUNT_TYPE,
            currency=currency,
            is_system=True,
            description=PROCESSING_ACCOUNT_DESCRIPTION,
            nature=AccountNature.CASH_IN_TRANSIT,
        ),
    )


async def find_processing_account(db: AsyncSession, user_id: UUID) -> Account | None:
    """Look up the Processing account of a user without creating one."""
    accounts = list(
        (
            await db.execute(
                select(Account)
                .where(Account.user_id == user_id, Account.is_system == True, Account.code == PROCESSING_ACCOUNT_CODE)  # noqa: E712
                .order_by(Account.created_at, Account.id)
                .limit(2)
            )
        )
        .scalars()
        .all()
    )
    if len(accounts) > 1:
        logger.error(
            "A user holds more than one Processing account; the oldest is used",
            user_id=str(user_id),
            account_ids=[str(a.id) for a in accounts],
        )
    return accounts[0] if accounts else None


async def find_transfer_pairs(
    db: AsyncSession,
    user_id: UUID,
    *,
    currency: str,
    description_scorer: Callable[[str | None, str | None], float],
    threshold: int = AUTO_PAIR_THRESHOLD,
    max_entries: int = 500,
    exclude_entry_ids: Collection[UUID] | None = None,
) -> list[TransferPair[JournalEntry]]:
    """Find matching transfer pairs with confidence >= threshold."""
    _ = currency
    processing = await find_processing_account(db, user_id)
    if processing is None:
        return []

    # A settlement from the whole book gives way when the other leg turns up, so it hides no leg here.
    settled_ids = await _settled_transfer_entry_ids(
        db, user_id, processing.id, (FX_TRANSFER_SETTLEMENT_EVENT_TYPE, REPEATED_ROW_EVENT_TYPE)
    )
    excluded = set(exclude_entry_ids or ()) | settled_ids
    stmt = (
        select(JournalEntry)
        .options(selectinload(JournalEntry.lines))
        .join(JournalLine, JournalEntry.id == JournalLine.journal_entry_id)
        .where(
            JournalEntry.user_id == user_id,
            active_journal_entry_filter(JournalEntry),
            JournalEntry.source_type == JournalEntrySourceType.SYSTEM,
            JournalLine.account_id == processing.id,
            _is_leg_line(),
        )
    )
    if excluded:
        stmt = stmt.where(JournalEntry.id.notin_(excluded))
    entries = (
        (
            await db.execute(
                stmt.order_by(
                    JournalEntry.entry_date.desc(), JournalEntry.created_at.desc(), JournalEntry.id.desc()
                ).limit(max_entries * 2)
            )
        )
        .scalars()
        .unique()
        .all()
    )

    out_entries: list[JournalEntry] = []
    in_entries: list[JournalEntry] = []
    for entry in entries:
        line = next((ln for ln in entry.lines if ln.account_id == processing.id), None)
        if line is not None:
            (out_entries if line.direction == Direction.DEBIT else in_entries).append(entry)

    pairs: list[TransferPair[JournalEntry]] = []
    matched_in: set[int] = set()
    for out_entry in out_entries[:max_entries]:
        best: TransferPair[JournalEntry] | None = None
        for in_entry in in_entries[:max_entries]:
            if id(in_entry) in matched_in:
                continue
            conf, breakdown = _calculate_pair_confidence(
                out_entry, in_entry, processing.id, description_scorer=description_scorer
            )
            if conf >= threshold and (best is None or conf > best.confidence):
                best = TransferPair(out_entry=out_entry, in_entry=in_entry, confidence=conf, score_breakdown=breakdown)
        if best is not None:
            pairs.append(best)
            matched_in.add(id(best.in_entry))
    return pairs


async def create_transfer_out_entry(
    db: AsyncSession,
    user_id: UUID,
    source_account_id: UUID,
    amount: Decimal,
    txn_date: date,
    description: str,
    *,
    currency: str,
    source_id: UUID | None = None,
    base_currency: str | None = None,
    fx_rate: Decimal | None = None,
) -> JournalEntry:
    """Create a single-leg Transfer OUT journal entry onto the user's Processing (1199) account."""
    return await _create_transfer_entry(
        db,
        user_id=user_id,
        account_id=source_account_id,
        amount=amount,
        txn_date=txn_date,
        description=description,
        currency=currency,
        direction="OUT",
        source_id=source_id,
        base_currency=base_currency,
        fx_rate=fx_rate,
    )


async def create_transfer_in_entry(
    db: AsyncSession,
    user_id: UUID,
    dest_account_id: UUID,
    amount: Decimal,
    txn_date: date,
    description: str,
    *,
    currency: str,
    source_id: UUID | None = None,
    base_currency: str | None = None,
    fx_rate: Decimal | None = None,
) -> JournalEntry:
    """Create a single-leg Transfer IN journal entry from the user's Processing (1199) account."""
    return await _create_transfer_entry(
        db,
        user_id=user_id,
        account_id=dest_account_id,
        amount=amount,
        txn_date=txn_date,
        description=description,
        currency=currency,
        direction="IN",
        source_id=source_id,
        base_currency=base_currency,
        fx_rate=fx_rate,
    )


async def _create_transfer_entry(
    db: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    amount: Decimal,
    txn_date: date,
    description: str,
    currency: str,
    direction: str,
    source_id: UUID | None = None,
    base_currency: str | None = None,
    fx_rate: Decimal | None = None,
) -> JournalEntry:
    _validate_transfer_params(amount, description)
    normalized_ccy = Currency.of(currency).code
    target_base = Currency.of(base_currency).code if base_currency else normalized_ccy
    processing = await get_or_create_processing_account(db, user_id, currency=target_base)
    proc_ccy = Currency.of(processing.currency).code
    if base_currency is not None and proc_ccy != target_base:
        raise ProcessingCurrencyConflictError(
            f"Processing account currency is {proc_ccy}; got base currency {target_base}"
        )

    counterparty = (
        await db.execute(select(Account).where(Account.id == account_id, Account.user_id == user_id))
    ).scalar_one_or_none()
    if counterparty is None:
        raise ValidationError(f"Account {account_id} not found")
    cp_ccy = Currency.of(counterparty.currency).code
    if cp_ccy != normalized_ccy:
        raise TransferAccountCurrencyMismatchError(
            f"Transfer account currency is {cp_ccy}; got transaction currency {normalized_ccy}"
        )

    event_type = "transfer_out" if direction == "OUT" else "transfer_in"
    if normalized_ccy == proc_ccy:
        debit_id, credit_id = (processing.id, account_id) if direction == "OUT" else (account_id, processing.id)
        return await post_entry(
            db,
            user_id=user_id,
            entry_date=txn_date,
            memo=fit_journal_memo(f"Transfer {direction}: {description}"),
            entry=Entry.transfer(
                debit=debit_id,
                credit=credit_id,
                money=Money(amount, Currency.of(proc_ccy)),
                event_type=event_type,
            ),
            base_currency=proc_ccy,
            source_id=source_id,
            operation=f"processing-transfer-{direction.lower()}",
        )

    if fx_rate is None or fx_rate <= Decimal("0"):
        if base_currency is None and fx_rate is None:
            raise ProcessingCurrencyConflictError(f"Processing account currency is {proc_ccy}; got {normalized_ccy}")
        raise TransferAccountCurrencyMismatchError(
            f"FX rate required to post {normalized_ccy} transfer leg onto {proc_ccy} Processing account"
        )
    base_amount = to_money(amount * fx_rate)
    native_amount = to_money(amount)
    # Derive 6-decimal effective rate so native_amount * fx_rate reproduces base_amount within sub-cent precision (#3192).
    entry_fx_rate = (
        (base_amount / native_amount).quantize(Decimal("0.000001"))
        if base_amount > Decimal("0") and native_amount > Decimal("0")
        else fx_rate
    )
    proc_dir = Direction.DEBIT if direction == "OUT" else Direction.CREDIT
    cp_dir = Direction.CREDIT if direction == "OUT" else Direction.DEBIT
    command = BalancedPostingCommand.from_mappings(
        entry_date=txn_date,
        memo=fit_journal_memo(f"Transfer {direction}: {description}"),
        lines_data=[
            {
                "account_id": processing.id,
                "direction": proc_dir,
                "amount": base_amount,
                "currency": proc_ccy,
                "event_type": event_type,
            },
            {
                "account_id": account_id,
                "direction": cp_dir,
                "amount": native_amount,
                "currency": normalized_ccy,
                "fx_rate": entry_fx_rate,
                "event_type": event_type,
            },
        ],
        base_currency=proc_ccy,
        source_type=JournalEntrySourceType.SYSTEM,
        operation=f"processing-transfer-{direction.lower()}",
        source_id=source_id,
    )
    return await submit_balanced_posting_command(db, user_id=user_id, command=command)


@dataclass(frozen=True, slots=True)
class TransferEntryRequest:
    """One transfer-leg specification for batch creation onto 1199 Processing (#3395)."""

    account_id: UUID
    amount: Decimal
    txn_date: date
    description: str
    currency: str
    direction: Literal["IN", "OUT"]
    source_id: UUID | None = None
    fx_rate: Decimal | None = None


def _transfer_lines_and_operation(
    req: TransferEntryRequest,
    *,
    processing_id: UUID,
    proc_ccy: str,
    counterparty: AccountLike | None,
    has_base_currency: bool,
) -> tuple[list[dict[str, object]], str]:
    _validate_transfer_params(req.amount, req.description)
    normalized_ccy = Currency.of(req.currency).code
    if counterparty is None:
        raise ValidationError(f"Account {req.account_id} not found")
    cp_ccy = Currency.of(counterparty.currency).code
    if cp_ccy != normalized_ccy:
        raise TransferAccountCurrencyMismatchError(
            f"Transfer account currency is {cp_ccy}; got transaction currency {normalized_ccy}"
        )

    event_type = "transfer_out" if req.direction == "OUT" else "transfer_in"
    operation = f"processing-transfer-{req.direction.lower()}"
    if normalized_ccy == proc_ccy:
        debit_id, credit_id = (
            (processing_id, req.account_id) if req.direction == "OUT" else (req.account_id, processing_id)
        )
        entry = Entry.transfer(
            debit=debit_id,
            credit=credit_id,
            money=Money(req.amount, Currency.of(proc_ccy)),
            event_type=event_type,
        )
        lines_data: list[dict[str, object]] = [
            {
                "account_id": leg.account_id,
                "direction": leg.direction,
                "amount": leg.money.amount,
                "currency": leg.money.currency.code,
                "fx_rate": leg.fx_rate,
                "event_type": leg.event_type,
                "tags": leg.tags,
            }
            for leg in entry.legs
        ]
        return lines_data, operation

    if req.fx_rate is None or req.fx_rate <= Decimal("0"):
        if not has_base_currency and req.fx_rate is None:
            raise ProcessingCurrencyConflictError(f"Processing account currency is {proc_ccy}; got {normalized_ccy}")
        raise TransferAccountCurrencyMismatchError(
            f"FX rate required to post {normalized_ccy} transfer leg onto {proc_ccy} Processing account"
        )
    base_amount = to_money(req.amount * req.fx_rate)
    native_amount = to_money(req.amount)
    entry_fx_rate = (
        (base_amount / native_amount).quantize(Decimal("0.000001"))
        if base_amount > Decimal("0") and native_amount > Decimal("0")
        else req.fx_rate
    )
    proc_dir = Direction.DEBIT if req.direction == "OUT" else Direction.CREDIT
    cp_dir = Direction.CREDIT if req.direction == "OUT" else Direction.DEBIT
    return [
        {
            "account_id": processing_id,
            "direction": proc_dir,
            "amount": base_amount,
            "currency": proc_ccy,
            "event_type": event_type,
        },
        {
            "account_id": req.account_id,
            "direction": cp_dir,
            "amount": native_amount,
            "currency": normalized_ccy,
            "fx_rate": entry_fx_rate,
            "event_type": event_type,
        },
    ], operation


async def create_transfer_entries_batch(
    db: AsyncSession,
    *,
    user_id: UUID,
    requests: Sequence[TransferEntryRequest],
    base_currency: str | None = None,
    processing: Account | None = None,
    counterparties_by_id: Mapping[UUID, AccountLike] | None = None,
) -> list[JournalEntry]:
    """Batch-create single-leg transfer journal entries onto the user's Processing (1199) account (#3395)."""
    if not requests:
        return []
    target_base = Currency.of(base_currency).code if base_currency else Currency.of(requests[0].currency).code
    resolved_processing = processing or await get_or_create_processing_account(db, user_id, currency=target_base)
    proc_ccy = Currency.of(resolved_processing.currency).code
    if base_currency is not None and proc_ccy != target_base:
        raise ProcessingCurrencyConflictError(
            f"Processing account currency is {proc_ccy}; got base currency {target_base}"
        )

    accounts = (
        counterparties_by_id
        if counterparties_by_id is not None
        else await list_accounts_by_ids(db, user_id=user_id, account_ids={req.account_id for req in requests})
    )
    commands: list[SystemJournalCommandSpec] = []
    for req in requests:
        lines_data, operation = _transfer_lines_and_operation(
            req,
            processing_id=resolved_processing.id,
            proc_ccy=proc_ccy,
            counterparty=accounts.get(req.account_id),
            has_base_currency=base_currency is not None,
        )
        commands.append(
            SystemJournalCommandSpec(
                entry_date=req.txn_date,
                memo=fit_journal_memo(f"Transfer {req.direction}: {req.description}"),
                lines_data=lines_data,
                operation=operation,
                source_id=req.source_id,
                source_type=JournalEntrySourceType.SYSTEM,
                post_immediately=True,
            )
        )
    return await submit_system_journal_entries(db, user_id=user_id, commands=commands, base_currency=proc_ccy)


async def get_processing_balance(db: AsyncSession, user_id: UUID, *, currency: str) -> Decimal:
    _ = currency
    processing = await find_processing_account(db, user_id)
    if processing is None:
        return Decimal("0")
    lines = (
        (
            await db.execute(
                select(JournalLine)
                .join(JournalEntry, JournalLine.journal_entry_id == JournalEntry.id)
                .where(
                    JournalLine.account_id == processing.id,
                    JournalEntry.user_id == user_id,
                    active_journal_entry_filter(JournalEntry),
                )
            )
        )
        .scalars()
        .all()
    )
    monies = [ln.money if ln.direction == Direction.DEBIT else -ln.money for ln in lines]
    return Money.sum(monies).amount if monies else Decimal("0")


async def get_unpaired_transfers(
    db: AsyncSession,
    user_id: UUID,
    *,
    currency: str,
    days_threshold: int = MAX_DATE_DIFF_DAYS,
) -> list[dict]:
    _ = currency, days_threshold
    processing = await find_processing_account(db, user_id)
    if processing is None:
        return []
    settled_ids = await _settled_transfer_entry_ids(db, user_id, processing.id)
    rows = (
        await db.execute(
            select(JournalLine, JournalEntry)
            .join(JournalEntry, JournalLine.journal_entry_id == JournalEntry.id)
            .where(
                JournalLine.account_id == processing.id,
                JournalEntry.user_id == user_id,
                active_journal_entry_filter(JournalEntry),
                JournalEntry.source_type == JournalEntrySourceType.SYSTEM,
                _is_leg_line(),
                *((JournalEntry.id.notin_(settled_ids),) if settled_ids else ()),
            )
            .order_by(JournalEntry.entry_date.desc())
        )
    ).all()
    return [
        {
            "entry_id": entry.id,
            "direction": "OUT" if line.direction == Direction.DEBIT else "IN",
            "amount": line.amount,
            "date": entry.entry_date,
            "description": entry.memo or "",
        }
        for line, entry in rows
    ]


def _format_processing_transfer_legs(entries: Sequence[JournalEntry], processing: Account) -> list[dict]:
    today = date.today()
    proc_ccy = Currency.of(processing.currency).code
    legs: list[dict] = []
    for entry in entries:
        proc_line = next((ln for ln in entry.lines if ln.account_id == processing.id), None)
        if proc_line is None:
            continue
        line_ccy = Currency.of(proc_line.currency).code
        if line_ccy != proc_ccy:
            raise ValidationError(f"Processing line currency is {line_ccy}; account currency is {proc_ccy}")
        other = next((ln for ln in entry.lines if ln.account_id != processing.id), None)
        other_name = other.account.name if other and other.account else "(unknown)"
        from_acct, to_acct = (
            (other_name, "(unmatched destination)")
            if proc_line.direction == Direction.DEBIT
            else ("(unmatched source)", other_name)
        )
        legs.append(
            {
                "entry_id": entry.id,
                "from_account": from_acct,
                "to_account": to_acct,
                "amount": proc_line.amount,
                "currency": proc_ccy,
                "initiated_date": entry.entry_date,
                "days_outstanding": (today - entry.entry_date).days,
                "description": entry.memo or "",
            }
        )
    return legs


async def list_processing_transfer_legs(db: AsyncSession, user_id: UUID, *, currency: str) -> list[dict]:
    _ = currency
    processing = await find_processing_account(db, user_id)
    if processing is None:
        return []
    settled_ids = await _settled_transfer_entry_ids(db, user_id, processing.id)
    stmt = (
        select(JournalEntry)
        .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
        .where(
            JournalLine.account_id == processing.id,
            JournalEntry.user_id == user_id,
            active_journal_entry_filter(JournalEntry),
            JournalEntry.source_type == JournalEntrySourceType.SYSTEM,
            _is_leg_line(),
        )
        .options(selectinload(JournalEntry.lines).selectinload(JournalLine.account))
        .order_by(JournalEntry.entry_date.desc(), JournalEntry.id.desc())
    )
    if settled_ids:
        stmt = stmt.where(JournalEntry.id.notin_(settled_ids))
    entries = (await db.execute(stmt)).scalars().unique().all()
    return _format_processing_transfer_legs(entries, processing)


async def list_processing_transfer_legs_page(
    db: AsyncSession,
    user_id: UUID,
    *,
    currency: str,
    exclude_entry_ids: Collection[UUID] = (),
    limit: int,
    offset: int,
) -> tuple[list[dict], int]:
    """Return one SQL-paginated slice of Processing transfer legs and total matching count."""
    _ = currency
    processing = await find_processing_account(db, user_id)
    if processing is None:
        return [], 0
    settled_ids = await _settled_transfer_entry_ids(db, user_id, processing.id)
    excluded = set(exclude_entry_ids) | settled_ids
    where = [
        JournalLine.account_id == processing.id,
        JournalEntry.user_id == user_id,
        active_journal_entry_filter(JournalEntry),
        JournalEntry.source_type == JournalEntrySourceType.SYSTEM,
        _is_leg_line(),
    ]
    if excluded:
        where.append(JournalEntry.id.not_in(excluded))
    total = int(
        (
            await db.scalar(
                select(func.count(func.distinct(JournalEntry.id)))
                .select_from(JournalEntry)
                .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
                .where(*where)
            )
        )
        or 0
    )
    page_ids = list(
        (
            await db.scalars(
                select(JournalEntry.id)
                .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
                .where(*where)
                .group_by(JournalEntry.id, JournalEntry.entry_date)
                .order_by(JournalEntry.entry_date.desc(), JournalEntry.id.desc())
                .offset(offset)
                .limit(limit)
            )
        ).all()
    )
    if not page_ids:
        return [], total
    entries = (
        (
            await db.execute(
                select(JournalEntry)
                .where(JournalEntry.id.in_(page_ids))
                .options(selectinload(JournalEntry.lines).selectinload(JournalLine.account))
                .order_by(JournalEntry.entry_date.desc(), JournalEntry.id.desc())
            )
        )
        .scalars()
        .unique()
        .all()
    )
    return _format_processing_transfer_legs(entries, processing), total


async def settle_fx_transfer_pair(
    db: AsyncSession,
    *,
    user_id: UUID,
    out_entry_id: UUID,
    in_entry_id: UUID,
    base_currency: str | None = None,
) -> JournalEntry | None:
    """Clear base-currency FX variance on 1199 Processing into 4320 Realized FX Gain or 5310 Realized FX Loss."""
    processing = await find_processing_account(db, user_id)
    if processing is None:
        return None
    proc_ccy = Currency.of(processing.currency).code
    norm_base = Currency.of(base_currency).code if base_currency else proc_ccy
    if proc_ccy != norm_base:
        raise ProcessingCurrencyConflictError(
            f"Processing account currency is {proc_ccy}; got base currency {norm_base}"
        )

    existing_rows = (
        (
            await db.execute(
                select(JournalEntry)
                .options(selectinload(JournalEntry.lines))
                .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
                .where(
                    JournalLine.account_id == processing.id,
                    JournalEntry.user_id == user_id,
                    active_journal_entry_filter(JournalEntry),
                    JournalEntry.source_type == JournalEntrySourceType.SYSTEM,
                    JournalLine.event_type == FX_TRANSFER_SETTLEMENT_EVENT_TYPE,
                )
            )
        )
        .scalars()
        .unique()
        .all()
    )
    out_str, in_str = str(out_entry_id), str(in_entry_id)
    for existing in existing_rows:
        for line in existing.lines:
            tags = line.tags if isinstance(line.tags, dict) else {}
            s_out, s_in = tags.get("settled_out_entry_id"), tags.get("settled_in_entry_id")
            if {s_out, s_in} == {out_str, in_str}:
                return existing
            if s_out in (out_str, in_str) or s_in in (out_str, in_str):
                raise ValidationError("Transfer leg is already settled in another FX settlement")

    leg_entries = {
        entry.id: entry
        for entry in (
            await db.execute(
                select(JournalEntry)
                .options(selectinload(JournalEntry.lines))
                .where(
                    JournalEntry.user_id == user_id,
                    JournalEntry.id.in_((out_entry_id, in_entry_id)),
                    active_journal_entry_filter(JournalEntry),
                )
            )
        )
        .scalars()
        .all()
    }
    out_entry = leg_entries.get(out_entry_id)
    in_entry = leg_entries.get(in_entry_id)
    if out_entry is None or in_entry is None:
        return None

    out_proc = next(
        (ln for ln in out_entry.lines if ln.account_id == processing.id and ln.direction == Direction.DEBIT), None
    )
    in_proc = next(
        (ln for ln in in_entry.lines if ln.account_id == processing.id and ln.direction == Direction.CREDIT), None
    )
    if out_proc is None or in_proc is None:
        return None

    diff = to_money(in_proc.amount - out_proc.amount)
    if diff == Decimal("0.00"):
        return None

    is_gain = diff > Decimal("0")
    fx_account = await account_service.get_or_create_fx_gain_loss_account(
        db,
        user_id=user_id,
        base_currency=norm_base,
        is_gain=is_gain,
    )
    abs_diff = abs(diff)
    settlement_tags = {"settled_out_entry_id": out_str, "settled_in_entry_id": in_str}
    proc_dir = Direction.DEBIT if is_gain else Direction.CREDIT
    fx_dir = Direction.CREDIT if is_gain else Direction.DEBIT
    command = BalancedPostingCommand.from_mappings(
        entry_date=max(out_entry.entry_date, in_entry.entry_date),
        memo=fit_journal_memo(f"Realized FX {'Gain' if is_gain else 'Loss'}: cross-currency transfer settlement"),
        lines_data=[
            {
                "account_id": processing.id,
                "direction": proc_dir,
                "amount": abs_diff,
                "currency": norm_base,
                "event_type": FX_TRANSFER_SETTLEMENT_EVENT_TYPE,
                "tags": settlement_tags,
            },
            {
                "account_id": fx_account.id,
                "direction": fx_dir,
                "amount": abs_diff,
                "currency": norm_base,
                "event_type": FX_TRANSFER_SETTLEMENT_EVENT_TYPE,
                "tags": settlement_tags,
            },
        ],
        base_currency=norm_base,
        source_type=JournalEntrySourceType.SYSTEM,
        operation=f"fx-settle:{out_entry_id.hex[:12]}:{in_entry_id.hex[:12]}",
    )
    return await submit_balanced_posting_command(db, user_id=user_id, command=command)


async def void_linked_fx_settlement_entries(
    db: AsyncSession,
    *,
    user_id: UUID,
    voided_entry_ids: Sequence[UUID],
    reason: str,
    base_currency: str | None = None,
) -> int:
    """Void any active FX transfer settlement referencing one of ``voided_entry_ids``."""
    if not voided_entry_ids:
        return 0
    processing = await find_processing_account(db, user_id)
    if processing is None:
        return 0
    resolved_base = Currency.of(base_currency or processing.currency).code
    target_strs = {str(eid) for eid in voided_entry_ids}
    rows = (
        (
            await db.execute(
                select(JournalEntry)
                .options(selectinload(JournalEntry.lines))
                .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
                .where(
                    JournalLine.account_id == processing.id,
                    JournalEntry.user_id == user_id,
                    active_journal_entry_filter(JournalEntry),
                    JournalEntry.source_type == JournalEntrySourceType.SYSTEM,
                    JournalLine.event_type == FX_TRANSFER_SETTLEMENT_EVENT_TYPE,
                )
            )
        )
        .scalars()
        .unique()
        .all()
    )
    voided_count = 0
    for settlement in rows:
        linked = False
        for line in settlement.lines:
            tags = line.tags if isinstance(line.tags, dict) else {}
            if tags.get("settled_out_entry_id") in target_strs or tags.get("settled_in_entry_id") in target_strs:
                linked = True
                break
        if linked:
            await void_journal_entry(
                db,
                settlement.id,
                reason=reason,
                user_id=user_id,
                allow_reconciled=True,
                base_currency=resolved_base,
            )
            voided_count += 1
    return voided_count
