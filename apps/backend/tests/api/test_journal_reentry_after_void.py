"""Entering something again after its journal entry was voided.

A decision authorizes at most one live entry. A void entry no longer holds the decision, so a person can
enter the same manual entry, category or opening balance again. No approval brings back by itself an entry
that a person voided.
"""

import asyncio
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.extraction.orm.layer2 import AtomicTransaction
from src.ledger import AccountType, JournalEntryStatus, calculate_account_balance, list_opening_positions
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry
from tests.api._statement_router_fixtures import add_txn, build_statement, create_statement_account

pytestmark = pytest.mark.asyncio

APPROVE = {"create_account_if_missing": False, "auto_fill_default_categories": False}


async def _void(client: AsyncClient, entry_id) -> None:
    response = await client.post(f"/journal-entries/{entry_id}/voidings", json={"reason": "Wrong posting"})
    assert response.status_code == 200, response.text


async def _live_entries(db: AsyncSession, *where) -> list[tuple]:
    await db.rollback()
    rows = await db.execute(
        select(JournalEntry.id, JournalEntry.decision_anchor_id).where(
            JournalEntry.status != JournalEntryStatus.VOID, ~JournalEntry.memo.startswith("VOID:"), *where
        )
    )
    return [tuple(row) for row in rows]


@pytest.mark.parametrize("second_note", ["First note", "Another note"], ids=["same-note", "new-note"])
async def test_a_voided_manual_entry_can_be_entered_again(client: AsyncClient, db, test_user, second_note):
    bank = Account(user_id=test_user.id, name="Bank", type=AccountType.ASSET, currency="SGD")
    spend = Account(user_id=test_user.id, name="Dining", type=AccountType.EXPENSE, currency="SGD")
    db.add_all([bank, spend])
    await db.commit()
    user_id, bank_id = test_user.id, bank.id
    lines = [
        {"account_id": str(account.id), "direction": direction, "amount": "5.00", "currency": "SGD"}
        for account, direction in ((spend, "DEBIT"), (bank, "CREDIT"))
    ]

    async def _enter(note: str) -> str:
        body = {"entry_date": "2025-01-05", "memo": "Coffee", "rationale": note, "lines": lines}
        created = await client.post("/journal-entries", json=body)
        assert created.status_code == 201, created.text
        posted = await client.post(f"/journal-entries/{created.json()['id']}/postings")
        assert posted.status_code == 200, posted.text
        return created.json()["id"]

    first = await _enter("First note")
    await _void(client, first)
    await db.rollback()

    second = await _enter(second_note)

    assert second != first
    await db.rollback()
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("-5.00")
    # Again: the second void gets its own reversal, and two void entries do not block a third entry.
    await _void(client, second)
    await db.rollback()
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("0.00")
    third = await _enter(second_note)
    assert third not in {first, second}
    await db.rollback()
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("-5.00")


@pytest.mark.parametrize("status_before", ["posted", "reconciled"])
async def test_a_reversal_entry_cannot_be_voided(client: AsyncClient, db, test_user, status_before):
    bank = Account(user_id=test_user.id, name="Bank", type=AccountType.ASSET, currency="SGD")
    spend = Account(user_id=test_user.id, name="Dining", type=AccountType.EXPENSE, currency="SGD")
    db.add_all([bank, spend])
    await db.commit()
    user_id, bank_id = test_user.id, bank.id
    lines = [
        {"account_id": str(account.id), "direction": direction, "amount": "5.00", "currency": "SGD"}
        for account, direction in ((spend, "DEBIT"), (bank, "CREDIT"))
    ]
    # A memo that only looks like a reversal stays an ordinary entry.
    body = {"entry_date": "2025-01-05", "memo": "VOID: cheque 12", "lines": lines}
    entry_id = (await client.post("/journal-entries", json=body)).json()["id"]
    assert (await client.post(f"/journal-entries/{entry_id}/postings")).status_code == 200
    if status_before == "reconciled":
        entry = await db.get(JournalEntry, UUID(entry_id))
        entry.status = JournalEntryStatus.RECONCILED
        await db.commit()
    assert (await client.get(f"/journal-entries/{entry_id}")).json()["is_reversal"] is False
    voided = await client.post(f"/journal-entries/{entry_id}/voidings", json={"reason": "Wrong posting"})
    reversal_id = voided.json()["id"]
    assert voided.json()["is_reversal"] is True

    again = await client.post(f"/journal-entries/{reversal_id}/voidings", json={"reason": "Undo the void"})

    assert again.status_code == 400, again.text
    assert "reversal" in again.json()["detail"]
    listed = (await client.get("/journal-entries")).json()
    assert {item["id"]: item["is_reversal"] for item in listed["items"]} == {entry_id: False, reversal_id: True}
    assert (await client.get(f"/journal-entries/{reversal_id}")).json()["is_reversal"] is True
    await db.rollback()
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("0.00")


