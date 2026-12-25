"""Read the statements of a user as ``base/shared_days`` and ``base/account_of_history`` compare them."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping
from datetime import date
from decimal import Decimal
from itertools import combinations
from uuid import UUID, uuid5

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit.money.currency import normalize_currency_code
from src.extraction.base.account_of_history import AnotherAccount, account_of_history, accounts_that_go_on
from src.extraction.base.shared_days import ListedRow, Listing, shared_events
from src.extraction.base.source_vocabulary import BankStatementStatus
from src.extraction.orm.bank_custody_binding import BankCustodyBinding
from src.extraction.orm.reviewed_statement_envelope import StatementExtractionResultRecord
from src.extraction.orm.statement_summary import StatementSummary

#: What a statement shows in each of its currencies. ``None``: it lists rows in it, but not its balances.
ListingByCurrency = Mapping[str, Listing | None]


async def listings_of(
    db: AsyncSession, user_id: UUID, statement_ids: Collection[UUID]
) -> dict[UUID, ListingByCurrency]:
    """What each statement shows. One without a period shows nothing."""
    found: dict[UUID, ListingByCurrency] = {}
    for statement, reading in await db.execute(
        select(StatementSummary, StatementExtractionResultRecord)
        .outerjoin(
            StatementExtractionResultRecord,
            StatementExtractionResultRecord.id == StatementSummary.current_extraction_result_id,
        )
        .where(StatementSummary.user_id == user_id, StatementSummary.id.in_(set(statement_ids)))
    ):
        start, end = statement.period_start, statement.period_end
        if start is None or end is None or reading is None:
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
        for position, row in enumerate(reading.payload["transactions"]):
            amount = Decimal(row["amount"])
            rows[normalize_currency_code(row["currency"] or statement.currency or "")].append(
                ListedRow(
                    uuid5(reading.id, str(position)),
                    date.fromisoformat(row["transaction_date"]),
                    amount if row["direction"] == "IN" else -amount,
                )
            )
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


async def statements_of_one_history(db: AsyncSession, user_id: UUID) -> set[frozenset[UUID]]:
    """The pairs of approved statements of one account that cover the same days and agree on them."""
    by_account: dict[UUID, list[UUID]] = defaultdict(list)
    for account_id, statement_id in await db.execute(
        select(StatementSummary.account_id, StatementSummary.id).where(
            StatementSummary.user_id == user_id,
            StatementSummary.status == BankStatementStatus.APPROVED,
            StatementSummary.account_id.is_not(None),
        )
    ):
        by_account[account_id].append(statement_id)
    listings = await listings_of(db, user_id, [one for several in by_account.values() for one in several])
    return {
        frozenset(pair)
        for several in by_account.values()
        for pair in combinations(several, 2)
        if _agree(listings[pair[0]], listings[pair[1]])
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
