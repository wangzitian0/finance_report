"""Money that moves between two accounts of a user is one event, although each account's statement shows a row.

One entry holds the event. The row of one account posts it, and the row of the other account is covered by a match to
it (``phases/counterpart.py``). Code decides what is strict: the same amount and currency, the same account moved the
same way, a date within the matching window, and one row for each side. What the money means was decided by whoever
named the other account in the entry: a person or the model.

The order of the two rows does not matter. When the first row was booked before anything named the other account, its
entry is a stand-in (``base/stand_in.py``). The entry that names it replaces the stand-in.

A person's decision wins over the system. A booking that a person chose is never voided, and a second booking that
would move its account twice is refused.
"""

from __future__ import annotations

from collections.abc import Sequence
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
from src.extraction import AtomicTransactionView, list_effective_atomic_transactions, posted_entry_txn_ids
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


async def replace_stand_in_bookings(
    db: AsyncSession,
    *,
    user_id: UUID,
    entries: Sequence[JournalEntryLike],
    counter_accounts: Sequence[AccountLike | None],
    traces: SqlTraceRecordRepository,
) -> int:
    """After rows were posted: give each other account's stand-in way to the entry that now names that account.

    ``entries`` were just posted from statement rows, against ``counter_accounts``. Where the system booked the row
    of such an account before as income, expense or money in transit, that booking is voided and the row is covered
    by the new entry, so the account holds the money once. Where a person chose the booking, it stays: the posting
    is refused, and the caller's transaction changes nothing. Return the number of rows that changed.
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
    claims = await repository.load_entry_claims(user_id=user_id, entries=candidates)
    paired = await paired_transfer_entry_ids(db, user_id=user_id)
    posted_ids = {entry.id for entry in entries}
    # The entries that rows other than these posted, under the account of their row.
    booked: dict[UUID, list[tuple[JournalEntryLike, UUID]]] = {}
    for candidate in candidates:
        source = claims.posted_from.get(str(candidate.id))
        # A booking that another row is matched to stays: voiding it would leave that row without its entry.
        if source is None or str(candidate.id) in claims.matched:
            continue
        if candidate.id not in posted_ids and candidate.id not in paired:
            booked.setdefault(source[1], []).append((candidate, source[0]))

    pairs: list[tuple[tuple[int, float], str, str, JournalEntryLike, UUID, JournalEntryLike, UUID]] = []
    # New account sides beside which a person's booking of the same money stands.
    contested: dict[tuple[UUID, UUID], tuple[JournalEntryLike, JournalEntryLike, str, str, Decimal]] = {}
    persons: dict[UUID, bool] = {}
    for new in (candidate for candidate in candidates if candidate.id in posted_ids):
        source = claims.posted_from.get(str(new.id))
        if source is None:
            continue
        for account_id, direction, currency in _other_sides(new, source[1]):
            amount = entry_bank_side_amount(new, direction, currency=currency, account_id=account_id)
            if amount <= Decimal("0"):
                continue
            for old, txn_id in booked.get(account_id, []):
                if (
                    abs((new.entry_date - old.entry_date).days) > window.days
                    or entry_bank_side_amount(old, direction, currency=currency, account_id=account_id) != amount
                ):
                    continue
                if old.id not in persons:
                    persons[old.id] = await _chosen_by_a_person(
                        traces,
                        user_id=user_id,
                        entry=old,
                        txn_id=txn_id,
                        account_id=account_id,
                        direction=direction,
                    )
                if persons[old.id]:
                    contested[new.id, account_id] = (new, old, direction, currency, amount)
                elif _is_stand_in(old, account_id):
                    order = closeness(old.entry_date, new.entry_date, old.memo, new.memo)
                    pairs.append((order, str(txn_id), str(new.id), new, account_id, old, txn_id))

    matches: list[ReconciliationMatch] = []
    replaced: set[UUID] = set()
    for *_order, new, account_id, old, txn_id in sorted(pairs, key=lambda pair: pair[:3]):
        if txn_id in replaced or not claims.is_free(new, account_id, txn_id):
            continue
        # Lock the row before its booking changes. Its own match, if it has one, is the stand-in itself: a row
        # that something else holds keeps what it has.
        held = await repository.claim_transaction_for_decision(txn_id)
        if held is not None and held.journal_entry_ids != [str(old.id)]:
            continue
        replaced.add(txn_id)
        contested.pop((new.id, account_id), None)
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

    spoken_for: set[UUID] = set()
    for (_new_id, account_id), (new, old, direction, currency, amount) in contested.items():
        free = [
            txn_id
            for txn_id in await _unbooked_rows(
                db,
                repository,
                user_id=user_id,
                account_id=account_id,
                direction=direction,
                currency=currency,
                amount=amount,
                on=new.entry_date,
                window=window,
            )
            if txn_id not in spoken_for
        ]
        if not free:
            names = {line.account_id: line.account.name for line in old.lines if line.account is not None}
            own = names.pop(account_id, "the other account")
            raise ReviewedDispositionError(
                f"Not booked: {amount:.2f} {currency} on {own} of {old.entry_date} is already booked by a person's "
                f"decision, as {', '.join(sorted(names.values()))}. Void that entry first, or if these are two "
                "payments, upload the statement that shows the other one."
            )
        spoken_for.add(free[0])

    if matches:
        await db.flush()
        await sync_reconciliation_matches_journal_entry_links_batch(db, matches, user_id=user_id)
        logger.info("Stand-in bookings replaced", user_id=str(user_id), rows=len(matches))
    return len(matches)


__all__ = ["closeness", "cover_row", "refuse_money_already_booked", "replace_stand_in_bookings"]