async def test_two_identical_creations_after_a_void_both_answer_with_one_entry(client: AsyncClient, db, test_user):
    bank = Account(user_id=test_user.id, name="Bank", type=AccountType.ASSET, currency="SGD")
    spend = Account(user_id=test_user.id, name="Dining", type=AccountType.EXPENSE, currency="SGD")
    db.add_all([bank, spend])
    await db.commit()
    lines = [
        {"account_id": str(account.id), "direction": direction, "amount": "5.00", "currency": "SGD"}
        for account, direction in ((spend, "DEBIT"), (bank, "CREDIT"))
    ]
    for day in range(1, 6):
        body = {"entry_date": f"2025-01-0{day}", "memo": "Coffee", "rationale": "First note", "lines": lines}
        first = (await client.post("/journal-entries", json=body)).json()["id"]
        assert (await client.post(f"/journal-entries/{first}/postings")).status_code == 200
        await _void(client, first)
        again = {**body, "rationale": "Another note"}

        responses = await asyncio.gather(*(client.post("/journal-entries", json=again) for _ in range(2)))

        assert [r.status_code for r in responses] == [201, 201], [r.text for r in responses]
        assert responses[0].json()["id"] == responses[1].json()["id"]


async def test_a_deleted_draft_can_be_entered_again_with_another_note(client: AsyncClient, db, test_user):
    bank = Account(user_id=test_user.id, name="Bank", type=AccountType.ASSET, currency="SGD")
    spend = Account(user_id=test_user.id, name="Dining", type=AccountType.EXPENSE, currency="SGD")
    db.add_all([bank, spend])
    await db.commit()
    lines = [
        {"account_id": str(account.id), "direction": direction, "amount": "5.00", "currency": "SGD"}
        for account, direction in ((spend, "DEBIT"), (bank, "CREDIT"))
    ]
    body = {"entry_date": "2025-01-05", "memo": "Coffee", "rationale": "First note", "lines": lines}
    first = await client.post("/journal-entries", json=body)
    assert first.status_code == 201, first.text
    assert (await client.delete(f"/journal-entries/{first.json()['id']}")).status_code == 204

    second = await client.post("/journal-entries", json={**body, "rationale": "Another note"})

    assert second.status_code == 201, second.text
    assert second.json()["id"] != first.json()["id"]


async def test_two_live_entries_still_cannot_share_a_decision(client: AsyncClient, db, test_user):
    bank = Account(user_id=test_user.id, name="Bank", type=AccountType.ASSET, currency="SGD")
    spend = Account(user_id=test_user.id, name="Dining", type=AccountType.EXPENSE, currency="SGD")
    db.add_all([bank, spend])
    await db.commit()
    user_id = test_user.id
    lines = [
        {"account_id": str(account.id), "direction": direction, "amount": "5.00", "currency": "SGD"}
        for account, direction in ((spend, "DEBIT"), (bank, "CREDIT"))
    ]
    body = {"entry_date": "2025-01-05", "memo": "Coffee", "lines": lines}
    assert (await client.post("/journal-entries", json=body)).status_code == 201
    [(_, decision_id)] = await _live_entries(db, JournalEntry.memo == "Coffee")
    twin = JournalEntry(
        id=uuid4(),
        user_id=user_id,
        entry_date=date(2025, 1, 5),
        memo="Twin",
        decision_anchor_id=decision_id,
        decision_authority_state="anchored",
    )
    db.add(twin)
    with pytest.raises(IntegrityError):
        await db.commit()
    await db.rollback()


