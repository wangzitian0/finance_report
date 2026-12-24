"""Money that moves between two accounts of a user is one event, although each account's statement shows a row.

One entry holds the event. The row of one account posts it, and the row of the other account is covered by a match to
it (``phases/counterpart.py``). Code decides what is strict: the same amount and currency, the same account moved the
same way, a date within the matching window, and one row for each side. What the money means was decided by whoever
named the other account in the entry: a person or the model.

The order of the two rows does not matter. When the first row was booked before anything named the other account, its
entry is a stand-in (``base/stand_in.py``). The entry that names it replaces the stand-in.

A person's decision wins over the system. A booking that a person chose is never voided, and no second booking moves
its account again. Where a person posts the row, the posting is refused. Where the system posts a whole statement, the
row waits in Processing instead (``rows_beside_a_persons_booking``), so that the other rows are posted.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import (
    STATEMENT_SOURCE_TYPES,
    JournalEntrySourceType,
    TraceLineage,
    SqlTraceRecordRepository,
    TraceScope,
)
from src.extraction import (
    AtomicTransactionView,
    TransactionDirection,
    list_effective_atomic_transactions,
    posted_entry_txn_ids,
)
from src.ledger import (
    PROCESSING_ACCOUNT_CODE,
    AccountLike,
    AccountType,
    Direction,
    JournalEntryLike,
    mark_journal_entries_reconciled_by_ids,
    void_journal_entry,
    void_linked_fx_settlement_entries,
)
from src.observability import get_logger
from src.reconciliation.base.errors import ReviewedDispositionError
from src.reconciliation.base.entry_claims import EntryClaims
from src.reconciliation.base.repository import ReconciliationRepository
from src.reconciliation.base.stand_in import is_default_fill, is_stand_in_account, is_transit_account
from src.reconciliation.extension.config import load_reconciliation_config
from src.reconciliation.extension.entry_reads import entry_bank_side_amount
from src.reconciliation.extension.matching import sync_reconciliation_matches_journal_entry_links_batch
from src.reconciliation.extension.repository import SqlReconciliationRepository, statement_account_ids
from src.reconciliation.extension.scoring import score_description
from src.reconciliation.extension.transfer_pairs import paired_transfer_entry_ids
from src.reconciliation.orm.reconciliation import DispositionKind, ReconciliationMatch, ReconciliationStatus

logger = get_logger(__name__)

_BALANCE_SHEET = (AccountType.ASSET, AccountType.LIABILITY)


def closeness(row_date: date, entry_date: date, row_text: str | None, memo: str | None) -> tuple[int, float]:
    """Order the candidates of one event: the nearest date first, then the more alike text."""
    return abs((row_date - entry_date).days), -score_description(row_text or "", memo or "")


async def cover_row(
    db: AsyncSession,
    *,
    repository: ReconciliationRepository,
    user_id: UUID,
    txn_id: UUID,
    entry: JournalEntryLike,
    breakdown: dict[str, float | str],
) -> ReconciliationMatch:
    """Record that ``entry`` already holds the money of the row ``txn_id``."""
    match = ReconciliationMatch(
        atomic_txn_id=txn_id,
        journal_entry_ids=[str(entry.id)],
        match_score=100,
        score_breakdown={"counterpart": 100.0, **breakdown},
        status=ReconciliationStatus.AUTO_ACCEPTED,
        disposition_kind=DispositionKind.JOURNAL_MATCH,
    )
    await repository.add_match(match)
    await mark_journal_entries_reconciled_by_ids(
        db, user_id=user_id, entry_ids=[entry.id], promote_source_type=JournalEntrySourceType.AUTO_MATCHED
    )
    return match


def _other_sides(entry: JournalEntryLike, own_account_id: UUID) -> set[tuple[UUID, str, str]]:
    """Each other balance-sheet account that ``entry`` moves, as the row of that account would show it."""
    return {
        (line.account_id, "IN" if line.direction == Direction.DEBIT else "OUT", line.currency)
        for line in entry.lines
        if line.account_id != own_account_id
        and line.account is not None
        and line.account.type in _BALANCE_SHEET
        and line.account.code != PROCESSING_ACCOUNT_CODE
    }


def _is_stand_in(entry: JournalEntryLike, account_id: UUID) -> bool:
    others = [line for line in entry.lines if line.account_id != account_id]
    return bool(others) and all(is_stand_in_account(line.account) for line in others)


async def _chosen_by_a_person(
    traces: SqlTraceRecordRepository,
    *,
    user_id: UUID,
    entry: JournalEntryLike,
    txn_id: UUID,
    account_id: UUID,
    direction: str,
) -> bool:
    """False only where the record shows that the system chose how the row ``txn_id`` was booked as ``entry``.

    A person chose it by a reviewed disposition, by accepting or editing a suggestion, or by correcting the category:
    each records a ``manual`` economic intent. The model, the auto-accept setting included, records none. The
    default-category fill records ``manual`` too, and is known by the default it chose. A leg that waits in
    Processing names no account, so there is no choice to keep. A booking with no record is kept.
    """
    others = [line for line in entry.lines if line.account_id != account_id]
    if others and all(is_transit_account(line.account) for line in others):
        return False
    scope = TraceScope.tenant(user_id)
    # The lineage of the row's economic disposition (extraction's ``DispositionDecisionTracePolicy``).
    lineage = TraceLineage("statement_transaction", str(txn_id), "disposition", "economic-disposition")
    decision = await traces.current_decision(scope, lineage)
    parents = await traces.get_many(scope, decision.parent_ids) if decision is not None else {}
    observed = next((parent for parent in parents.values() if parent.assertion.kind == "economic_intent"), None)
    if observed is None:
        return True
    if observed.authority.provenance != "manual":
        return False
    return len(others) != 1 or not is_default_fill(
        observed.execution_id, txn_id=txn_id, direction=direction, counter_account_id=others[0].account_id
    )


async def _unbooked_rows(
    db: AsyncSession,
    repository: ReconciliationRepository,
    *,
    user_id: UUID,
    account_id: UUID,
    direction: str,
    currency: str,
    amount: Decimal,
    on: date,
    window: timedelta,
) -> list[UUID]:
    """The rows of the account that this money can still be: same way and amount, near the date, not booked."""
    rows = [
        txn
        for txn in await list_effective_atomic_transactions(db, user_id)
        if txn.direction == direction
        and txn.currency == currency
        and txn.amount == amount
        and abs((txn.txn_date - on).days) <= window.days
    ]
    if not rows:
        return []
    accounts = await statement_account_ids(db, rows, user_id=user_id)
    ids = [txn.id for txn in rows if accounts.get(txn.id) == account_id]
    booked = await posted_entry_txn_ids(db, user_id, ids) | await repository.transactions_with_a_match(ids)
    return [txn_id for txn_id in ids if txn_id not in booked]


async def refuse_money_already_booked(db: AsyncSession, *, user_id: UUID, txn: AtomicTransactionView) -> None:
    """Refuse to book a row whose money the entry of another account's row already moved on this account.

    Booking it would move the account twice. Where another unbooked row of the account can be that money, this row
    is a different payment and is booked.
    """
    account_id = (await statement_account_ids(db, [txn], user_id=user_id)).get(txn.id)
    if account_id is None:
        return
    repository = SqlReconciliationRepository(db)
    window = timedelta(days=load_reconciliation_config().date_days)
    entries = await repository.list_journal_candidates(
        user_id=user_id,
        start_date=txn.txn_date - window,
        end_date=txn.txn_date + window,
        source_types=STATEMENT_SOURCE_TYPES,
    )
    claims = await repository.load_entry_claims(user_id=user_id, entries=entries)
    open_entries = []
    for entry in entries:
        source = claims.posted_from.get(str(entry.id))
        if source is None or source[1] == account_id or source[0] == txn.id:
            continue
        if claims.is_free(entry, account_id, txn.id) and txn.amount == entry_bank_side_amount(
            entry, txn.direction, currency=txn.currency, account_id=account_id
        ):
            open_entries.append(entry)
    if not open_entries:
        return
    others = await _unbooked_rows(
        db,
        repository,
        user_id=user_id,
        account_id=account_id,
        direction=txn.direction,
        currency=txn.currency,
        amount=txn.amount,
        on=txn.txn_date,
        window=window,
    )
    if len(open_entries) > len([txn_id for txn_id in others if txn_id != txn.id]):
        entry = open_entries[0]
        raise ReviewedDispositionError(
            f"Not booked: the {txn.amount:.2f} {txn.currency} of this row is already in the books, in the entry "
            f"'{entry.memo}' of {entry.entry_date}. Approving the statement links this row to that entry. To book it "
            "differently, void that entry first. If these are two payments, upload the statement that shows the "
            "other one first."
        )


@dataclass(frozen=True, slots=True)
class _Movement:
    """What a posting does to an account other than the account of its own row."""

    key: tuple[UUID, UUID]  # the entry or the row that posts it, and the account that it moves
    account_id: UUID
    direction: str  # as the row of that account would show it
    currency: str
    amount: Decimal
    on: date
    memo: str | None


@dataclass(frozen=True, slots=True)
class _Beside:
    """The bookings that hold the same money as some movements, on the accounts that they move."""

    claims: EntryClaims
    #: (order, movement key, booking, its row) for each booking that the system chose as a stand-in.
    stand_ins: list[tuple[tuple[int, float], tuple[UUID, UUID], JournalEntryLike, UUID]]
    #: The bookings that a person chose, the nearest first.
    persons: dict[tuple[UUID, UUID], list[tuple[tuple[int, float], JournalEntryLike]]]


async def _bookings_beside(
    db: AsyncSession,
    repository: ReconciliationRepository,
    traces: SqlTraceRecordRepository,
    *,
    user_id: UUID,
    movements: Sequence[_Movement],
    candidates: Sequence[JournalEntryLike],
    posting: set[UUID],
    window: timedelta,
) -> _Beside:
    """``posting`` holds the entries or the rows that make the movements: they are not bookings beside them."""
    claims = await repository.load_entry_claims(user_id=user_id, entries=candidates)
    paired = await paired_transfer_entry_ids(db, user_id=user_id)
    # The entries that rows other than these posted, under the account of their row.
    booked: dict[UUID, list[tuple[JournalEntryLike, UUID]]] = {}
    for candidate in candidates:
        source = claims.posted_from.get(str(candidate.id))
        # A booking that another row is matched to stays: voiding it would leave that row without its entry.
        if source is None or str(candidate.id) in claims.matched:
            continue
        if candidate.id not in posting and source[0] not in posting and candidate.id not in paired:
            booked.setdefault(source[1], []).append((candidate, source[0]))

    beside = _Beside(claims=claims, stand_ins=[], persons={})
    chosen: dict[UUID, bool] = {}
    for movement in movements:
        account_id, direction = movement.account_id, movement.direction
        for old, txn_id in booked.get(account_id, []):
            if abs((movement.on - old.entry_date).days) > window.days or movement.amount != entry_bank_side_amount(
                old, direction, currency=movement.currency, account_id=account_id
            ):
                continue
            if old.id not in chosen:
                chosen[old.id] = await _chosen_by_a_person(
                    traces, user_id=user_id, entry=old, txn_id=txn_id, account_id=account_id, direction=direction
                )
            order = closeness(old.entry_date, movement.on, old.memo, movement.memo)
            if chosen[old.id]:
                beside.persons.setdefault(movement.key, []).append((order, old))
            elif _is_stand_in(old, account_id):
                beside.stand_ins.append((order, movement.key, old, txn_id))
    beside.stand_ins.sort(key=lambda item: (item[0], str(item[3]), str(item[1])))
    for found in beside.persons.values():
        found.sort(key=lambda item: (item[0], str(item[1].id)))
    return beside


async def _persons_bookings_in_the_way(
    db: AsyncSession,
    repository: ReconciliationRepository,
    *,
    user_id: UUID,
    movements: Sequence[_Movement],
    beside: _Beside,
    replaced: set[tuple[UUID, UUID]],
    window: timedelta,
) -> dict[tuple[UUID, UUID], JournalEntryLike]:
    """The movements that would move an account a second time, each with the person's booking that holds its money.

    A movement that replaces a stand-in is not one, and neither is a movement that an unbooked row of the account can
    still be: those are two payments. One booking is in the way of one movement.
    """
    spoken_for: set[UUID] = set()
    used: set[UUID] = set()
    in_the_way: dict[tuple[UUID, UUID], JournalEntryLike] = {}
    waiting = [movement for movement in movements if movement.key in beside.persons and movement.key not in replaced]
    for movement in sorted(waiting, key=lambda item: (beside.persons[item.key][0][0], item.on, str(item.key))):
        old = next((entry for _order, entry in beside.persons[movement.key] if entry.id not in used), None)
        if old is None:
            continue
        rows = await _unbooked_rows(
            db,
            repository,
            user_id=user_id,
            account_id=movement.account_id,
            direction=movement.direction,
            currency=movement.currency,
            amount=movement.amount,
            on=movement.on,
            window=window,
        )
        free = next((txn_id for txn_id in rows if txn_id not in spoken_for), None)
        if free is not None:
            spoken_for.add(free)
            continue
        used.add(old.id)
        in_the_way[movement.key] = old
    return in_the_way


async def rows_beside_a_persons_booking(
    db: AsyncSession,
    *,
    user_id: UUID,
    postings: Sequence[tuple[AtomicTransactionView, AccountLike | None]],
    traces: SqlTraceRecordRepository,
) -> set[UUID]:
    """The rows not yet posted whose counter account already holds their money by a person's decision.

    ``postings`` pairs each row with the account that posting it would name. The caller posts such a row to
    Processing instead: its own account moves, and the named account does not move again.
    """
    movements = [
        _Movement(
            key=(txn.id, account.id),
            account_id=account.id,
            direction="IN" if txn.direction == TransactionDirection.OUT else "OUT",
            currency=txn.currency,
            amount=txn.amount,
            on=txn.txn_date,
            memo=txn.description,
        )
        for txn, account in postings
        if account is not None and account.type in _BALANCE_SHEET and account.code != PROCESSING_ACCOUNT_CODE
    ]
    if not movements:
        return set()
    repository = SqlReconciliationRepository(db)
    window = timedelta(days=load_reconciliation_config().date_days)
    candidates = await repository.list_journal_candidates(
        user_id=user_id,
        start_date=min(movement.on for movement in movements) - window,
        end_date=max(movement.on for movement in movements) + window,
        include_transfer_legs=True,
    )
    beside = await _bookings_beside(
        db,
        repository,
        traces,
        user_id=user_id,
        movements=movements,
        candidates=candidates,
        posting={txn.id for txn, _account in postings},
        window=window,
    )
    if not beside.persons:
        return set()
    # Each stand-in takes one movement, as the replacement after posting will.
    replaced: set[tuple[UUID, UUID]] = set()
    taken: set[UUID] = set()
    for _order, key, old, _txn_id in beside.stand_ins:
        if key not in replaced and old.id not in taken:
            replaced.add(key)
            taken.add(old.id)
    in_the_way = await _persons_bookings_in_the_way(
        db,
        repository,
        user_id=user_id,
        movements=movements,
        beside=beside,
        replaced=replaced,
        window=window,
    )
    return {txn_id for txn_id, _account_id in in_the_way}


async def replace_stand_in_bookings(
    db: AsyncSession,
    *,
    user_id: UUID,
    entries: Sequence[JournalEntryLike],
    counter_accounts: Sequence[AccountLike | None],
    traces: SqlTraceRecordRepository,
    refuse: bool = True,
) -> int:
    """After rows were posted: give each other account's stand-in way to the entry that now names that account.

    ``entries`` were just posted from statement rows, against ``counter_accounts``. Where the system booked the row
    of such an account before as income, expense or money in transit, that booking is voided and the row is covered
    by the new entry, so the account holds the money once. Where a person chose the booking, it stays. With
    ``refuse``, for a row that a person posts, the posting is then refused and the caller's transaction changes
    nothing. The system's posting of a statement holds such a row back before it posts
    (``rows_beside_a_persons_booking``) and passes ``refuse=False``. Return the number of rows that changed.
    """
    if not any(account is not None and account.type in _BALANCE_SHEET for account in counter_accounts):
        return 0
    repository = SqlReconciliationRepository(db)
    window = timedelta(days=load_reconciliation_config().date_days)
    dates = [entry.entry_date for entry in entries]
    candidates = await repository.list_journal_candidates(
        user_id=user_id,
        start_date=min(dates) - window,
        end_date=max(dates) + window,
        include_transfer_legs=True,
    )
    posted_ids = {entry.id for entry in entries}
    posted_from = (await repository.load_entry_claims(user_id=user_id, entries=candidates)).posted_from
    new_entries: dict[tuple[UUID, UUID], JournalEntryLike] = {}
    movements: list[_Movement] = []
    for new in (candidate for candidate in candidates if candidate.id in posted_ids):
        source = posted_from.get(str(new.id))
        if source is None:
            continue
        for account_id, direction, currency in _other_sides(new, source[1]):
            amount = entry_bank_side_amount(new, direction, currency=currency, account_id=account_id)
            if amount <= Decimal("0"):
                continue
            movement = _Movement(
                (new.id, account_id), account_id, direction, currency, amount, new.entry_date, new.memo
            )
            new_entries[movement.key] = new
            movements.append(movement)
    beside = await _bookings_beside(
        db,
        repository,
        traces,
        user_id=user_id,
        movements=movements,
        candidates=candidates,
        posting=posted_ids,
        window=window,
    )
    claims = beside.claims

    matches: list[ReconciliationMatch] = []
    replaced: set[UUID] = set()
    replacing: set[tuple[UUID, UUID]] = set()
    for _order, key, old, txn_id in beside.stand_ins:
        new, account_id = new_entries[key], key[1]
        if txn_id in replaced or not claims.is_free(new, account_id, txn_id):
            continue
        # Lock the row before its booking changes. Its own match, if it has one, is the stand-in itself: a row
        # that something else holds keeps what it has.
        held = await repository.claim_transaction_for_decision(txn_id)
        if held is not None and held.journal_entry_ids != [str(old.id)]:
            continue
        replaced.add(txn_id)
        replacing.add(key)
        claims.hold([str(new.id)], account_id)
        if held is not None:
            held.status = ReconciliationStatus.SUPERSEDED
            held.version += 1
            await db.flush()
        reason = "The other account's statement row holds this money"
        await void_journal_entry(db, old.id, reason=reason, user_id=user_id, allow_reconciled=True)
        await void_linked_fx_settlement_entries(db, user_id=user_id, voided_entry_ids=[old.id], reason=reason)
        match = await cover_row(
            db,
            repository=repository,
            user_id=user_id,
            txn_id=txn_id,
            entry=new,
            breakdown={"replaced_entry_id": str(old.id)},
        )
        if held is not None:
            await db.flush()
            held.superseded_by_id = match.id
        matches.append(match)

    if refuse:
        in_the_way = await _persons_bookings_in_the_way(
            db,
            repository,
            user_id=user_id,
            movements=movements,
            beside=beside,
            replaced=replacing,
            window=window,
        )
        moved = {movement.key: movement for movement in movements}
        for key, old in in_the_way.items():
            movement = moved[key]
            names = {line.account_id: line.account.name for line in old.lines if line.account is not None}
            own = names.pop(movement.account_id, "the other account")
            raise ReviewedDispositionError(
                f"Not booked: {movement.amount:.2f} {movement.currency} on {own} of {old.entry_date} is already "
                f"booked by a person's decision, as {', '.join(sorted(names.values()))}. Void that entry first, or if "
                "these are two payments, upload the statement that shows the other one."
            )

    if matches:
        await db.flush()
        await sync_reconciliation_matches_journal_entry_links_batch(db, matches, user_id=user_id)
        logger.info("Stand-in bookings replaced", user_id=str(user_id), rows=len(matches))
    return len(matches)


__all__ = [
    "closeness",
    "cover_row",
    "refuse_money_already_booked",
    "replace_stand_in_bookings",
    "rows_beside_a_persons_booking",
]
