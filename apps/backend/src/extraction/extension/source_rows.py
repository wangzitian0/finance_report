"""Step 1 of the books: every line of every reading is a row, and the printed balances stand beside them."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid5

from sqlalchemy import and_, delete, exists, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction.base.shared_days import ListedRow, Listing
from src.extraction.base.source_vocabulary import BankStatementStatus
from src.extraction.extension.brokerage_positions import broker_of
from src.extraction.extension.custody_binding import (
    custody_account_type_for_statement,
    resolve_secondary_currency_custody_account,
)
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.reviewed_statement_envelope import StatementExtractionResultRecord
from src.extraction.orm.source_row import RowPicture, SourceRow
from src.extraction.orm.statement_run import RunKind, RunState, StatementRun
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import AccountType, list_user_accounts

#: The statements whose rows a person can see. Only the approved ones are in the reports.
READ = (BankStatementStatus.PARSED, BankStatementStatus.APPROVED)


@dataclass(frozen=True, slots=True)
class StatementRow:
    """One line of one file."""

    id: UUID
    statement_id: UUID
    # None until the statement has an account.
    account_id: UUID | None
    # The account as the statement prints it.
    account: str
    is_card: bool
    on: date
    money_in: bool
    amount: Decimal
    currency: str
    text: str
    position: int = 0
    balance_after: Decimal | None = None
    # The broker whose statement prints the row. None: it is of a bank or a card.
    broker: str | None = None
    # What a picture in the file says of the row: who is on the other side, and what it was for.
    party: str = ""
    memo: str = ""

    @property
    def picture(self) -> str:
        """What the picture says, in words: ``paid to City League, for team fees``. Empty without one."""
        said = ((f"paid {'by' if self.money_in else 'to'}", self.party), ("for", self.memo))
        return ", ".join(f"{what} {word}" for what, word in said if word)


@dataclass(frozen=True, slots=True)
class PrintedBalance:
    """What a statement prints for one own account. An amount that is owed is below zero."""

    statement_id: UUID
    account_id: UUID
    currency: str
    start: date
    end: date
    opening: Decimal
    closing: Decimal


@dataclass(frozen=True, slots=True)
class StatementFile:
    """What is needed to say which own account a statement is of."""

    statement: StatementSummary
    # Bank or card, as the file itself shows it.
    account_type: AccountType
    # What it shows in its own currency. None: it prints no balances or no dates.
    listing: Listing | None


async def read_statement_files(db: AsyncSession, user_id: UUID) -> list[StatementFile]:
    """The bank and card statements that name their bank and currency, approved or not."""
    await _keep_rows(db, user_id)
    found = (
        await db.execute(
            select(StatementSummary, UploadedDocument.original_filename)
            .outerjoin(UploadedDocument, UploadedDocument.id == StatementSummary.uploaded_document_id)
            .where(StatementSummary.user_id == user_id, StatementSummary.status.in_(READ))
        )
    ).all()
    results = [statement.current_extraction_result_id for statement, _ in found]
    rows: dict[tuple[UUID, str], list[ListedRow]] = defaultdict(list)
    for row in await db.scalars(select(SourceRow).where(SourceRow.result_id.in_(results), SourceRow.amount > 0)):
        amount = row.amount if row.money_in else -row.amount
        rows[(row.statement_id, row.currency)].append(ListedRow(row.id, row.on, amount))
    files = []
    for statement, name in found:
        if not (statement.institution or "").strip() or not statement.currency:
            continue
        balances = {currency: (opening, closing) for currency, opening, closing in _balances(statement)}
        opening, closing = balances.get(statement.currency, (None, None))
        start, end = statement.period_start, statement.period_end
        listing = (
            None
            if None in (opening, closing, start, end)
            else Listing(statement.id, start, end, opening, closing, tuple(rows[(statement.id, statement.currency)]))
        )
        kind = custody_account_type_for_statement(
            institution=statement.institution,
            filename=name,
            opening_balance=opening,
            closing_balance=closing,
            listing=listing,
        )
        files.append(StatementFile(statement, kind, listing))
    return files


async def _keep_rows(db: AsyncSession, user_id: UUID) -> None:
    """Add the rows of each reading that has none yet."""
    readings = (
        await db.execute(
            select(StatementSummary.currency, StatementExtractionResultRecord)
            .join(
                StatementExtractionResultRecord,
                StatementExtractionResultRecord.id == StatementSummary.current_extraction_result_id,
            )
            .where(
                StatementSummary.user_id == user_id,
                StatementSummary.status.in_(READ),
                ~exists().where(SourceRow.result_id == StatementExtractionResultRecord.id),
            )
        )
    ).all()
    rows = [
        {
            "id": uuid5(reading.id, str(position)),
            "user_id": user_id,
            "statement_id": reading.statement_id,
            "result_id": reading.id,
            "position": position,
            "row_date": date.fromisoformat(row["transaction_date"]),
            "money_in": row["direction"] == "IN",
            "amount": Decimal(row["amount"]),
            "currency": row["currency"] or currency,
            "text": row["description"],
            "balance_after": Decimal(row["balance_after"]) if row.get("balance_after") is not None else None,
        }
        for currency, reading in readings
        for position, row in enumerate(reading.payload["transactions"])
    ]
    for start in range(0, len(rows), 1000):
        await db.execute(insert(SourceRow.__table__).values(rows[start : start + 1000]).on_conflict_do_nothing())


def _balances(statement: StatementSummary) -> list[tuple[str, Decimal | None, Decimal | None]]:
    each = [(b.currency.code, b.opening.amount, b.closing.amount) for b in statement.typed_currency_balances()]
    # One entry alone stands where the statement's own pair is not complete: it is of another currency.
    if len(each) > 1 or (each and None in (statement.effective_opening_balance(), statement.closing_balance)):
        return each
    return [(statement.currency or "", statement.effective_opening_balance(), statement.closing_balance)]


async def read_statement_rows(
    db: AsyncSession, user_id: UUID, *, statuses: Collection[BankStatementStatus] = (BankStatementStatus.APPROVED,)
) -> tuple[list[StatementRow], list[PrintedBalance]]:
    """All rows of the statements of these states, and what those that have an account print as its balances."""
    await _keep_rows(db, user_id)
    statements = {
        statement.id: statement
        for statement in await db.scalars(
            select(StatementSummary).where(StatementSummary.user_id == user_id, StatementSummary.status.in_(statuses))
        )
    }
    results = [statement.current_extraction_result_id for statement in statements.values()]
    stored = list(await db.scalars(select(SourceRow).where(SourceRow.result_id.in_(results), SourceRow.amount > 0)))
    pictures = {
        picture.row_id: picture
        for picture in await db.scalars(select(RowPicture).join(SourceRow).where(SourceRow.result_id.in_(results)))
    }
    currencies: dict[UUID, set[str]] = defaultdict(set)
    for row in stored:
        currencies[row.statement_id].add(row.currency)

    accounts = {account.id: account for account in await list_user_accounts(db, user_id)}
    printed: list[PrintedBalance] = []
    own: dict[tuple[UUID, str], UUID] = {}
    cards: set[UUID] = set()
    for statement in sorted(statements.values(), key=StatementSummary.chain_sort_key):
        if statement.account_id is None:
            continue
        account = accounts[statement.account_id]
        if account.type is AccountType.LIABILITY:
            cards.add(statement.id)
        balances = _balances(statement)
        for currency in sorted(currencies[statement.id] | {code for code, _, _ in balances}):
            of = account
            if currency != account.currency:
                of = await resolve_secondary_currency_custody_account(
                    db, statement=statement, user_id=user_id, currency=currency, account_type=account.type
                )
            own[(statement.id, currency)] = of.id
        printed += [
            PrintedBalance(
                statement.id,
                own[(statement.id, currency)],
                currency,
                statement.period_start,
                statement.period_end,
                opening,
                closing,
            )
            for currency, opening, closing in balances
            if None not in (opening, closing, statement.period_start, statement.period_end)
        ]
    rows = [
        _row(
            row,
            statements[row.statement_id],
            own.get((row.statement_id, row.currency)),
            row.statement_id in cards,
            picture=pictures.get(row.id),
        )
        for row in stored
    ]
    return rows, printed


def _row(
    row: SourceRow,
    of: StatementSummary,
    account_id: UUID | None,
    is_card: bool = False,
    *,
    picture: RowPicture | None = None,
) -> StatementRow:
    return StatementRow(
        id=row.id,
        statement_id=row.statement_id,
        account_id=account_id,
        account=" ".join(filter(None, (of.institution, of.account_last4))) or "account",
        is_card=is_card,
        on=row.on,
        money_in=row.money_in,
        amount=row.amount,
        currency=row.currency,
        text=row.text,
        position=row.position,
        balance_after=row.balance_after,
        broker=broker_of(of.institution) if (of.extraction_metadata or {}).get("is_brokerage") else None,
        party=picture.party if picture else "",
        memo=picture.memo if picture else "",
    )


async def list_source_rows(db: AsyncSession, user_id: UUID) -> list[StatementRow]:
    """The stored rows of every file that the user can see, the newest reading of each. Writes nothing."""
    found = await db.execute(
        select(SourceRow, StatementSummary, RowPicture)
        .join(StatementSummary, StatementSummary.current_extraction_result_id == SourceRow.result_id)
        .outerjoin(RowPicture, RowPicture.row_id == SourceRow.id)
        .where(StatementSummary.user_id == user_id, StatementSummary.status.in_(READ), SourceRow.amount > 0)
        .order_by(SourceRow.on, SourceRow.statement_id, SourceRow.position)
    )
    return [_row(row, of, of.account_id, picture=picture) for row, of, picture in found]


@dataclass(frozen=True, slots=True)
class EntrySource:
    """The file that an entry of the book is from, and its row. An entry of a printed balance has no row."""

    statement_id: UUID
    filename: str | None
    on: date | None = None
    money_in: bool | None = None
    amount: Decimal | None = None
    currency: str | None = None
    text: str | None = None


async def read_entry_sources(db: AsyncSession, user_id: UUID, source_ids: Collection[UUID]) -> dict[UUID, EntrySource]:
    """What each of these sources of book entries is: a row of a file, or a statement whose balance is printed."""
    rows = {
        row.id: row
        for row in await db.scalars(select(SourceRow).where(SourceRow.user_id == user_id, SourceRow.id.in_(source_ids)))
    }
    statements = {source: rows[source].statement_id if source in rows else source for source in source_ids}
    found = await db.execute(
        select(StatementSummary.id, UploadedDocument.original_filename)
        .outerjoin(UploadedDocument, UploadedDocument.id == StatementSummary.uploaded_document_id)
        .where(StatementSummary.user_id == user_id, StatementSummary.id.in_(set(statements.values())))
    )
    names = {statement_id: name for statement_id, name in found}
    return {
        source: EntrySource(statement_id, names[statement_id], row.on, row.money_in, row.amount, row.currency, row.text)
        if (row := rows.get(source))
        else EntrySource(statement_id, names[statement_id])
        for source, statement_id in statements.items()
        if statement_id in names
    }


async def forget_pictures(db: AsyncSession, statement_id: UUID) -> None:
    """What the pictures of a removed file said goes with it. Its rows stay, as all that was read does."""
    rows = select(SourceRow.id).where(SourceRow.statement_id == statement_id)
    await db.execute(delete(RowPicture).where(RowPicture.row_id.in_(rows)))


async def is_reading_statements(db: AsyncSession, user_id: UUID) -> bool:
    """Whether a run of the user is still to come that asks for the payers itself, so that this one need not.

    A file that is still being read, whose rows are not here yet, or a classify run that nobody claimed yet. A look
    run comes later and asks only when it finds something. A running
    classify run does not count: two that run at the same time would each leave it to the other, and nobody would ask.
    """
    return bool(
        await db.scalar(
            select(
                exists().where(
                    StatementRun.user_id == user_id,
                    or_(
                        and_(StatementRun.state == RunState.REQUESTED, StatementRun.kind != RunKind.LOOK),
                        and_(StatementRun.kind == RunKind.EXTRACT, StatementRun.state == RunState.RUNNING),
                    ),
                )
            )
        )
    )