async def _statement(db, user_id, account_id, file_hash, month, opening, closing, description, amount):
    statement = build_statement(user_id, file_hash, 88)
    statement.account_id = account_id
    statement.period_start, statement.period_end = date(2025, month, 1), date(2025, month, 28)
    statement.opening_balance, statement.closing_balance = Decimal(opening), Decimal(closing)
    db.add(statement)
    await db.flush()
    txn = await add_txn(
        db,
        statement,
        txn_date=date(2025, month, 5),
        description=description,
        amount=Decimal(amount),
        direction="OUT",
    )
    ids = statement.id, txn.id
    await db.commit()
    return ids


async def _correct(client: AsyncClient, txn_id, category: str) -> None:
    response = await client.post(
        "/statements/corrections", json={"transaction_id": str(txn_id), "corrected_category": category}
    )
    assert response.status_code == 201, response.text


async def _approve(client: AsyncClient, statement_id) -> None:
    response = await client.post(f"/statements/{statement_id}/approvals", json=APPROVE)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "first_category,in_between",
    [("TRANSFER", "void"), ("TRANSFER", "DINING"), ("DINING", "void")],
    ids=["transfer-void-transfer", "transfer-dining-transfer", "dining-void-dining"],
)
async def test_a_row_can_be_decided_the_same_way_again(
    client: AsyncClient, db, test_user, monkeypatch, first_category, in_between
):
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    user_id = test_user.id
    bank = await create_statement_account(db, user_id, "Re-decide Bank")
    bank_id = bank.id
    statement_id, txn_id = await _statement(
        db, user_id, bank_id, "hash_redecide", 1, "100.00", "70.00", "Unlabeled movement", "30.00"
    )
    await _correct(client, txn_id, first_category)
    await _approve(client, statement_id)
    of_the_row = JournalEntry.source_id == txn_id
    [(entry_id, _)] = await _live_entries(db, of_the_row)
    if in_between == "void":
        await _void(client, entry_id)
    else:
        await _correct(client, txn_id, in_between)
    await db.rollback()

    await _correct(client, txn_id, first_category)

    [(again_id, _)] = await _live_entries(db, of_the_row)
    assert again_id != entry_id
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("70.00")


async def test_a_run_posted_leg_can_be_voided_and_then_approved(client: AsyncClient, db, test_user, monkeypatch):
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    user_id = test_user.id
    bank = await create_statement_account(db, user_id, "Run Leg Bank")
    bank_id = bank.id
    statement_id, txn_id = await _statement(
        db, user_id, bank_id, "hash_run_leg", 1, "100.00", "70.00", "Transfer to savings", "30.00"
    )
    run = await client.post("/reconciliation/runs", json={})
    assert run.json()["matches_created"] == 1, run.text
    [(leg_id, _)] = await _live_entries(db, JournalEntry.source_id == txn_id)
    await _void(client, leg_id)

    await _correct(client, txn_id, "TRANSFER")
    await _approve(client, statement_id)

    assert len(await _live_entries(db, JournalEntry.source_id == txn_id)) == 1
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("70.00")


