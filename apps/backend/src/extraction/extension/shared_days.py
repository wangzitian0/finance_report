"""Read the statements of a user as ``base/shared_days`` and ``base/account_of_history`` compare them."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from itertools import combinations
from uuid import UUID

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.audit.money.currency import normalize_currency_code
from src.extraction.base.account_of_history import AnotherAccount, account_of_history, accounts_that_go_on
from src.extraction.base.shared_days import (
    ListedRow,
    Listing,
    RowsOfEqualEvents,
    rows_of_equal_events,
    shared_events,
)
from src.extraction.base.source_vocabulary import BankStatementStatus, TransactionDirection
from src.extraction.extension.source_document_links import (
    atomic_txn_matches_any_document,
    list_atomic_txn_source_document_ids_batch,
)
from src.extraction.orm.bank_custody_binding import BankCustodyBinding
from src.extraction.orm.layer2 import AtomicTransaction, AtomicTransactionIdentity
from src.extraction.orm.reviewed_statement_envelope import StatementExtractionResultRecord
from src.extraction.orm.statement_summary import StatementSummary

#: What a statement shows in each of its currencies. ``None``: it lists rows in it, but not its balances.
ListingByCurrency = Mapping[str, Listing | None]


async def _rows_of(
    db: AsyncSession, user_id: UUID, statements: Sequence[StatementSummary]
) -> dict[UUID, list[AtomicTransaction]]:
    """The stored rows of each statement's current reading. A statement of which one is missing is left out.

    ``resolve_statement_transactions`` proves this for one statement with many queries. Here it is a few for all.
    """
    documents = {statement.uploaded_document_id for statement in statements if statement.uploaded_document_id}
    stored = list(
        await db.scalars(
            select(AtomicTransaction)
            .where(AtomicTransaction.user_id == user_id, atomic_txn_matches_any_document(list(documents)))
            .order_by(AtomicTransaction.id)
        )
    )
    of_document: dict[UUID, list[AtomicTransaction]] = defaultdict(list)
    documents_of_row = await list_atomic_txn_source_document_ids_batch(db, stored)
    for row in stored:
        for document_id in documents_of_row[row.id]:
            of_document[document_id].append(row)
    names: dict[UUID, set[str]] = defaultdict(set)
    for row_id, *hashes in await db.execute(
        select(
            AtomicTransactionIdentity.atomic_txn_id,
            AtomicTransactionIdentity.identity_hash,
            AtomicTransactionIdentity.legacy_hash,
        ).where(
            AtomicTransactionIdentity.user_id == user_id,
            AtomicTransactionIdentity.atomic_txn_id.in_([row.id for row in stored]),
        )
    ):
        names[row_id].update(hashes)
    results = {statement.current_extraction_result_id for statement in statements} - {None}
    facts = StatementExtractionResultRecord.payload["transactions"]
    readings = {
        result_id: listed
        for result_id, listed in await db.execute(
            select(StatementExtractionResultRecord.id, facts).where(
                StatementExtractionResultRecord.user_id == user_id, StatementExtractionResultRecord.id.in_(results)
            )
        )
    }
    found: dict[UUID, list[AtomicTransaction]] = {}
    for statement in statements:
        rows = of_document[statement.uploaded_document_id] if statement.uploaded_document_id else []
        listed = readings.get(statement.current_extraction_result_id)
        if isinstance(listed, list):
            fact_ids = {fact["fact_id"] for fact in listed}
            rows = [row for row in rows if fact_ids & {row.dedup_hash, *names[row.id]}]
            if len(rows) != len(listed):
                continue
        found[statement.id] = rows
    return found


async def listings_of(
    db: AsyncSession, user_id: UUID, statement_ids: Collection[UUID]
) -> dict[UUID, ListingByCurrency]:
    """What each statement shows. A statement without all of its facts shows nothing."""
    statements = list(
        await db.scalars(
            select(StatementSummary).where(
                StatementSummary.user_id == user_id, StatementSummary.id.in_(set(statement_ids))
            )
        )
    )
    rows_of = await _rows_of(db, user_id, statements)
    found: dict[UUID, ListingByCurrency] = {}
    for statement in statements:
        start, end = statement.period_start, statement.period_end
        if start is None or end is None or statement.id not in rows_of:
            found[statement.id] = {}
            continue
        balances = {
            normalize_currency_code(bucket.currency.code): (bucket.opening.amount, bucket.closing.amount)
            for bucket in statement.typed_currency_balances()
        }
        opening = statement.effective_opening_balance()
        if statement.currency and opening is not None and statement.closing_balance is not None:
            balances[normalize_currency_code(statement.currency)] = (opening, statement.closing_balance)
        rows: dict[str, list[ListedRow]] = defaultdict(list)
        for row in rows_of[statement.id]:
            amount = row.amount if row.direction == TransactionDirection.IN else -row.amount
            rows[normalize_currency_code(row.currency)].append(ListedRow(row.id, row.txn_date, amount))
        found[statement.id] = {
            currency: Listing(statement.id, start, end, *balances[currency], tuple(rows[currency]))
            if currency in balances
            else None
            for currency in {*balances, *rows}
        }
    return found


def _agree(one: ListingByCurrency, other: ListingByCurrency) -> bool:
    """Whether the two show one history in every currency that both list."""
    both = one.keys() & other.keys()
    return bool(both) and all(
        (first := one[currency]) is not None
        and (second := other[currency]) is not None
        and shared_events(first, second) is not None
        for currency in both
    )


async def statements_that_disagree(
    db: AsyncSession, user_id: UUID, statement_id: UUID, others: Collection[UUID]
) -> set[UUID]:
    """Those of the others that do not show the same rows and balances for the days that both cover."""
    listings = await listings_of(db, user_id, {statement_id, *others})
    return {other for other in others if not _agree(listings.get(statement_id, {}), listings.get(other, {}))}


async def _overlapping(db: AsyncSession, user_id: UUID) -> list[list[ListingByCurrency]]:
    """The approved statements whose days another one covers too, by account."""
    other = aliased(StatementSummary)
    statements = (
        await db.execute(
            select(StatementSummary.id, StatementSummary.account_id)
            .where(
                StatementSummary.user_id == user_id,
                StatementSummary.status == BankStatementStatus.APPROVED,
                exists().where(
                    other.user_id == user_id,
                    other.status == BankStatementStatus.APPROVED,
                    other.account_id == StatementSummary.account_id,
                    other.id != StatementSummary.id,
                    other.period_start <= StatementSummary.period_end,
                    other.period_end >= StatementSummary.period_start,
                ),
            )
            .order_by(StatementSummary.period_start, StatementSummary.id)
        )
    ).all()
    if not statements:
        return []
    listings = await listings_of(db, user_id, [statement_id for statement_id, _ in statements])
    of_account: dict[UUID, list[ListingByCurrency]] = defaultdict(list)
    for statement_id, account_id in statements:
        of_account[account_id].append(listings[statement_id])
    return list(of_account.values())


async def rows_on_several_statements(db: AsyncSession, user_id: UUID) -> list[RowsOfEqualEvents]:
    """The rows that more than one approved statement of an account lists."""
    groups: list[RowsOfEqualEvents] = []
    for listings in await _overlapping(db, user_id):
        of_currency: dict[str, list[Listing]] = defaultdict(list)
        for by_currency in listings:
            for currency, listing in by_currency.items():
                if listing is not None:
                    of_currency[currency].append(listing)
        for _, in_one_currency in sorted(of_currency.items()):
            groups += rows_of_equal_events(in_one_currency)
    return groups


async def statements_of_one_history(db: AsyncSession, user_id: UUID) -> set[frozenset[UUID]]:
    """The pairs of approved statements that agree on the days that both cover."""
    return {
        frozenset(listing.statement_id for by_currency in (one, other) for listing in by_currency.values() if listing)
        for listings in await _overlapping(db, user_id)
        for one, other in combinations(listings, 2)
        if _agree(one, other)
    }


async def account_ids_with_statements(db: AsyncSession, user_id: UUID, account_ids: Collection[UUID]) -> set[UUID]:
    """Those of the accounts that hold a statement."""
    found = await db.scalars(
        select(StatementSummary.account_id)
        .where(
            StatementSummary.user_id == user_id,
            StatementSummary.status.in_((BankStatementStatus.PARSED, BankStatementStatus.APPROVED)),
            StatementSummary.account_id.in_(account_ids),
        )
        .distinct()
    )
    return set(found.all())


async def _held_and_waiting(
    db: AsyncSession, *, user_id: UUID, institution: str, currency: str, except_id: UUID | None = None
) -> tuple[dict[UUID, list[Listing]], list[Listing]]:
    """What the statements of an institution show: by account, and of those that no account holds yet."""
    of_institution = [
        (statement_id, account_id)
        for statement_id, account_id in await db.execute(
            select(StatementSummary.id, StatementSummary.account_id)
            .where(
                StatementSummary.user_id == user_id,
                StatementSummary.institution == institution,
                or_(
                    and_(
                        StatementSummary.status.in_((BankStatementStatus.PARSED, BankStatementStatus.APPROVED)),
                        StatementSummary.account_id.is_not(None),
                    ),
                    and_(
                        StatementSummary.status == BankStatementStatus.PARSED, StatementSummary.account_last4.is_(None)
                    ),
                ),
            )
            .order_by(StatementSummary.period_start, StatementSummary.id)
        )
        if statement_id != except_id
    ]
    listings = await listings_of(db, user_id, [statement_id for statement_id, _ in of_institution])
    held: dict[UUID, list[Listing]] = defaultdict(list)
    waiting: list[Listing] = []
    for statement_id, account_id in of_institution:
        listing = listings[statement_id].get(currency)
        if account_id is None:
            waiting += [listing] if listing else []
        else:
            # An account whose statements show no balances stays possible.
            held[account_id] += [listing] if listing else []
    return held, waiting


async def account_it_goes_on_with(
    db: AsyncSession, statement: StatementSummary, account_ids: Collection[UUID]
) -> UUID | AnotherAccount | None:
    """Of the accounts of its institution, the one that a statement without an account number belongs to.

    ``None``: no statement of the institution is on one of the accounts, or this one states no balances.
    """
    currency = normalize_currency_code(statement.currency or "")
    listing = (await listings_of(db, statement.user_id, [statement.id]))[statement.id].get(currency)
    if listing is None or not statement.institution:
        return None
    held, waiting = await _held_and_waiting(
        db,
        user_id=statement.user_id,
        institution=statement.institution,
        currency=currency,
        except_id=statement.id,
    )
    held = {account_id: listings for account_id, listings in held.items() if account_id in account_ids}
    return account_of_history(listing, held, waiting) if held else None


async def is_of_another_account(
    db: AsyncSession, *, user_id: UUID, institution: str, currency: str, account_id: UUID, listing: Listing
) -> bool:
    """Whether a file without an account number cannot be of this account, though it is the only one with a number."""
    held, _ = await _held_and_waiting(db, user_id=user_id, institution=institution, currency=currency)
    return account_of_history(listing, {account_id: held.get(account_id, ())}) is AnotherAccount.NEW


async def unnumbered_account_that_goes_on(
    db: AsyncSession, *, user_id: UUID, institution: str, currency: str, listing: Listing
) -> UUID | None:
    """The account of files without a number that a file with one is certainly of. It is known by the number then."""
    held, _ = await _held_and_waiting(db, user_id=user_id, institution=institution, currency=currency)
    numbered = await db.scalars(select(BankCustodyBinding.account_id).where(BankCustodyBinding.user_id == user_id))
    for account_id in numbered.all():
        held.pop(account_id, None)
    going_on = accounts_that_go_on(listing, held)
    return going_on[0] if len(going_on) == 1 else None
