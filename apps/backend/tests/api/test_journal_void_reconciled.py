"""A manual void (the journal page's Void button) of a reconciled entry.

The void reverses the entry and releases every live reconciliation match that rests on it, so no match
keeps claiming a transaction for a void entry.
"""

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.composition import compose_statement_posting_dependencies
from src.config import settings
from src.extraction.extension.statement_posting import auto_approve_parsed_candidate
from src.extraction.orm.statement_summary import BankStatementStatus, StatementSummary
from src.ledger import (
    AccountType,
    JournalEntryStatus,
    ValidationError,
    calculate_account_balance,
    create_transfer_in_entry,
    create_transfer_out_entry,
    find_processing_account,
    get_processing_balance,
    mark_journal_entry_reconciled,
    settle_fx_transfer_pair,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry
from src.reconciliation import ReconciliationStatus, void_entry_releasing_dispositions
from src.reconciliation.orm.reconciliation import ReconciliationMatch
from tests.api._statement_router_fixtures import add_txn, build_statement, create_statement_account

pytestmark = pytest.mark.asyncio


async def _void(client: AsyncClient, entry_id):
    return await client.post(f"/journal-entries/{entry_id}/voidings", json={"reason": "Wrong posting"})


async def _status(db: AsyncSession, model, row_id):
    return await db.scalar(select(model.status).where(model.id == UUID(str(row_id))))


async def _matched_txn_ids(db: AsyncSession) -> set[str]:
    """Rows that a match still claims for the matching run."""
    await db.rollback()
    rows = await db.scalars(
        select(ReconciliationMatch.atomic_txn_id).where(
            ReconciliationMatch.status.notin_((ReconciliationStatus.REJECTED, ReconciliationStatus.SUPERSEDED))
        )
    )
    return {str(row) for row in rows}


async def _run_matching(client: AsyncClient) -> int:
    response = await client.post("/reconciliation/runs", json={})
    assert response.status_code == 200, response.text
    return response.json()["matches_created"]


async def _pending_transfer_entry_ids(client: AsyncClient) -> set[str]:
    response = await client.get("/reconciliation/transfers/pending")
    assert response.status_code == 200, response.text
    return {item["entry_id"] for item in response.json()["items"]}


async def _unmatched_ids(client: AsyncClient) -> set[str]:
    response = await client.get("/reconciliation/unmatched")
    assert response.status_code == 200, response.text
    return {item["id"] for item in response.json()["items"]}


@pytest.mark.old_path
@pytest.mark.uc("UC-26")
async def test_void_of_a_reconciled_transfer_leg_returns_its_transaction_to_unmatched(
    client: AsyncClient, db, test_user, monkeypatch
):
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    user_id = test_user.id
    bank = await create_statement_account(db, user_id, "Void Leg Bank")
    statement = build_statement(user_id, "hash_void_reconciled_leg", 88)
    statement.account_id, statement.opening_balance, statement.closing_balance = (
        bank.id,
        Decimal("100.00"),
        Decimal("70.00"),
    )
    db.add(statement)
    await db.flush()
    txn = await add_txn(
        db,
        statement,
        txn_date=date(2025, 1, 5),
        description="Unlabeled movement",
        amount=Decimal("30.00"),
        direction="OUT",
    )
    bank_id, statement_id, txn_id = bank.id, statement.id, txn.id
    await db.commit()

    corrected = await client.post(
        "/statements/corrections", json={"transaction_id": str(txn_id), "corrected_category": "TRANSFER"}
    )
    approved = await client.post(
        f"/statements/{statement_id}/approvals",
        json={"create_account_if_missing": False, "auto_fill_default_categories": False},
    )
    assert (corrected.status_code, approved.status_code) == (201, 200), approved.text
    listed = await client.get("/journal-entries", params={"status_filter": "reconciled"})
    [leg] = listed.json()["items"]
    match = await db.scalar(select(ReconciliationMatch).where(ReconciliationMatch.atomic_txn_id == txn_id))
    assert match is not None
    match_id = match.id
    assert (match.status, match.journal_entry_ids) == (ReconciliationStatus.ACCEPTED, [leg["id"]])
    processing = await find_processing_account(db, user_id)
    assert processing is not None
    processing_id = processing.id
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("70.00")
    assert await calculate_account_balance(db, processing_id, user_id) == Decimal("30.00")
    assert str(txn_id) not in await _unmatched_ids(client)
    await db.rollback()

    response = await _void(client, leg["id"])

    assert response.status_code == 200, response.text
    await db.rollback()
    assert await _status(db, JournalEntry, leg["id"]) == JournalEntryStatus.VOID
    assert await _status(db, ReconciliationMatch, match_id) == ReconciliationStatus.SUPERSEDED
    # The released match is the whole record of the release: the void adds no second one.
    on_row = select(func.count()).select_from(ReconciliationMatch).where(ReconciliationMatch.atomic_txn_id == txn_id)
    assert await db.scalar(on_row) == 1
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("100.00")
    assert await calculate_account_balance(db, processing_id, user_id) == Decimal("0.00")
    assert str(txn_id) in await _unmatched_ids(client)

    # The next run neither posts the voided leg again nor offers the row the void's own reversal.
    assert await _run_matching(client) == 0
    assert str(txn_id) in await _unmatched_ids(client)

    # A later decision of the person still posts the row.
    recategorised = await client.post(
        "/statements/corrections", json={"transaction_id": str(txn_id), "corrected_category": "DINING"}
    )
    assert recategorised.status_code == 201, recategorised.text
    assert str(txn_id) not in await _unmatched_ids(client)
    await db.rollback()
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("70.00")


@pytest.mark.old_path
@pytest.mark.parametrize("held_by_a_suggestion", [False, True], ids=["no-match", "suggestion"])
async def test_void_of_an_entry_that_approval_posted_is_not_posted_again(
    client: AsyncClient, db, test_user, monkeypatch, held_by_a_suggestion
):
    """Approval posts a row without a match. The void must still stop the run from posting the row again."""
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    user_id = test_user.id
    bank = await create_statement_account(db, user_id, "Void Expense Bank")
    statement = build_statement(user_id, "hash_void_approved_expense", 88)
    statement.account_id, statement.opening_balance, statement.closing_balance = (
        bank.id,
        Decimal("100.00"),
        Decimal("88.00"),
    )
    db.add(statement)
    await db.flush()
    # The description has a transfer keyword, so the run would post a transfer leg for a row that it takes.
    txn = await add_txn(
        db,
        statement,
        txn_date=date(2025, 1, 5),
        description="Transfer fee at cafe",
        amount=Decimal("12.00"),
        direction="OUT",
    )
    bank_id, statement_id, txn_id = bank.id, statement.id, txn.id
    await db.commit()
    corrected = await client.post(
        "/statements/corrections", json={"transaction_id": str(txn_id), "corrected_category": "DINING"}
    )
    approved = await client.post(
        f"/statements/{statement_id}/approvals",
        json={"create_account_if_missing": False, "auto_fill_default_categories": False},
    )
    assert (corrected.status_code, approved.status_code) == (201, 200), approved.text
    await db.rollback()
    entry_id = await db.scalar(select(JournalEntry.id).where(JournalEntry.source_id == txn_id))
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("88.00")
    spend = Account(user_id=user_id, name="Cafe Spend", type=AccountType.EXPENSE, currency="SGD")
    db.add(spend)
    await db.commit()
    spend_id = spend.id

    async def _own_entry(memo: str) -> str:
        """The person's own entry for the same payment."""
        created = await client.post(
            "/journal-entries",
            json={
                "entry_date": "2025-01-05",
                "memo": memo,
                "lines": [
                    {"account_id": str(spend_id), "direction": "DEBIT", "amount": "12.00", "currency": "SGD"},
                    {"account_id": str(bank_id), "direction": "CREDIT", "amount": "12.00", "currency": "SGD"},
                ],
            },
        )
        posted = await client.post(f"/journal-entries/{created.json()['id']}/postings")
        assert posted.status_code == 200, posted.text
        return posted.json()["id"]

    # A suggestion for a second entry can hold the row while its posted entry is voided.
    suggested = await _own_entry("Transfer fee at cafe") if held_by_a_suggestion else None
    if suggested:
        db.add(ReconciliationMatch(atomic_txn_id=txn_id, journal_entry_ids=[suggested], match_score=70))
        await db.commit()

    assert (await _void(client, entry_id)).status_code == 200
    if suggested:
        assert (await _void(client, suggested)).status_code == 200

    assert await _run_matching(client) == 0
    assert str(txn_id) in await _unmatched_ids(client)
    await db.rollback()
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("100.00")

    # The run can still match the row to the entry that the person keeps.
    await _own_entry("Transfer fee at cafe, kept")
    assert await _run_matching(client) == 1
    await db.rollback()
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("88.00")


async def test_void_releases_every_match_that_uses_the_entry_and_no_other(client: AsyncClient, db, test_user):
    user_id = test_user.id
    bank = Account(user_id=user_id, name="Shared Bank", type=AccountType.ASSET, currency="SGD")
    spend = Account(user_id=user_id, name="Shared Spend", type=AccountType.EXPENSE, currency="SGD")
    db.add_all([bank, spend])
    await db.commit()
    bank_id, spend_id = bank.id, spend.id

    async def _entry(amount: str) -> str:
        created = await client.post(
            "/journal-entries",
            json={
                "entry_date": "2025-01-15",
                "memo": f"Manual {amount}",
                "lines": [
                    {"account_id": str(spend_id), "direction": "DEBIT", "amount": amount, "currency": "SGD"},
                    {"account_id": str(bank_id), "direction": "CREDIT", "amount": amount, "currency": "SGD"},
                ],
            },
        )
        assert created.status_code == 201, created.text
        posted = await client.post(f"/journal-entries/{created.json()['id']}/postings")
        assert posted.status_code == 200, posted.text
        return posted.json()["id"]

    shared, sibling, pending_only = await _entry("50.00"), await _entry("20.00"), await _entry("8.00")
    statement = build_statement(user_id, "hash_void_shared_entry", 90)
    statement.account_id = bank_id
    db.add(statement)
    await db.flush()
    matches: dict[str, ReconciliationMatch] = {}
    for key, amount, entry_ids in (
        ("split", "70.00", [shared, sibling]),
        ("also_shared", "50.00", [shared]),
        ("unaccepted", "8.00", [pending_only]),
        ("refused_before", "50.00", [shared]),
    ):
        description = "GIRO bills" if key == "split" else key
        txn = await add_txn(
            db, statement, txn_date=date(2025, 1, 15), description=description, amount=Decimal(amount), direction="OUT"
        )
        matches[key] = ReconciliationMatch(
            id=uuid4(),
            atomic_txn_id=txn.id,
            journal_entry_ids=entry_ids,
            match_score=80,
            status=ReconciliationStatus.PENDING_REVIEW,
            version=1,
        )
    db.add_all(matches.values())
    match_ids = {key: match.id for key, match in matches.items()}
    await db.commit()
    accepted = await client.post(
        "/reconciliation/matches",
        json={"action": "accept", "match_ids": [str(match_ids["split"]), str(match_ids["also_shared"])]},
    )
    refused = await client.patch(f"/reconciliation/matches/{match_ids['refused_before']}", json={"action": "reject"})
    assert (accepted.status_code, refused.status_code) == (200, 200), accepted.text

    async def _match_statuses() -> dict[str, ReconciliationStatus]:
        await db.rollback()
        return {key: await _status(db, ReconciliationMatch, match_id) for key, match_id in match_ids.items()}

    released, kept, waiting = (
        ReconciliationStatus.SUPERSEDED,
        ReconciliationStatus.ACCEPTED,
        ReconciliationStatus.PENDING_REVIEW,
    )
    rejected = ReconciliationStatus.REJECTED
    assert await _match_statuses() == {
        "split": kept,
        "also_shared": kept,
        "unaccepted": waiting,
        "refused_before": rejected,
    }
    assert await _status(db, JournalEntry, shared) == JournalEntryStatus.RECONCILED

    first = await _void(client, shared)

    assert first.status_code == 200, first.text
    assert await _match_statuses() == {
        "split": released,
        "also_shared": released,
        "unaccepted": waiting,
        "refused_before": rejected,
    }
    # Its sibling still holds 20.00 of the split row, so the run must not post that row's 70.00.
    assert await _run_matching(client) == 0
    await db.rollback()
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("-28.00")
    # The other entry of the split stays reconciled, and the same button voids it.
    assert await _status(db, JournalEntry, sibling) == JournalEntryStatus.RECONCILED
    assert (await _void(client, sibling)).status_code == 200

    # A posted entry that only a pending match uses: that match cannot later accept a void entry.
    assert await _status(db, JournalEntry, pending_only) == JournalEntryStatus.POSTED
    assert (await _void(client, pending_only)).status_code == 200
    assert await _match_statuses() == {
        "split": released,
        "also_shared": released,
        "unaccepted": released,
        "refused_before": rejected,
    }
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("0.00")

    repeated = await _void(client, shared)
    assert repeated.status_code == 400, repeated.text


async def test_void_of_an_independent_entry_frees_its_row_but_never_offers_the_reversal(
    client: AsyncClient, db, test_user
):
    """An entry that the person made: the run neither takes the void's reversal nor posts the freed row."""
    user_id = test_user.id
    checking = Account(user_id=user_id, name="Checking", type=AccountType.ASSET, currency="SGD")
    savings = Account(user_id=user_id, name="Savings", type=AccountType.ASSET, currency="SGD")
    db.add_all([checking, savings])
    await db.commit()
    checking_id, savings_id = checking.id, savings.id
    created = await client.post(
        "/journal-entries",
        json={
            "entry_date": "2025-01-15",
            "memo": "Top up jar",
            "lines": [
                {"account_id": str(checking_id), "direction": "DEBIT", "amount": "40.00", "currency": "SGD"},
                {"account_id": str(savings_id), "direction": "CREDIT", "amount": "40.00", "currency": "SGD"},
            ],
        },
    )
    entry_id = created.json()["id"]
    assert (await client.post(f"/journal-entries/{entry_id}/postings")).status_code == 200
    statement = build_statement(user_id, "hash_void_independent_entry", 90)
    statement.account_id = savings_id
    db.add(statement)
    await db.flush()
    txn = await add_txn(
        db,
        statement,
        txn_date=date(2025, 1, 15),
        description="FAST transfer jar",
        amount=Decimal("40.00"),
        direction="OUT",
    )
    match = ReconciliationMatch(atomic_txn_id=txn.id, journal_entry_ids=[entry_id], match_score=80)
    db.add(match)
    await db.flush()
    txn_id, match_id = txn.id, match.id
    await db.commit()
    accepted = await client.patch(f"/reconciliation/matches/{match_id}", json={"action": "accept"})
    assert accepted.status_code == 200, accepted.text

    assert (await _void(client, entry_id)).status_code == 200

    await db.rollback()
    assert await _status(db, ReconciliationMatch, match_id) == ReconciliationStatus.SUPERSEDED
    assert await _run_matching(client) == 0
    assert str(txn_id) not in await _matched_txn_ids(db)


@pytest.mark.old_path
async def test_void_of_one_paired_leg_frees_its_row_for_another_pair(client: AsyncClient, db, test_user):
    """The run paired the wrong rows: after the void, the person can pair the freed row with another one."""
    user_id = test_user.id

    async def _seed_row(name: str, direction: str, description: str) -> tuple[UUID, UUID]:
        bank = await create_statement_account(db, user_id, f"{name} Bank")
        statement = build_statement(user_id, f"hash_void_pair_{name}", 90)
        statement.account_id, statement.status = bank.id, BankStatementStatus.APPROVED
        db.add(statement)
        await db.flush()
        txn = await add_txn(
            db,
            statement,
            txn_date=date(2025, 1, 10),
            description=description,
            amount=Decimal("30.00"),
            direction=direction,
        )
        ids = statement.id, txn.id
        await db.commit()
        return ids

    async def _transfer_checks() -> list[dict]:
        run = await client.post("/reconciliation/consistency-checks/runs", json={"statement_id": str(statement_id)})
        assert run.status_code == 200, run.text
        return [item for item in run.json()["items"] if item["check_type"] == "transfer_pair"]

    statement_id, out_txn = await _seed_row("out", "OUT", "Transfer to savings")
    _, in_txn = await _seed_row("in", "IN", "Transfer from checking")
    # The person ran the checks before the matching run, so one check is still open for these two rows.
    [stale_check] = await _transfer_checks()
    assert await _run_matching(client) == 2
    assert await _pending_transfer_entry_ids(client) == set()
    await db.rollback()
    entry_ids = {
        txn_id: await db.scalar(select(JournalEntry.id).where(JournalEntry.source_id == txn_id))
        for txn_id in (out_txn, in_txn)
    }

    assert (await _void(client, entry_ids[out_txn])).status_code == 200

    # No other account of the book sent the arrival now, so it is money from outside.
    assert await _pending_transfer_entry_ids(client) == set()
    income = await client.get("/reports/income-statement?start_date=2025-01-01&end_date=2025-01-31")
    assert Decimal(income.json()["total_income"]) == Decimal("30.00")
    assert await _run_matching(client) == 0

    # The stale check cannot pair the arrival with the void entry.
    resolved = await client.post(
        f"/reconciliation/consistency-checks/{stale_check['id']}/resolutions", json={"action": "approve"}
    )
    assert resolved.status_code == 200, resolved.text
    income = await client.get("/reports/income-statement?start_date=2025-01-01&end_date=2025-01-31")
    assert Decimal(income.json()["total_income"]) == Decimal("30.00")

    # The freed row is offered to its real counterpart.
    _, real_counterpart = await _seed_row("other", "IN", "Received")
    offered = [set(check["related_txn_ids"]) for check in await _transfer_checks()]
    assert offered == [{str(out_txn), str(real_counterpart)}]


async def test_refused_void_releases_nothing(client: AsyncClient, db, test_user):
    statement = build_statement(test_user.id, "hash_void_refused_draft", 90)
    db.add(statement)
    await db.flush()
    draft = JournalEntry(user_id=test_user.id, entry_date=date(2025, 1, 15), memo="Draft candidate")
    db.add(draft)
    await db.flush()
    txn = await add_txn(
        db, statement, txn_date=date(2025, 1, 15), description="Draft", amount=Decimal("5.00"), direction="OUT"
    )
    match = ReconciliationMatch(atomic_txn_id=txn.id, journal_entry_ids=[str(draft.id)], match_score=80)
    db.add(match)
    await db.flush()
    draft_id, match_id = draft.id, match.id
    await db.commit()

    response = await _void(client, draft_id)

    assert response.status_code == 400, response.text
    await db.rollback()
    assert await _status(db, ReconciliationMatch, match_id) == ReconciliationStatus.PENDING_REVIEW

    # Another user's call is refused and writes nothing, even before its transaction rolls back.
    with pytest.raises(ValidationError, match="does not belong"):
        await void_entry_releasing_dispositions(db, user_id=uuid4(), entry_id=draft_id, reason="Not mine")
    assert await _status(db, ReconciliationMatch, match_id) == ReconciliationStatus.PENDING_REVIEW


async def test_void_of_a_settled_fx_leg_voids_its_settlement(client: AsyncClient, db, test_user):
    user_id = test_user.id
    usd_bank = Account(user_id=user_id, name="USD Checking", type=AccountType.ASSET, currency="USD")
    sgd_bank = Account(user_id=user_id, name="SGD Savings", type=AccountType.ASSET, currency="SGD")
    db.add_all([usd_bank, sgd_bank])
    await db.flush()
    out_leg = await create_transfer_out_entry(
        db,
        user_id=user_id,
        source_account_id=usd_bank.id,
        amount=Decimal("1000.00"),
        txn_date=date(2025, 6, 20),
        description="WIRE OUT",
        currency="USD",
        base_currency="SGD",
        fx_rate=Decimal("1.350000"),
        source_id=uuid4(),
    )
    in_leg = await create_transfer_in_entry(
        db,
        user_id=user_id,
        dest_account_id=sgd_bank.id,
        amount=Decimal("1365.00"),
        txn_date=date(2025, 6, 22),
        description="SGD RECEIPT",
        currency="SGD",
        base_currency="SGD",
        source_id=uuid4(),
    )
    settlement = await settle_fx_transfer_pair(
        db, user_id=user_id, out_entry_id=out_leg.id, in_entry_id=in_leg.id, base_currency="SGD"
    )
    assert settlement is not None
    mark_journal_entry_reconciled(out_leg)
    out_id, settlement_id = out_leg.id, settlement.id
    await db.commit()

    response = await _void(client, out_id)

    assert response.status_code == 200, response.text
    await db.rollback()
    assert await _status(db, JournalEntry, settlement_id) == JournalEntryStatus.VOID
    # Only the arrival leg is still in transit: 1365.00 left Processing for the SGD account.
    assert await get_processing_balance(db, user_id, currency="SGD") == Decimal("-1365.00")


@pytest.mark.old_path
@pytest.mark.parametrize("voided", [False, True], ids=["nothing-voided", "row-voided"])
async def test_automatic_approval_leaves_a_statement_with_a_voided_row_to_the_person(
    client: AsyncClient, db, test_user, monkeypatch, voided
):
    """A re-parse approves a confident statement with nobody deciding. It must not post voided money again."""
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    user_id = test_user.id
    bank = await create_statement_account(db, user_id, "Auto Approve Bank")
    statement = build_statement(user_id, "hash_void_auto_approve", 88)
    statement.account_id, statement.closing_balance = bank.id, Decimal("58.00")
    db.add(statement)
    await db.flush()
    rows = [
        await add_txn(db, statement, txn_date=date(2025, 1, 5), description=name, amount=Decimal(a), direction="OUT")
        for name, a in (("PayNow lunch", "30.00"), ("Cafe", "12.00"))
    ]
    bank_id, statement_id = bank.id, statement.id
    keyword_id, cafe_id = (row.id for row in rows)
    await db.commit()
    made = await client.post("/accounts", json={"name": "Lunches", "type": "EXPENSE", "currency": "SGD"})
    dining = made.json()["id"]
    for txn_id in (keyword_id, cafe_id):
        corrected = await client.post(
            "/statements/corrections", json={"transaction_id": str(txn_id), "corrected_category": "DINING"}
        )
        assert corrected.status_code == 201, corrected.text
    # The person decides one row while the statement is still in review, which posts it.
    decided = await client.post(
        f"/reconciliation/unmatched/{keyword_id}/reviewed-dispositions",
        json={"intent": "expense", "counter_account_id": dining, "category": "DINING", "rationale": "Lunch"},
    )
    assert decided.status_code == 200, decided.text
    if voided:
        entry_id = await db.scalar(select(JournalEntry.id).where(JournalEntry.source_id == keyword_id))
        assert (await _void(client, entry_id)).status_code == 200
    await db.rollback()

    posted = await auto_approve_parsed_candidate(
        db, statement_id, user_id, dependencies=compose_statement_posting_dependencies()
    )
    await db.commit()

    status = await _status(db, StatementSummary, statement_id)
    balance = await calculate_account_balance(db, bank_id, user_id)
    if not voided:
        assert (posted, status, balance) == (1, BankStatementStatus.APPROVED, Decimal("58.00"))
        return
    assert (posted, status, balance) == (0, BankStatementStatus.PARSED, Decimal("0.00"))
    reason = await db.scalar(select(StatementSummary.validation_error).where(StatementSummary.id == statement_id))
    assert reason is not None and "voided" in reason
    # The statement is not stuck: the person can approve it, and that decision posts both rows.
    approved = await client.post(
        f"/statements/{statement_id}/approvals",
        json={"create_account_if_missing": False, "auto_fill_default_categories": False},
    )
    assert approved.status_code == 200, approved.text
    await db.rollback()
    assert await calculate_account_balance(db, bank_id, user_id) == Decimal("58.00")