@pytest.mark.parametrize("set_again_by_hand", [False, True], ids=["stays-removed", "set-again-by-user"])
async def test_a_voided_opening_balance_is_only_set_again_by_the_user(
    client: AsyncClient, db, test_user, monkeypatch, set_again_by_hand
):
    """The next statement is approved either way. Approval does not post the voided balance again."""
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    user_id = test_user.id
    bank = await create_statement_account(db, user_id, "Opening Bank")
    bank_id = bank.id
    january, january_txn = await _statement(
        db, user_id, bank_id, "hash_opening_jan", 1, "100.00", "70.00", "Lunch", "30.00"
    )
    await _correct(client, january_txn, "DINING")
    await _approve(client, january)
    [(opening_id, _)] = await _live_entries(db, JournalEntry.memo.startswith("Opening balance"))
    await _void(client, opening_id)
    if set_again_by_hand:
        response = await client.post(
            "/accounts/opening-balances", json={"entry_date": "2025-01-01", "balances": {str(bank_id): "100.00"}}
        )
        assert response.status_code == 201, response.text
    february, february_txn = await _statement(
        db, user_id, bank_id, "hash_opening_feb", 2, "70.00", "65.00", "Cafe", "5.00"
    )
    await _correct(client, february_txn, "DINING")

    await _approve(client, february)

    live = await _live_entries(db, JournalEntry.memo.startswith("Opening balance"))
    positions = await list_opening_positions(db, user_id=user_id, as_of=date.max)
    initialized = [(p.amount, p.state) for p in positions if p.account_id == bank_id]
    if set_again_by_hand:
        assert len(live) == 1 and live[0][0] != opening_id
        assert initialized == [(Decimal("100.00"), "authoritative")]
        assert await calculate_account_balance(db, bank_id, user_id) == Decimal("65.00")
    else:
        assert live == [] and initialized == []
        assert await calculate_account_balance(db, bank_id, user_id) == Decimal("-35.00")


async def _openings(db: AsyncSession, user_id, bank_id) -> list[tuple]:
    """The account's current opening positions, as (date, amount)."""
    await db.rollback()
    positions = await list_opening_positions(db, user_id=user_id, as_of=date.max)
    return [(p.effective_date, p.amount) for p in positions if p.account_id == bank_id]


async def _approve_row(client, db, user_id, bank_id, file_hash, month, opening, closing, amount):
    statement_id, txn_id = await _statement(
        db, user_id, bank_id, file_hash, month, opening, closing, f"Row {file_hash}", amount
    )
    await _correct(client, txn_id, "DINING")
    await _approve(client, statement_id)
    return statement_id


async def _account_with_a_voided_opening(client, db, test_user, monkeypatch, month: int):
    """An approved statement of 100 to 70 whose derived opening balance the user voided."""
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    user_id = test_user.id
    bank = await create_statement_account(db, user_id, "Voided Opening Bank")
    bank_id = bank.id
    statement_id = await _approve_row(client, db, user_id, bank_id, "hash_main", month, "100.00", "70.00", "30.00")
    [(opening_id, _)] = await _live_entries(db, JournalEntry.memo.startswith("Opening balance"))
    await _void(client, opening_id)
    return user_id, bank_id, statement_id


async def _set_opening(client: AsyncClient, bank_id, on: str, amount: str) -> None:
    response = await client.post(
        "/accounts/opening-balances", json={"entry_date": on, "balances": {str(bank_id): amount}}
    )
    assert response.status_code == 201, response.text


async def test_an_opening_set_on_a_later_day_is_not_replaced_by_the_voided_one(
    client: AsyncClient, db, test_user, monkeypatch
):
    user_id, bank_id, january = await _account_with_a_voided_opening(client, db, test_user, monkeypatch, 1)
    await _set_opening(client, bank_id, "2025-01-03", "120.00")

    await _approve(client, january)
    await _approve_row(client, db, user_id, bank_id, "hash_next", 2, "70.00", "65.00", "5.00")

    assert await _openings(db, user_id, bank_id) == [(date(2025, 1, 3), Decimal("120.00"))]
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("85.00")


async def test_removing_an_earlier_statement_does_not_bring_back_a_voided_opening(
    client: AsyncClient, db, test_user, monkeypatch
):
    user_id, bank_id, _ = await _account_with_a_voided_opening(client, db, test_user, monkeypatch, 2)
    earlier = await _approve_row(client, db, user_id, bank_id, "hash_earlier", 1, "110.00", "100.00", "10.00")
    assert await _openings(db, user_id, bank_id) == [(date(2025, 1, 1), Decimal("110.00"))]

    assert (await client.delete(f"/statements/{earlier}")).status_code == 204

    assert await _openings(db, user_id, bank_id) == []
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("-30.00")


