"""A run that is going on, and the books (#2994).

While a file is read or classified again, nothing books it and nobody moves it to another account. A parse that
fails leaves a file that is in the books as it is.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from src.composition import compose_statement_posting_dependencies
from src.database import create_session_maker_from_db
from src.extraction import (
    ActiveRunExists,
    BankStatementStatus,
    ParseJob,
    RunActorKind,
    RunHints,
    RunKind,
    RunState,
    RunTrigger,
    TransactionDirection,
    book_read_statement,
    claim_run,
    create_run,
    finish_run,
)
from src.extraction.extension.statement_parsing import handle_parse_failure
from src.extraction.orm.statement_run import StatementRun
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger.orm.journal import JournalEntry
from tests.api._statement_router_fixtures import create_statement_account
from tests.factories import seed_parsed_statement

ROWS = [
    {
        "description": "Salary Jan",
        "amount": Decimal("2500.00"),
        "direction": TransactionDirection.IN,
        "date": date(2026, 1, 5),
    },
    {
        "description": "Rent Jan",
        "amount": Decimal("12.50"),
        "direction": TransactionDirection.OUT,
        "date": date(2026, 1, 6),
    },
]


async def _waiting_statement(db, user):
    """A file that was read and is not in the books yet."""
    seeded = await seed_parsed_statement(
        db,
        user.id,
        institution="DBS",
        original_filename="race.pdf",
        opening_balance=Decimal("1000.00"),
        transactions=ROWS,
    )
    seeded.document.file_path = "statements/race.pdf"
    seeded.statement.account_last4 = "1234"
    seeded.statement.period_start = ROWS[0]["date"]
    seeded.statement.period_end = ROWS[-1]["date"]
    seeded.statement.account_id = (await create_statement_account(db, user.id)).id
    await db.commit()
    return seeded.id


async def _entry_count(db, user_id) -> int:
    return await db.scalar(select(func.count()).select_from(JournalEntry).where(JournalEntry.user_id == user_id))


async def _fresh(db, statement_id) -> StatementSummary:
    return await db.scalar(
        select(StatementSummary).where(StatementSummary.id == statement_id).execution_options(populate_existing=True)
    )


async def _running_run(db, statement_id, user_id):
    run = await create_run(
        db,
        statement_id=statement_id,
        user_id=user_id,
        kind=RunKind.EXTRACT,
        actor_kind=RunActorKind.USER,
        trigger=RunTrigger.RERUN,
        hints=RunHints(),
    )
    await claim_run(db, run.id)
    await db.commit()
    return run.id


async def _book(db, statement_id, user_id, **options) -> None:
    await book_read_statement(
        db, statement_id, user_id, dependencies=compose_statement_posting_dependencies(), **options
    )


async def test_extraction_2994_87_the_account_of_a_file_with_an_active_run_stays(client, db, test_user):
    statement_id = await _waiting_statement(db, test_user)
    account_id = (await _fresh(db, statement_id)).account_id
    run_id = await _running_run(db, statement_id, test_user.id)

    response = await client.patch(f"/statements/{statement_id}", json={"account_id": str(account_id)})

    assert response.status_code == 409, response.text
    assert response.json()["active_run_id"] == str(run_id)
    assert await _entry_count(db, test_user.id) == 0
    assert (await _fresh(db, statement_id)).status is BankStatementStatus.PARSED


async def test_extraction_2994_87_the_booking_with_its_own_run_exempt_still_posts(db, test_user):
    statement_id = await _waiting_statement(db, test_user)
    run_id = await _running_run(db, statement_id, test_user.id)

    await _book(db, statement_id, test_user.id, ignore_run_id=run_id)
    await finish_run(db, run_id)  # The worker ends the run in the same transaction.
    await db.commit()

    assert await _entry_count(db, test_user.id) >= len(ROWS)
    assert (await _fresh(db, statement_id)).status is BankStatementStatus.APPROVED


async def test_extraction_2994_87_the_booking_beside_a_running_run_posts_nothing(db, test_user):
    user_id = test_user.id
    statement_id = await _waiting_statement(db, test_user)
    run_id = await _running_run(db, statement_id, user_id)

    with pytest.raises(ActiveRunExists) as caught:
        await _book(db, statement_id, user_id)
    await db.rollback()

    assert caught.value.active_run_id == run_id
    assert await _entry_count(db, user_id) == 0


async def test_extraction_2994_84_a_parse_failure_leaves_a_file_in_the_books_and_its_entries(db, test_user):
    statement_id = await _waiting_statement(db, test_user)
    await _book(db, statement_id, test_user.id)
    await db.commit()
    entries_before = await _entry_count(db, test_user.id)
    statement = await _fresh(db, statement_id)
    file_hash, error_before = statement.file_hash, statement.validation_error
    run_id = await _running_run(db, statement_id, test_user.id)
    job = ParseJob(
        statement_id=statement_id,
        run_id=run_id,
        filename="race.pdf",
        institution="DBS",
        user_id=test_user.id,
        account_id=None,
        file_hash=file_hash,
        storage_key="statements/race.pdf",
        request_id="req-race",
    )
    maker = create_session_maker_from_db(db)

    async with maker() as session:
        parsed = await session.get(StatementSummary, statement_id)
        await handle_parse_failure(parsed, session, job=job, message="The parse failed.", error_type="ExtractionError")

    after = await _fresh(db, statement_id)
    assert after.status is BankStatementStatus.APPROVED, "a failed parse must not reject a file in the books"
    assert after.validation_error == error_before
    assert await _entry_count(db, test_user.id) == entries_before
    failed = await db.scalar(
        select(StatementRun).where(StatementRun.id == run_id).execution_options(populate_existing=True)
    )
    assert failed.state is RunState.FAILED, "the run still ends as failed"