async def test_a_later_statement_opening_does_not_outlive_the_earlier_statement(
    client: AsyncClient, db, test_user, monkeypatch
):
    """An opening derived from February must not stay once January, which precedes it, is back."""
    user_id, bank_id, january = await _account_with_a_voided_opening(client, db, test_user, monkeypatch, 1)
    assert (await client.delete(f"/statements/{january}")).status_code == 204
    await _approve_row(client, db, user_id, bank_id, "hash_feb", 2, "70.00", "65.00", "5.00")
    assert await _openings(db, user_id, bank_id) == [(date(2025, 2, 1), Decimal("70.00"))]

    await _approve_row(client, db, user_id, bank_id, "hash_again", 1, "100.00", "70.00", "30.00")

    assert await _openings(db, user_id, bank_id) == []
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("-35.00")


async def test_an_opening_that_the_user_set_again_is_derived_again_later(
    client: AsyncClient, db, test_user, monkeypatch
):
    """The user's last word on this opening was to set it, so a later upload derives it."""
    user_id, bank_id, main = await _account_with_a_voided_opening(client, db, test_user, monkeypatch, 2)
    await _set_opening(client, bank_id, "2025-02-01", "100.00")
    earlier = await _approve_row(client, db, user_id, bank_id, "hash_earlier", 1, "110.00", "100.00", "10.00")
    for statement_id in (earlier, main):
        assert (await client.delete(f"/statements/{statement_id}")).status_code == 204
    assert await _openings(db, user_id, bank_id) == []

    await _approve_row(client, db, user_id, bank_id, "hash_again", 2, "100.00", "70.00", "30.00")

    assert await _openings(db, user_id, bank_id) == [(date(2025, 2, 1), Decimal("100.00"))]
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("70.00")


async def _gap_entries(db: AsyncSession) -> list[tuple]:
    return await _live_entries(db, JournalEntry.memo.startswith("Unexplained statement gap"))


@pytest.mark.parametrize(
    "entered_by_hand,february_uploaded_again",
    [(False, False), (True, False), (True, True)],
    ids=["left-open", "explained-by-hand", "february-uploaded-again"],
)
async def test_a_voided_gap_adjustment_is_not_posted_again(
    client: AsyncClient, db, test_user, monkeypatch, entered_by_hand, february_uploaded_again
):
    """January closes at 70 and February opens at 60: approval posts the missing 10 as a gap adjustment."""
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    user_id = test_user.id
    bank = await create_statement_account(db, user_id, "Gap Bank")
    bank_id = bank.id
    spend = Account(user_id=user_id, name="Found", type=AccountType.EXPENSE, currency="SGD")
    db.add(spend)
    await db.commit()
    spend_id = spend.id
    statements = {}
    for month, opening, closing, amount in ((1, "100.00", "70.00", "30.00"), (2, "60.00", "55.00", "5.00")):
        statement_id, txn_id = await _statement(
            db, user_id, bank_id, f"hash_gap_{month}", month, opening, closing, "Lunch", amount
        )
        statements[month] = statement_id
        await _correct(client, txn_id, "DINING")
        await _approve(client, statement_id)
    [(gap_id, _)] = await _gap_entries(db)
    await _void(client, gap_id)
    if entered_by_hand:
        lines = [
            {"account_id": str(account), "direction": direction, "amount": "10.00", "currency": "SGD"}
            for account, direction in ((spend_id, "DEBIT"), (bank_id, "CREDIT"))
        ]
        created = await client.post(
            "/journal-entries", json={"entry_date": "2025-02-01", "memo": "The missing 10", "lines": lines}
        )
        assert (await client.post(f"/journal-entries/{created.json()['id']}/postings")).status_code == 200
    if february_uploaded_again:
        assert (await client.delete(f"/statements/{statements[2]}")).status_code == 204
        again, again_txn = await _statement(
            db, user_id, bank_id, "hash_gap_2_again", 2, "60.00", "55.00", "Lunch again", "5.00"
        )
        await _correct(client, again_txn, "DINING")
        await _approve(client, again)
    march, march_txn = await _statement(db, user_id, bank_id, "hash_gap_3", 3, "55.00", "50.00", "Cafe", "5.00")
    await _correct(client, march_txn, "DINING")

    await _approve(client, march)

    assert await _gap_entries(db) == []
    expected = Decimal("50.00") if entered_by_hand else Decimal("60.00")
    assert await calculate_account_balance(db, bank_id, user_id) == expected


async def test_a_gap_adjustment_that_the_system_replaced_comes_back(client: AsyncClient, db, test_user, monkeypatch):
    """March arrives before February, then February is removed again: the January-March gap returns."""
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    user_id = test_user.id
    bank = await create_statement_account(db, user_id, "Returning Gap Bank")
    bank_id = bank.id
    statements = {}
    for month, opening, closing, amount in (
        (1, "100.00", "70.00", "30.00"),
        (3, "55.00", "50.00", "5.00"),
        (2, "60.00", "55.00", "5.00"),
    ):
        statement_id, txn_id = await _statement(
            db, user_id, bank_id, f"hash_back_{month}", month, opening, closing, "Lunch", amount
        )
        statements[month] = statement_id
        await _correct(client, txn_id, "DINING")
        await _approve(client, statement_id)
    [(with_february, _)] = await _gap_entries(db)

    assert (await client.delete(f"/statements/{statements[2]}")).status_code == 204

    [(returned, _)] = await _gap_entries(db)
    assert returned != with_february
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("50.00")


async def test_a_repeated_approval_posts_no_voided_row(client: AsyncClient, db, test_user, monkeypatch):
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    user_id = test_user.id
    bank = await create_statement_account(db, user_id, "Twice Bank")
    bank_id = bank.id
    statement_id, txn_id = await _statement(db, user_id, bank_id, "hash_twice", 1, "100.00", "70.00", "Lunch", "30.00")
    await _correct(client, txn_id, "DINING")
    await _approve(client, statement_id)
    [(entry_id, _)] = await _live_entries(db, JournalEntry.source_id == txn_id)
    await _void(client, entry_id)

    await _approve(client, statement_id)

    assert await _live_entries(db, JournalEntry.source_id == txn_id) == []
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("100.00")


@pytest.mark.parametrize("second_account", ["Dining", "Travel"], ids=["same-answer", "corrected-answer"])
async def test_a_row_confirmed_in_review_can_be_confirmed_again_after_a_void(
    client: AsyncClient, db, test_user, second_account
):
    bank = await create_statement_account(db, test_user.id, "Confirm Bank")
    accounts = {
        name: Account(user_id=test_user.id, name=name, type=AccountType.EXPENSE, currency="SGD")
        for name in ("Dining", "Travel")
    }
    db.add_all(accounts.values())
    bank_id, user_id = bank.id, test_user.id
    await db.flush()
    ids = {name: str(account.id) for name, account in accounts.items()}
    _statement_id, txn_id = await _statement(
        db, user_id, bank_id, "hash_confirm_again", 1, "100.00", "70.00", "Unlabeled movement", "30.00"
    )

    async def _confirm(account: str) -> str:
        response = await client.post(
            f"/reconciliation/unmatched/{txn_id}/reviewed-dispositions",
            json={"intent": "expense", "counter_account_id": ids[account], "category": account, "rationale": "Receipt"},
        )
        assert response.status_code == 200, response.text
        return response.json()["id"]

    first = await _confirm("Dining")
    await _void(client, first)
    await db.rollback()

    second = await _confirm(second_account)

    assert second != first
    await db.rollback()
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("-30.00")
    live = await _live_entries(db, JournalEntry.source_id == txn_id)
    assert [str(entry_id) for entry_id, _decision in live] == [second]


AUTO_FILL = {"create_account_if_missing": False, "auto_fill_default_categories": True}


async def _approve_with_auto_fill(client: AsyncClient, statement_id) -> None:
    response = await client.post(f"/statements/{statement_id}/approvals", json=AUTO_FILL)
    assert response.status_code == 200, response.text


async def _two_rows_in_review(db: AsyncSession, user_id, file_hash: str) -> tuple:
    """A statement still in review: 30.00 and 12.00 out of an account that opens at 100.00."""
    bank = await create_statement_account(db, user_id, "Fill Bank")
    statement = build_statement(user_id, file_hash, 88)
    statement.account_id = bank.id
    statement.opening_balance, statement.closing_balance = Decimal("100.00"), Decimal("58.00")
    db.add(statement)
    await db.flush()
    rows = [
        await add_txn(db, statement, txn_date=date(2025, 1, 5), description=name, amount=Decimal(a), direction="OUT")
        for name, a in (("Unlabeled movement", "30.00"), ("Cafe", "12.00"))
    ]
    accounts = [
        Account(user_id=user_id, name=name, type=AccountType.EXPENSE, currency="SGD") for name in ("Dining", "Travel")
    ]
    db.add_all(accounts)
    await db.flush()
    ids = bank.id, statement.id, rows[0].id, [str(account.id) for account in accounts]
    await db.commit()
    return ids


async def _every_entry(db: AsyncSession, user_id) -> list[tuple]:
    """All journal entries of the user as (source row, status, is a void reversal)."""
    await db.rollback()
    rows = await db.execute(
        select(JournalEntry.source_id, JournalEntry.status, JournalEntry.memo.startswith("VOID:")).where(
            JournalEntry.user_id == user_id
        )
    )
    return sorted(((source_id, status.value, reversal) for source_id, status, reversal in rows), key=str)


async def _nonzero_balances(db: AsyncSession, user_id) -> dict[str, Decimal]:
    await db.rollback()
    accounts = (await db.execute(select(Account.id, Account.name).where(Account.user_id == user_id))).all()
    balances = {name: await calculate_account_balance(db, account_id, user_id) for account_id, name in accounts}
    return {name: balance for name, balance in balances.items() if balance}


@pytest.mark.parametrize("decided", ["one-account", "split", "split-of-a-categorised-row"])
async def test_auto_fill_leaves_a_voided_row_to_the_person(client: AsyncClient, db, test_user, decided):
    """Default categories would replace the person's void with a guess. The other rows still post."""
    user_id = test_user.id
    _bank_id, statement_id, txn_id, (dining, travel) = await _two_rows_in_review(db, user_id, f"hash_fill_{decided}")
    cafe_id = await db.scalar(select(AtomicTransaction.id).where(AtomicTransaction.description == "Cafe"))
    if decided == "split-of-a-categorised-row":
        # The row also carries a category, which the approval on its own would post.
        await _correct(client, txn_id, "DINING")
    decision = (
        {"intent": "expense", "counter_account_id": dining, "category": "Dining", "rationale": "Receipt"}
        if decided == "one-account"
        else {
            "rationale": "Receipt",
            "legs": [
                {"account_id": dining, "intent": "expense", "amount": "20.00", "category": "Dining"},
                {"account_id": travel, "intent": "expense", "amount": "10.00", "category": "Travel"},
            ],
        }
    )
    reviewed = await client.post(f"/reconciliation/unmatched/{txn_id}/reviewed-dispositions", json=decision)
    assert reviewed.status_code == 200, reviewed.text
    await _void(client, reviewed.json()["id"])
    held = await client.post(f"/statements/{statement_id}/approvals", json=AUTO_FILL)

    assert held.status_code == 409, held.text
    review = (await client.get(f"/statements/{statement_id}/review")).json()
    assert (review["status"], review["validation_error"]) == (
        "parsed",
        "Economic review required: voided_transaction_needs_decision",
    )
    unmatched = (await client.get(f"/reconciliation/unmatched?statement_id={statement_id}")).json()["items"]
    assert [row["id"] for row in unmatched] == [str(txn_id)]
    # The other row is booked. No entry books the voided row, and no opening balance or gap adjustment does.
    entries = await _every_entry(db, user_id)
    reversal_source = next(source for source, _status, reversal in entries if reversal)
    assert entries == sorted(
        [(cafe_id, "posted", False), (txn_id, "void", False), (reversal_source, "posted", True)], key=str
    )
    assert await _nonzero_balances(db, user_id) == {
        "Fill Bank": Decimal("-12.00"),
        "General Expense (SGD)": Decimal("12.00"),
    }

    # The person decides the row again, and the same approval then completes.
    again = await client.post(f"/reconciliation/unmatched/{txn_id}/reviewed-dispositions", json=decision)
    assert again.status_code == 200, again.text
    await _approve_with_auto_fill(client, statement_id)

    assert (await client.get(f"/statements/{statement_id}/review")).json()["validation_error"] is None
    spent = (
        {"Dining": Decimal("30.00")}
        if decided == "one-account"
        else {"Dining": Decimal("20.00"), "Travel": Decimal("10.00")}
    )
    assert await _nonzero_balances(db, user_id) == {
        "Fill Bank": Decimal("58.00"),
        "General Expense (SGD)": Decimal("12.00"),
        "Opening Balance Equity": Decimal("100.00"),
        **spent,
    }


async def test_a_repeated_auto_fill_approval_posts_no_voided_row(client: AsyncClient, db, test_user):
    """The same approval twice: the person voided a row in between, and the second one leaves it out."""
    user_id = test_user.id
    _bank_id, statement_id, txn_id, _ = await _two_rows_in_review(db, user_id, "hash_fill_twice")
    await _approve_with_auto_fill(client, statement_id)
    [(entry_id, _)] = await _live_entries(db, JournalEntry.source_id == txn_id)
    await _void(client, entry_id)
    before = await _every_entry(db, user_id)

    await _approve_with_auto_fill(client, statement_id)

    assert await _every_entry(db, user_id) == before
    assert await _nonzero_balances(db, user_id) == {
        "Fill Bank": Decimal("88.00"),
        "General Expense (SGD)": Decimal("12.00"),
        "Opening Balance Equity": Decimal("100.00"),
    }
    unmatched = (await client.get(f"/reconciliation/unmatched?statement_id={statement_id}")).json()["items"]
    assert [row["id"] for row in unmatched] == [str(txn_id)]


@pytest.mark.parametrize(
    "target,category", [("split", "DINING"), ("card-match", "OTHER_INCOME")], ids=["split-row", "matched-card-row"]
)
async def test_one_category_cannot_replace_a_split_entry(client: AsyncClient, db, test_user, target, category):
    """A correction would void the entry and post the whole amount to one account. It says so and changes nothing."""
    user_id = test_user.id
    bank_id, statement_id, txn_id, (dining, _travel) = await _two_rows_in_review(db, user_id, f"hash_cor_{target}")
    card = Account(user_id=user_id, name="Card", type=AccountType.LIABILITY, currency="SGD")
    db.add(card)
    await db.flush()
    card_id = card.id
    await db.commit()
    reviewed = await client.post(
        f"/reconciliation/unmatched/{txn_id}/reviewed-dispositions",
        json={
            "rationale": "Bank advice",
            "legs": [
                {"account_id": str(card_id), "intent": "card_repayment", "amount": "20.00"},
                {"account_id": dining, "intent": "expense", "amount": "10.00", "category": "Dining"},
            ],
        },
    )
    assert reviewed.status_code == 200, reviewed.text
    await _approve_with_auto_fill(client, statement_id)
    corrected_row = txn_id
    if target == "card-match":
        receipt = build_statement(user_id, "hash_cor_card_receipt", 88)
        receipt.account_id, receipt.institution, receipt.account_last4 = card_id, "Card Issuer", "0001"
        receipt.opening_balance, receipt.closing_balance = Decimal("0.00"), Decimal("20.00")
        db.add(receipt)
        await db.flush()
        row = await add_txn(
            db, receipt, txn_date=date(2025, 1, 5), description="Received", amount=Decimal("20.00"), direction="IN"
        )
        corrected_row, receipt_id = row.id, receipt.id
        await db.commit()
        run = await client.post("/reconciliation/runs", json={})
        assert run.status_code == 200, run.text
        for suggestion in (await client.get("/reconciliation/pending")).json()["items"]:
            accepted = await client.patch(f"/reconciliation/matches/{suggestion['id']}", json={"action": "accept"})
            assert accepted.status_code == 200, accepted.text
        await _approve(client, receipt_id)
    before = await _live_entries(db)

    response = await client.post(
        "/statements/corrections", json={"transaction_id": str(corrected_row), "corrected_category": category}
    )

    assert response.status_code == 409, response.text
    assert "Void the entry in the journal" in response.json()["detail"]
    assert await _live_entries(db) == before
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("58.00")
