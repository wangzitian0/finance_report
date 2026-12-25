"""Statements of one account often list the same days. Each event is in the reports once.

One history, worked out by hand, is cut into files in several ways. The books must not show how it was cut, in which
order the files came, or that two files word a row differently. May opens at 1000.00:

    08 May  SALARY  +3000.00    31 May  KOPI  -5.00 (twice)    03 June  GROCER  -90.00
    20 May  RENT    -1000.00                                   30 June  INTEREST  +10.00

June closes at 2910.00. Income 3010.00, spending 1100.00.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from itertools import permutations

import pytest
from httpx import AsyncClient
from sqlalchemy import event, select

from src.extraction.extension.shared_days import listings_of
from src.extraction.extension.statement_validation import resolve_statement_transactions
from src.extraction.orm.statement_summary import StatementSummary
from src.reconciliation.orm.reconciliation import ReconciliationMatch
from tests.integration.test_an_entry_must_be_the_same_money import _manual_entry, _run_matching
from tests.integration.test_core_journeys_books import _approve_if_waiting, _flows, _say
from tests.integration.test_core_journeys_books import model_names_rows as model_names_rows
from tests.integration.test_core_journeys_books import model_places_nothing as model_places_nothing
from tests.integration.test_transfers_of_the_whole_book import _a_dollar_is_worth_1_35, _in_transit
from tests.integration.test_user_case_journeys import (
    _account,
    _approve,
    _balances,
    _bank_csv,
    _cash_sections,
    _get,
    _money,
    _upload,
)

pytestmark = [pytest.mark.integration, pytest.mark.uc("UC-15")]

HISTORY = [
    ("2026-05-08", "SALARY", "", "3000.00"),
    ("2026-05-20", "RENT", "1000.00", ""),
    ("2026-05-31", "KOPI", "5.00", ""),
    ("2026-05-31", "KOPI", "5.00", ""),
    ("2026-06-03", "GROCER", "90.00", ""),
    ("2026-06-30", "INTEREST", "", "10.00"),
]
BOOKS = _money("3010.00", "1100.00", "1910.00")
CATEGORIES = {"SALARY": "SALARY", "RENT": "HOUSING", "KOPI": "DINING", "GROCER": "GROCERIES", "INTEREST": "INTEREST"}
CATEGORIES |= {f"{name} REF 7": category for name, category in CATEGORIES.items()}


def _file(start: str, end: str, first: int, last: int, *, worded: str = "") -> bytes:
    """The rows ``first`` to ``last`` of the history, with the balance before the first and after the last."""

    def after(rows: list) -> Decimal:
        return Decimal("1000.00") + sum(Decimal(into or 0) - Decimal(out or 0) for _, _, out, into in rows)

    rows = [(day, name + worded, out, into) for day, name, out, into in HISTORY[first:last]]
    return _bank_csv(start, end, f"{after(HISTORY[:first]):.2f}", f"{after(HISTORY[:last]):.2f}", rows)


MAY = _file("2026-05-01", "2026-05-31", 0, 4)
CUTS = {
    "both-list-the-last-day": [MAY, _file("2026-05-31", "2026-06-30", 2, 6, worded=" REF 7")],
    "the-first-was-saved-during-its-last-day": [
        _file("2026-05-01", "2026-05-31", 0, 3),
        _file("2026-05-31", "2026-06-30", 2, 6, worded=" REF 7"),
    ],
    "a-month-and-the-quarter": [MAY, _file("2026-05-01", "2026-06-30", 0, 6, worded=" REF 7")],
    "the-same-month-twice": [
        MAY,
        _file("2026-05-01", "2026-05-31", 0, 4, worded=" REF 7"),
        _file("2026-06-01", "2026-06-30", 4, 6),
    ],
    "two-months-and-the-quarter": [
        MAY,
        _file("2026-06-01", "2026-06-30", 4, 6),
        _file("2026-05-01", "2026-06-30", 0, 6, worded=" REF 7"),
    ],
    "from-the-middle-of-may": [MAY, _file("2026-05-15", "2026-06-30", 1, 6, worded=" REF 7")],
}
SHARED_DAY = CUTS["both-list-the-last-day"]
GOES_ON = [_file("2026-05-01", "2026-05-31", 0, 3), _file("2026-05-31", "2026-06-30", 3, 6, worded=" REF 7")]


async def _confirm_and_approve(client: AsyncClient, statement: str) -> None:
    """The person confirms that the two equal rows of 31 May are two, and approves."""
    if (await _get(client, f"/statements/{statement}/review"))["status"] != "approved":
        confirmed = await client.post(f"/statements/{statement}/conflict-resolutions", json={})
        assert confirmed.status_code == 200, confirmed.text
    await _approve_if_waiting(client, statement)


async def _post(client: AsyncClient, filename: str, content: bytes, bank: str, account: str) -> str:
    statement = await _upload(client, filename, content, bank, account_id=account)
    await _confirm_and_approve(client, statement)
    return statement


async def _upload_all(client: AsyncClient, files: list[bytes]) -> list[str]:
    account = await _account(client, "DBS Savings", "ASSET")
    return [await _post(client, f"{number}.csv", content, "DBS", account) for number, content in enumerate(files)]


async def _assert_the_history_is_booked_once(client: AsyncClient) -> None:
    assert await _flows(client) == BOOKS
    balances = await _balances(client)
    assert balances["DBS Savings"] == Decimal("2910.00")
    # Nothing is left unexplained, and the day in the middle is right too.
    assert balances.get("Unexplained Statement Gap Equity", Decimal("0")) == Decimal("0")
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-05-31")
    assert Decimal(sheet["total_assets"]) == Decimal("2990.00")
    assert await _cash_sections(client, "2026-05-01", "2026-06-30") == _money("1910.00", "0.00", "0.00")
    [coverage] = (await _get(client, "/statements/coverage?as_of=2026-06-30"))["items"]
    assert coverage["issues"] == [] and Decimal(coverage["latest_confirmed_balance"]) == Decimal("2910.00")


@pytest.mark.parametrize("backwards", [False, True], ids=["in-order", "backwards"])
@pytest.mark.parametrize("cut", CUTS)
async def test_the_books_do_not_show_how_the_history_was_cut(
    client: AsyncClient, model_names_rows, cut: str, backwards: bool
) -> None:
    model_names_rows(CATEGORIES)

    await _upload_all(client, CUTS[cut][:: -1 if backwards else 1])

    await _assert_the_history_is_booked_once(client)


@pytest.mark.old_path
@pytest.mark.parametrize("backwards", [False, True], ids=["in-order", "backwards"])
async def test_the_second_file_goes_on_during_the_last_day_of_the_first(
    client: AsyncClient, model_names_rows, backwards: bool
) -> None:
    """Only the printed balances say that the KOPI of the second file is another one."""
    model_names_rows(CATEGORIES)

    await _upload_all(client, GOES_ON[:: -1 if backwards else 1])

    await _assert_the_history_is_booked_once(client)


@pytest.mark.parametrize("backwards", [False, True], ids=["in-order", "backwards"])
@pytest.mark.parametrize("cut", sorted(CUTS.keys() - {"the-same-month-twice"}))
async def test_files_that_word_the_rows_alike_give_the_same_books(
    client: AsyncClient, model_names_rows, cut: str, backwards: bool
) -> None:
    """A row that both files word alike is stored once. Left out: two equal files."""
    model_names_rows(CATEGORIES)
    alike = [content.replace(b" REF 7", b"") for content in CUTS[cut]]

    await _upload_all(client, alike[:: -1 if backwards else 1])

    await _assert_the_history_is_booked_once(client)


@pytest.mark.parametrize("backwards", [False, True], ids=["in-order", "backwards"])
async def test_two_payments_of_one_amount_stay_two_when_a_file_begins_between_them(
    client: AsyncClient, model_names_rows, backwards: bool
) -> None:
    model_names_rows({**CATEGORIES, "GRAB": "TRANSPORT"})
    last_day = [("2026-05-31", "GRAB", "5.00", ""), ("2026-05-31", "KOPI", "5.00", "")]
    files = [
        _bank_csv("2026-05-01", "2026-05-31", "1000.00", "990.00", last_day),
        _bank_csv("2026-05-31", "2026-06-30", "995.00", "900.00", [last_day[1], ("2026-06-03", "GROCER", "90.00", "")]),
    ]

    await _upload_all(client, files[:: -1 if backwards else 1])

    assert await _flows(client) == _money("0.00", "100.00", "-100.00")
    assert (await _balances(client))["DBS Savings"] == Decimal("900.00")


async def test_a_long_history_costs_no_more_queries_than_a_short_one(
    client: AsyncClient, db_engine, model_names_rows
) -> None:
    """Each month lists the day on which the month before it ends."""
    model_names_rows(CATEGORIES)
    account = await _account(client, "DBS Savings", "ASSET")
    queries: list[int] = []

    def count(*_: object) -> None:
        queries[-1] += 1

    event.listen(db_engine.sync_engine, "before_cursor_execute", count)
    try:
        start, opening = date(2026, 1, 1), 1000
        for _ in range(7):
            end = start + timedelta(days=30)
            rows = [(day.isoformat(), "KOPI", "5.00", "") for day in (start, end)]
            queries.append(0)
            content = _bank_csv(start.isoformat(), end.isoformat(), f"{opening}.00", f"{opening - 10}.00", rows)
            await _post(client, f"{start}.csv", content, "DBS", account)
            start, opening = end, opening - 5
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", count)

    assert (await _balances(client))["DBS Savings"] == Decimal("960.00")
    # The first two still open the account and its opening balance.
    assert max(queries[2:]) <= min(queries[2:]) + 5, queries


async def test_rows_that_auto_fill_took_are_booked_once_too(client: AsyncClient, model_places_nothing) -> None:
    await _upload_all(client, SHARED_DAY)

    await _assert_the_history_is_booked_once(client)


@pytest.mark.no_ledger_journey(
    reason="Both statements are gone at the end, and so are the entries that followed from them"
)
@pytest.mark.parametrize("removed", [(0, 1), (1, 0)], ids=["the-first-goes", "the-second-goes"])
async def test_a_removed_statement_takes_only_what_no_other_one_lists(
    client: AsyncClient, model_names_rows, removed: tuple[int, int]
) -> None:
    model_names_rows(CATEGORIES)
    statements = await _upload_all(client, SHARED_DAY)
    left = {0: _money("3000.00", "1010.00", "1990.00"), 1: _money("10.00", "100.00", "-90.00")}

    assert (await client.delete(f"/statements/{statements[removed[0]]}")).status_code == 204
    assert await _flows(client) == left[removed[1]]
    assert (await _balances(client))["DBS Savings"] == Decimal("2990.00" if removed[1] == 0 else "2910.00")

    assert (await client.delete(f"/statements/{statements[removed[1]]}")).status_code == 204
    assert await _flows(client) == _money("0.00", "0.00", "0.00")
    assert (await _balances(client))["DBS Savings"] == Decimal("0")


async def _row(client: AsyncClient, statement: str, description: str) -> dict:
    rows = (await _get(client, f"/statements/{statement}/review"))["transactions"]
    return next(row for row in rows if row["description"] == description)


async def _spent_on(client: AsyncClient) -> dict[str, Decimal]:
    report = await _get(client, "/reports/income-statement?start_date=2026-01-01&end_date=2026-12-31")
    return {line["name"]: Decimal(line["amount"]) for line in report["expenses"] if Decimal(line["amount"])}


@pytest.mark.parametrize("corrected", [0, 1], ids=["on-the-first", "on-the-second"])
async def test_the_category_that_a_person_gives_counts_on_either_statement(
    client: AsyncClient, model_names_rows, corrected: int
) -> None:
    """The rent is on the statement of May and on the one from the middle of May."""
    model_names_rows(CATEGORIES)
    statements = await _upload_all(client, CUTS["from-the-middle-of-may"])
    before = await _spent_on(client)

    await _say(client, statements[corrected], ["RENT", "RENT REF 7"][corrected], "TRAVEL")

    after = await _spent_on(client)
    [moved_to] = after.keys() - before.keys()
    assert after[moved_to] == Decimal("1000.00") and sum(after.values()) == Decimal("1100.00")
    await _assert_the_history_is_booked_once(client)


async def _void(client: AsyncClient, memo: str) -> None:
    entries = (await _get(client, "/journal-entries?limit=100"))["items"]
    [entry] = [entry for entry in entries if entry["memo"] == memo and entry["status"] != "void"]
    voided = await client.post(f"/journal-entries/{entry['id']}/voidings", json={"reason": "Not right"})
    assert voided.status_code == 200, voided.text


@pytest.mark.old_path
@pytest.mark.parametrize("before_the_second", [True, False], ids=["before-the-second", "after-it"])
async def test_an_event_that_a_person_voided_does_not_come_back_with_another_statement(
    client: AsyncClient, model_names_rows, before_the_second: bool
) -> None:
    model_names_rows(CATEGORIES)
    account = await _account(client, "DBS Savings", "ASSET")
    may, later = CUTS["from-the-middle-of-may"]
    await _post(client, "may.csv", may, "DBS", account)

    if before_the_second:
        await _void(client, "RENT")
    await _post(client, "later.csv", later, "DBS", account)
    if not before_the_second:
        await _void(client, "RENT")

    assert await _flows(client) == _money("3010.00", "100.00", "2910.00")


@pytest.mark.old_path
async def test_the_entry_that_the_books_took_back_waits_for_the_other_statement_to_go(
    client: AsyncClient, model_names_rows
) -> None:
    """A void of it would change nothing now, and lose the rent when the other statement goes."""
    model_names_rows(CATEGORIES)
    statements = await _upload_all(client, CUTS["from-the-middle-of-may"])
    entries = (await _get(client, "/journal-entries?limit=100"))["items"]
    [entry] = [entry for entry in entries if entry["memo"] == "RENT REF 7"]

    refused = await client.post(f"/journal-entries/{entry['id']}/voidings", json={"reason": "Not right"})

    assert refused.status_code == 409 and "Another statement of the account lists this row too" in refused.text
    await _assert_the_history_is_booked_once(client)
    assert (await client.delete(f"/statements/{statements[0]}")).status_code == 204
    assert await _flows(client) == _money("10.00", "1100.00", "-1090.00")
    assert (await _balances(client))["DBS Savings"] == Decimal("2910.00")


@pytest.mark.old_path
async def test_a_person_can_say_that_two_rows_are_two_events(client: AsyncClient, model_names_rows) -> None:
    """It stays so when the row gets another entry, and when another statement comes."""
    model_names_rows(CATEGORIES)
    statements = await _upload_all(client, CUTS["from-the-middle-of-may"])

    await _void(client, "On another statement too: RENT REF 7")
    row = await _row(client, statements[1], "RENT REF 7")
    corrected = await client.post(
        "/statements/corrections", json={"transaction_id": row["id"], "corrected_category": "TRAVEL"}
    )
    assert corrected.status_code == 201, corrected.text
    await _post(
        client,
        "july.csv",
        _bank_csv("2026-07-01", "2026-07-31", "2910.00", "2900.00", [("2026-07-04", "KOPI", "10.00", "")]),
        "DBS",
        await _account_id(client, "DBS Savings"),
    )

    assert await _flows(client) == _money("3010.00", "2110.00", "900.00")


@pytest.mark.old_path
@pytest.mark.parametrize("voided", ["RENT", "RENT REF 7"], ids=["the-first", "the-second"])
async def test_a_void_of_one_of_two_payments_leaves_the_other(
    client: AsyncClient, model_names_rows, voided: str
) -> None:
    """The person said that the two rows are two payments. Now only one of them was a payment."""
    model_names_rows(CATEGORIES)
    statements = await _upload_all(client, CUTS["from-the-middle-of-may"])
    await _void(client, "On another statement too: RENT REF 7")

    await _void(client, voided)

    assert await _flows(client) == _money("3010.00", "1100.00", "1910.00")
    assert (await _balances(client))["DBS Savings"] == Decimal("2910.00")
    # The voided one is decided again, so there are two once more.
    row = await _row(client, statements[voided == "RENT REF 7"], voided)
    decided = await client.post(
        "/statements/corrections", json={"transaction_id": row["id"], "corrected_category": "TRAVEL"}
    )
    assert decided.status_code == 201, decided.text
    assert await _flows(client) == _money("3010.00", "2100.00", "910.00")


@pytest.mark.old_path
async def test_a_refused_approval_books_nothing(client: AsyncClient, model_places_nothing) -> None:
    """The second file holds a row that a person voided. Until they decide it, no other row of that file counts."""
    account = await _account(client, "DBS Savings", "ASSET")
    paid = [("2026-05-31", "KOPI", "5.00", ""), ("2026-05-31", "RENT", "100.00", "")]
    again = [paid[0], ("2026-05-31", "RENT REF 7", "100.00", ""), ("2026-06-03", "GROCER", "90.00", "")]
    await _post(client, "may.csv", _bank_csv("2026-05-01", "2026-05-31", "1000.00", "895.00", paid), "DBS", account)
    await _void(client, "KOPI")
    before = await _flows(client), await _balances(client)
    assert before[0] == _money("0.00", "100.00", "-100.00")
    later = _bank_csv("2026-05-31", "2026-06-30", "1000.00", "805.00", again)
    second = await _upload(client, "later.csv", later, "DBS", account_id=account)

    refused = await _approve(client, second, auto_fill_default_categories=True)

    assert refused.status_code == 409 and "voided_transaction_needs_decision" in refused.text
    assert (await _get(client, f"/statements/{second}/review"))["status"] == "parsed"
    assert (await _flows(client), await _balances(client)) == before
    # The person decides the row, and the same press takes the whole file in.
    kopi = await _row(client, second, "KOPI")
    food = {"counter_account_id": await _account(client, "Food", "EXPENSE"), "category": "Food"}
    decided = await client.post(
        f"/reconciliation/unmatched/{kopi['id']}/reviewed-dispositions",
        json={"intent": "expense", "rationale": "Mine after all", **food},
    )
    assert decided.status_code == 200, decided.text
    await _approve_if_waiting(client, second)
    assert await _flows(client) == _money("0.00", "195.00", "-195.00")
    assert (await _balances(client))["DBS Savings"] == Decimal("805.00")


@pytest.mark.old_path
async def test_a_void_of_a_typed_entry_gives_the_row_its_own_entry_back(client: AsyncClient, model_names_rows) -> None:
    """The first file is booked, the person types the rent in too and matches it with the row of the second file."""
    model_names_rows(CATEGORIES)
    books = {"dbs": await _account(client, "DBS Savings", "ASSET"), "rent": await _account(client, "Rent", "EXPENSE")}
    paid = [("2026-05-08", "RENT", "100.00", "")]
    first = await _post(
        client, "may.csv", _bank_csv("2026-05-01", "2026-05-31", "1000.00", "900.00", paid), "DBS", books["dbs"]
    )
    typed = [("DEBIT", "rent", "100.00"), ("CREDIT", "dbs", "100.00")]
    await _manual_entry(client, books, typed, memo="MY RENT")
    again = _bank_csv("2026-05-01", "2026-06-30", "1000.00", "900.00", [("2026-05-08", "RENT REF 7", "100.00", "")])
    second = await _upload(client, "later.csv", again, "DBS", account_id=books["dbs"])
    await _approve(client, second)
    [suggested] = (await _get(client, "/reconciliation/pending"))["items"]
    accepted = await client.patch(f"/reconciliation/matches/{suggested['id']}", json={"action": "accept"})
    assert accepted.status_code == 200, accepted.text
    await _approve_if_waiting(client, second)
    once = _money("0.00", "100.00", "-100.00")
    assert await _flows(client) == once
    row = await _row(client, first, "RENT")
    correction = {"transaction_id": row["id"], "corrected_category": "TRAVEL"}
    refused = await client.post("/statements/corrections", json=correction)
    assert refused.status_code == 409 and "Void that entry in the journal" in refused.text

    await _void(client, "MY RENT")

    assert await _flows(client) == once
    assert (await _balances(client))["DBS Savings"] == Decimal("900.00")
    # What the refusal advised works now.
    decided = await client.post("/statements/corrections", json=correction)
    assert decided.status_code == 201, decided.text
    assert await _flows(client) == once


@pytest.mark.old_path
@pytest.mark.parametrize("bills", [1, 2])
async def test_a_void_of_a_card_payment_reaches_every_bill_that_lists_it(
    client: AsyncClient, model_places_nothing, bills: int
) -> None:
    """The receipt on the bill rests on the entry of the bank's row. A second bill lists the receipt too."""
    dbs, card = await _account(client, "DBS Savings", "ASSET"), await _account(client, "Citi Card", "LIABILITY")
    paid = _bank_csv("2026-05-01", "2026-05-31", "1000.00", "500.00", [("2026-05-10", "PAID OUT", "500.00", "")])
    bank = await _upload(client, "may.csv", paid, "DBS", account_id=dbs)
    named = await client.post(
        f"/reconciliation/unmatched/{(await _row(client, bank, 'PAID OUT'))['id']}/reviewed-dispositions",
        json={"intent": "card_repayment", "counter_account_id": card, "rationale": "It paid the card"},
    )
    assert named.status_code == 200, named.text
    await _approve_if_waiting(client, bank)
    received = _bank_csv("2026-05-01", "2026-05-31", "700.00", "200.00", [("2026-05-10", "RECEIVED", "", "500.00")])
    bill = await _upload(client, "bill.csv", received, "Citi", account_id=card)
    await _run_matching(client)
    [suggested] = (await _get(client, "/reconciliation/pending"))["items"]
    accepted = await client.patch(f"/reconciliation/matches/{suggested['id']}", json={"action": "accept"})
    assert accepted.status_code == 200, accepted.text
    await _approve_if_waiting(client, bill)
    if bills == 2:
        await _post(client, "bill2.csv", received.replace(b"RECEIVED", b"THANK YOU 9"), "Citi", card)

    await _void(client, "PAID OUT")

    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Citi Card"]) == (Decimal("1000.00"), Decimal("700.00"))
    assert await _flows(client) == _money("0.00", "0.00", "0.00")
    assert await _in_transit(client) == Decimal("0.00")


@pytest.mark.parametrize("bank_file", ["first", "second"])
async def test_a_person_can_take_a_category_of_a_card_payment_back(
    client: AsyncClient, model_names_rows, bank_file: str
) -> None:
    """Two files of the bank and two bills list one payment. The person calls it shopping, and then a payment again."""
    rows = {"PAID OUT": "bank", "FAST CARD 12": "bank", "RECEIVED": "card", "THANK YOU 9": "card"}
    model_names_rows(dict.fromkeys(rows, "CARD_REPAYMENT"))
    accounts = {
        "bank": await _account(client, "DBS Savings", "ASSET"),
        "card": await _account(client, "Citi Card", "LIABILITY"),
    }
    files = {}
    for memo in ("PAID OUT", "RECEIVED", "FAST CARD 12", "THANK YOU 9"):
        out, into, balances = (
            ("500.00", "", ("1000.00", "500.00")) if rows[memo] == "bank" else ("", "500.00", ("700.00", "200.00"))
        )
        content = _bank_csv("2026-05-01", "2026-05-31", *balances, [("2026-05-10", memo, out, into)])
        bank = "DBS" if rows[memo] == "bank" else "Citi"
        files[memo] = await _post(client, f"{memo}.csv", content, bank, accounts[rows[memo]])
    paid = _money("0.00", "0.00", "0.00")
    assert await _flows(client) == paid

    # What the card received is still a payment, from an account that is not in these books.
    shopping = _money("0.00", "500.00", "-500.00")
    await _say(client, files["FAST CARD 12"], "FAST CARD 12", "SHOPPING")
    assert await _flows(client) == shopping
    memo = "PAID OUT" if bank_file == "first" else "FAST CARD 12"
    await _say(client, files[memo], memo, "CARD_REPAYMENT")

    assert await _flows(client) == paid
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Citi Card"]) == (Decimal("500.00"), Decimal("200.00"))
    assert await _in_transit(client) == Decimal("0.00")
    # What was said last counts, also when it is the category again.
    await _say(client, files["PAID OUT"], "PAID OUT", "SHOPPING")
    assert await _flows(client) == shopping


async def _account_id(client: AsyncClient, name: str) -> str:
    return next(item["id"] for item in (await _get(client, "/accounts"))["items"] if item["name"] == name)


@pytest.mark.parametrize("order", permutations(("may", "june", "ocbc")), ids="-".join)
async def test_a_transfer_on_two_statements_of_the_sender_is_one_transfer(
    client: AsyncClient, model_names_rows, order: tuple[str, ...]
) -> None:
    """500.00 leaves DBS on 31 May, on both of its statements, and reaches OCBC on 1 June."""
    model_names_rows({"TO OCBC": "TRANSFER", "FAST TO OCBC": "TRANSFER", "FROM DBS": "OTHER_INCOME"})
    dbs, ocbc = await _account(client, "DBS Savings", "ASSET"), await _account(client, "OCBC Savings", "ASSET")
    sent = ("2026-05-31", "TO OCBC", "500.00", "")
    files = {
        "may": (_bank_csv("2026-05-01", "2026-05-31", "1000.00", "500.00", [sent]), "DBS", dbs),
        "june": (
            _bank_csv("2026-05-31", "2026-06-30", "1000.00", "500.00", [("2026-05-31", "FAST TO OCBC", "500.00", "")]),
            "DBS",
            dbs,
        ),
        "ocbc": (
            _bank_csv("2026-05-01", "2026-06-30", "200.00", "700.00", [("2026-06-01", "FROM DBS", "", "500.00")]),
            "OCBC",
            ocbc,
        ),
    }
    for name in order:
        content, bank, account = files[name]
        await _post(client, f"{name}.csv", content, bank, account)

    assert await _flows(client) == _money("0.00", "0.00", "0.00")
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["OCBC Savings"]) == (Decimal("500.00"), Decimal("700.00"))
    assert await _in_transit(client) == Decimal("0.00")


@pytest.mark.parametrize("corrected", ["TO OCBC", "FAST TO OCBC"], ids=["the-first", "the-second"])
async def test_a_person_names_one_row_of_a_transfer_that_was_matched(
    client: AsyncClient, model_names_rows, corrected: str
) -> None:
    """500.00 is on two statements of DBS, and matched with what came into OCBC. The person says it was spent."""
    model_names_rows({"TO OCBC": "TRANSFER", "FAST TO OCBC": "TRANSFER", "FROM DBS": "TRANSFER"})
    dbs, ocbc = await _account(client, "DBS Savings", "ASSET"), await _account(client, "OCBC Savings", "ASSET")
    statement_of = {}
    for start, end, opening, closing, row, bank, account in (
        ("2026-05-01", "2026-05-31", "1000.00", "500.00", ("2026-05-31", "TO OCBC", "500.00", ""), "DBS", dbs),
        ("2026-05-01", "2026-06-01", "200.00", "700.00", ("2026-06-01", "FROM DBS", "", "500.00"), "OCBC", ocbc),
        ("2026-05-31", "2026-06-30", "1000.00", "500.00", ("2026-05-31", "FAST TO OCBC", "500.00", ""), "DBS", dbs),
    ):
        content = _bank_csv(start, end, opening, closing, [row])
        statement_of[row[1]] = await _post(client, f"{row[1]}.csv", content, bank, account)
    assert await _flows(client) == _money("0.00", "0.00", "0.00")

    await _say(client, statement_of[corrected], corrected, "DINING")

    assert await _flows(client) == _money("0.00", "500.00", "-500.00")
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["OCBC Savings"]) == (Decimal("500.00"), Decimal("700.00"))
    assert await _in_transit(client) == Decimal("0.00")


@pytest.mark.parametrize(
    ("category", "flows"),
    [("TRANSFER", ("0.00", "5.00", "-5.00")), ("DINING", ("0.00", "680.00", "-680.00"))],
)
async def test_the_difference_of_an_exchange_is_booked_while_the_exchange_stands(
    client: AsyncClient, db, model_names_rows, category: str, flows: tuple[str, str, str]
) -> None:
    """680.00 SGD, on two files, bought 500 USD that are worth 675.00. The person names the row of the second file."""
    await _a_dollar_is_worth_1_35(db)
    model_names_rows({"FX OUT": "TRANSFER", "FX OUT REF 7": "TRANSFER", "FX IN": "TRANSFER"})
    sgd = await _account(client, "DBS Savings", "ASSET")
    usd = await client.post("/accounts", json={"name": "Citi Dollars", "type": "ASSET", "currency": "USD"})
    dollars = _bank_csv("2026-03-01", "2026-03-31", "100.00", "600.00", [("2026-03-05", "FX IN", "", "500.00")])
    first, again = (
        _bank_csv(start, end, "1000.00", "320.00", [("2026-03-05", name, "680.00", "")])
        for start, end, name in (("2026-03-01", "2026-03-15", "FX OUT"), ("2026-03-05", "2026-03-31", "FX OUT REF 7"))
    )
    await _post(client, "first.csv", first, "DBS", sgd)
    await _post(client, "dollars.csv", dollars.replace(b"SGD,", b"USD,"), "Citi", usd.json()["id"])
    second = await _post(client, "again.csv", again, "DBS", sgd)
    an_exchange = _money("0.00", "5.00", "-5.00")
    assert (await _in_transit(client), await _flows(client)) == (Decimal("0.00"), an_exchange)

    await _say(client, second, "FX OUT REF 7", category)

    assert (await _in_transit(client), await _flows(client)) == (Decimal("0.00"), _money(*flows))
    # The first file lists the same event, so what the person said stays when the second one goes.
    removed = await client.delete(f"/statements/{second}")
    assert removed.status_code == 204, removed.text
    assert (await _in_transit(client), await _flows(client)) == (Decimal("0.00"), _money(*flows))


async def test_a_card_payment_on_two_statements_of_the_bank_is_paid_once(client: AsyncClient, model_names_rows) -> None:
    model_names_rows({"CARD PAYMENT": "CARD_REPAYMENT", "CITI CARD": "CARD_REPAYMENT", "THANK YOU": "CARD_REPAYMENT"})
    dbs, card = await _account(client, "DBS Savings", "ASSET"), await _account(client, "Citi Card", "LIABILITY")
    may = _bank_csv("2026-05-01", "2026-05-31", "1000.00", "955.00", [("2026-05-31", "CARD PAYMENT", "45.00", "")])
    june = _bank_csv("2026-05-31", "2026-06-30", "1000.00", "955.00", [("2026-05-31", "CITI CARD", "45.00", "")])
    bill = _bank_csv("2026-05-10", "2026-06-09", "45.00", "0.00", [("2026-06-01", "THANK YOU", "", "45.00")])

    for name, content, bank, account in (
        ("may", may, "DBS", dbs),
        ("card", bill, "Citi", card),
        ("june", june, "DBS", dbs),
    ):
        await _post(client, f"{name}.csv", content, bank, account)

    assert await _flows(client) == _money("0.00", "0.00", "0.00")
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Citi Card"]) == (Decimal("955.00"), Decimal("0.00"))
    assert await _in_transit(client) == Decimal("0.00")
    assert await _cash_sections(client, "2026-05-01", "2026-06-30") == _money("0.00", "0.00", "-45.00")


@pytest.mark.parametrize("backwards", [False, True], ids=["in-order", "backwards"])
async def test_two_bills_of_a_card_that_list_the_same_day_owe_it_once(
    client: AsyncClient, model_names_rows, backwards: bool
) -> None:
    """A bill prints what is owed, so a purchase raises its balance."""
    model_names_rows(CATEGORIES)
    card = await _account(client, "Citi Card", "LIABILITY")
    may = _bank_csv("2026-05-01", "2026-05-31", "100.00", "130.00", [("2026-05-31", "KOPI", "30.00", "")])
    june = [("2026-05-31", "KOPI REF 7", "30.00", ""), ("2026-06-03", "GROCER", "90.00", "")]
    bills = [may, _bank_csv("2026-05-31", "2026-06-30", "100.00", "220.00", june)]

    for number, bill in enumerate(bills[:: -1 if backwards else 1]):
        await _post(client, f"{number}.csv", bill, "Citi", card)

    assert await _flows(client) == _money("0.00", "120.00", "-120.00")
    balances = await _balances(client)
    assert balances["Citi Card"] == Decimal("220.00")
    assert balances.get("Unexplained Statement Gap Equity", Decimal("0")) == Decimal("0")


async def test_a_row_that_was_typed_in_by_hand_is_on_neither_statement_twice(
    client: AsyncClient, model_names_rows
) -> None:
    """The first statement finds the entry of the person. The second lists the same row, in other words."""
    model_names_rows({"RENT": "HOUSING", "GIRO LANDLORD": "HOUSING"})
    dbs, rent = await _account(client, "DBS Savings", "ASSET"), await _account(client, "Rent", "EXPENSE")
    books = {"dbs": dbs, "rent": rent}
    await _manual_entry(client, books, [("DEBIT", "rent", "100.00"), ("CREDIT", "dbs", "100.00")], memo="RENT")
    may = _bank_csv("2026-05-01", "2026-05-31", "1000.00", "900.00", [("2026-05-08", "RENT", "100.00", "")])
    await _post(client, "may.csv", may, "DBS", dbs)

    again = _bank_csv("2026-05-01", "2026-06-30", "1000.00", "900.00", [("2026-05-08", "GIRO LANDLORD", "100.00", "")])
    await _post(client, "again.csv", again, "DBS", dbs)

    assert await _flows(client) == _money("0.00", "100.00", "-100.00")
    assert (await _balances(client))["DBS Savings"] == Decimal("900.00")


@pytest.mark.old_path
async def test_one_entry_that_was_typed_in_for_two_rows_stands_for_both(client: AsyncClient, model_names_rows) -> None:
    model_names_rows({"BULK KOPI": "DINING", "BULK KOPI SHOP": "DINING"})
    dbs, food = await _account(client, "DBS Savings", "ASSET"), await _account(client, "Food", "EXPENSE")
    books = {"dbs": dbs, "food": food}
    await _manual_entry(client, books, [("DEBIT", "food", "10.00"), ("CREDIT", "dbs", "10.00")], memo="BULK KOPI")

    for name in ("BULK KOPI", "BULK KOPI SHOP"):
        two = [("2026-05-08", name, "5.00", "")] * 2
        content = _bank_csv("2026-05-01", "2026-05-31", "1000.00", "990.00", two)
        await _post(client, f"{name}.csv", content, "DBS", dbs)

        assert await _flows(client) == _money("0.00", "10.00", "-10.00")
        assert (await _balances(client))["DBS Savings"] == Decimal("990.00")


@pytest.mark.old_path
async def test_a_refund_is_not_matched_with_what_the_books_took_back(client: AsyncClient, model_names_rows) -> None:
    model_names_rows(CATEGORIES)
    account = await _account(client, "DBS Savings", "ASSET")
    for name in ("KOPI", "KOPI REF 7"):
        content = _bank_csv("2026-05-01", "2026-05-31", "1000.00", "995.00", [("2026-05-31", name, "5.00", "")])
        await _post(client, f"{name}.csv", content, "DBS", account)
    refunds = [("2026-06-01", "KOPI REF 7", "", "5.00")] * 2
    june = _bank_csv("2026-06-01", "2026-06-30", "995.00", "1005.00", refunds)
    third = await _upload(client, "june.csv", june, "DBS", account_id=account)

    await _run_matching(client)

    assert (await _get(client, "/reconciliation/pending"))["items"] == []
    for row in (await _get(client, f"/statements/{third}/review"))["transactions"]:
        named = await client.post(
            "/statements/corrections", json={"transaction_id": row["id"], "corrected_category": "OTHER_INCOME"}
        )
        assert named.status_code == 201, named.text
    await _confirm_and_approve(client, third)
    assert (await _balances(client))["DBS Savings"] == Decimal("1005.00")


@pytest.mark.old_path
@pytest.mark.parametrize("approved_first", [True, False], ids=["the-second-is-approved", "the-second-waits"])
async def test_matching_does_not_take_a_row_for_the_other_statements_entry(
    client: AsyncClient, model_names_rows, approved_first: bool
) -> None:
    """Matching runs while the second statement waits. Each statement still answers for its own rows."""
    model_names_rows(CATEGORIES)
    account = await _account(client, "DBS Savings", "ASSET")
    may, later = CUTS["from-the-middle-of-may"]
    first = await _post(client, "may.csv", may, "DBS", account)
    second = await _upload(client, "later.csv", later, "DBS", account_id=account)
    await _run_matching(client)
    if approved_first:
        await _confirm_and_approve(client, second)
        await _assert_the_history_is_booked_once(client)

    removed = await client.delete(f"/statements/{first}")

    assert removed.status_code == 204, removed.text
    await _confirm_and_approve(client, second)
    assert await _flows(client) == _money("10.00", "1100.00", "-1090.00")
    assert (await _balances(client))["DBS Savings"] == Decimal("2910.00")


@pytest.mark.old_path
@pytest.mark.parametrize(
    ("start", "opening", "closing", "spent"),
    [("2026-05-31", "995.00", "985.00", "15.00"), ("2026-05-01", "1000.00", "990.00", "10.00")],
    ids=["it-goes-on-during-that-day", "it-covers-the-month-too"],
)
async def test_matching_does_not_take_a_later_payment_for_an_earlier_one(
    client: AsyncClient, db, model_names_rows, start: str, opening: str, closing: str, spent: str
) -> None:
    """One KOPI when the first file was saved. The second file lists two of that day."""
    model_names_rows(CATEGORIES)
    account = await _account(client, "DBS Savings", "ASSET")
    may = _bank_csv("2026-05-01", "2026-05-31", "1000.00", "995.00", [("2026-05-31", "KOPI", "5.00", "")])
    june = _bank_csv(start, "2026-06-30", opening, closing, [("2026-05-31", "KOPI REF 7", "5.00", "")] * 2)
    await _post(client, "may.csv", may, "DBS", account)
    second = await _upload(client, "june.csv", june, "DBS", account_id=account)
    await _run_matching(client)
    # Which of the two equal rows matching takes depended on their ids, so a right sum alone proves nothing.
    assert (await db.scalars(select(ReconciliationMatch.id))).all() == []

    await _confirm_and_approve(client, second)

    assert await _flows(client) == _money("0.00", spent, f"-{spent}")
    assert (await _balances(client))["DBS Savings"] == Decimal(closing)


PAID_AND_DRANK = [("2026-05-25", "FAST SHOP", "50.00", ""), ("2026-05-25", "KOPI", "5.00", "")]
SAME_DAYS_AGAIN = {
    "the-same-rows": ([("2026-05-25", "FAST SHOP 12", "50.00", ""), ("2026-05-25", "KOPI 7", "5.00", "")], True),
    "a-day-later": ([("2026-05-26", "FAST SHOP 12", "50.00", ""), ("2026-05-25", "KOPI 7", "5.00", "")], False),
    "one-row-missing": ([("2026-05-25", "FAST SHOP 12", "50.00", "")], False),
}


@pytest.mark.old_path
@pytest.mark.parametrize("matching_runs", [True, False], ids=["matching-first", "approval-alone"])
@pytest.mark.parametrize("fills", [True, False], ids=["auto-fill", "plain"])
@pytest.mark.parametrize("category", ["TRANSFER", "GROCERIES"])
@pytest.mark.parametrize(("listed", "agrees"), SAME_DAYS_AGAIN.values(), ids=SAME_DAYS_AGAIN)
async def test_only_an_approval_that_compared_the_statements_books_a_row(
    client: AsyncClient, model_names_rows, listed: list, agrees: bool, category: str, fills: bool, matching_runs: bool
) -> None:
    """The second file covers the same days. Its payment reads like a transfer, which matching could post as one."""
    model_names_rows({"FAST SHOP": category, "KOPI": "DINING"})
    account = await _account(client, "DBS Savings", "ASSET")
    may = _bank_csv("2026-05-01", "2026-05-31", "1000.00", "945.00", PAID_AND_DRANK)
    await _post(client, "may.csv", may, "DBS", account)
    closing = Decimal("1000.00") - sum(Decimal(out) for _, _, out, _ in listed)
    again = _bank_csv("2026-05-01", "2026-05-31", "1000.00", f"{closing:.2f}", listed)
    # Auto-Fill takes the rows that the model is not sure of.
    model_names_rows({"FAST SHOP 12": "GROCERIES", "KOPI 7": "DINING"}, confidence=40 if fills else 95)
    second = await _upload(client, "again.csv", again, "DBS", account_id=account)
    if matching_runs:
        await _run_matching(client)
    booked_once = _money("0.00", "55.00", "-55.00")
    assert await _flows(client) == booked_once
    assert (await _balances(client))["DBS Savings"] == Decimal("945.00")

    if (await _get(client, f"/statements/{second}/review"))["status"] != "approved":
        answer = await _approve(client, second, auto_fill_default_categories=fills)
        assert (answer.status_code == 200) is agrees, answer.text
        assert agrees or "overlaps an approved statement" in answer.text

    assert await _flows(client) == booked_once
    assert (await _balances(client))["DBS Savings"] == Decimal("945.00")


@pytest.mark.old_path
@pytest.mark.parametrize("as_a_batch", [True, False], ids=["batch", "one"])
@pytest.mark.parametrize("bill_first", [True, False], ids=["bill-first", "second-file-first"])
async def test_an_entry_that_is_a_card_payment_too_stays(
    client: AsyncClient, model_places_nothing, bill_first: bool, as_a_batch: bool
) -> None:
    """Two files of the bank list the payment, and the bill of the card rests on the entry of the first one."""
    dbs, card = await _account(client, "DBS Savings", "ASSET"), await _account(client, "Citi Card", "LIABILITY")
    paid = _bank_csv("2026-05-01", "2026-05-31", "1000.00", "500.00", [("2026-05-10", "CARD PAYMENT", "500.00", "")])
    first = await _upload(client, "may.csv", paid, "DBS", account_id=dbs)
    [row] = (await _get(client, f"/statements/{first}/review"))["transactions"]
    named = await client.post(
        f"/reconciliation/unmatched/{row['id']}/reviewed-dispositions",
        json={"intent": "card_repayment", "counter_account_id": card, "rationale": "It paid the card"},
    )
    assert named.status_code == 200, named.text
    await _approve_if_waiting(client, first)
    received = _bank_csv("2026-05-01", "2026-05-31", "700.00", "200.00", [("2026-05-10", "RECEIVED", "", "500.00")])
    bill = await _upload(client, "card.csv", received, "Citi", account_id=card)
    await _run_matching(client)
    [suggestion] = (await _get(client, "/reconciliation/pending"))["items"]
    owed = Decimal("-500.00")

    async def assert_paid_once() -> None:
        balances = await _balances(client)
        assert (balances["DBS Savings"], balances["Citi Card"]) == (Decimal("500.00"), owed)
        assert await _in_transit(client) == Decimal("0")
        assert await _flows(client) == _money("0.00", "0.00", "0.00")

    async def accept_and_approve_the_bill() -> None:
        nonlocal owed
        decision = {"action": "accept"}
        accepted = (
            await client.post("/reconciliation/matches", json={**decision, "match_ids": [suggestion["id"]]})
            if as_a_batch
            else await client.patch(f"/reconciliation/matches/{suggestion['id']}", json=decision)
        )
        assert accepted.status_code == 200, accepted.text
        # The bill is not in the books before its approval. The payment is.
        await assert_paid_once()
        await _approve_if_waiting(client, bill)
        owed = Decimal("200.00")

    if bill_first:
        await accept_and_approve_the_bill()
    second = await _post(client, "again.csv", paid.replace(b"CARD PAYMENT", b"FAST CARD 12"), "DBS", dbs)
    [again] = (await _get(client, f"/statements/{second}/review"))["transactions"]
    if not bill_first:
        bought = {"transaction_id": again["id"], "corrected_category": "SHOPPING"}
        corrected = await client.post("/statements/corrections", json=bought)
        assert corrected.status_code == 201, corrected.text
        assert await _flows(client) == _money("0.00", "500.00", "-500.00")
        await accept_and_approve_the_bill()

    await assert_paid_once()
    # Another category would take the payment off the bill, whichever file the person says it on. That it is a
    # transfer is true, and on the second file it changes nothing.
    for row_id, category, answer in (
        (row["id"], "SHOPPING", 409),
        (row["id"], "TRANSFER", 409),
        (again["id"], "SHOPPING", 409),
        (again["id"], "TRANSFER", 201),
    ):
        corrected = await client.post(
            "/statements/corrections", json={"transaction_id": row_id, "corrected_category": category}
        )
        assert corrected.status_code == answer, corrected.text
        await assert_paid_once()


@pytest.mark.old_path
@pytest.mark.parametrize("fills", [True, False], ids=["auto-fill", "plain"])
async def test_statements_whose_balances_disagree_are_not_joined(
    client: AsyncClient, model_names_rows, fills: bool
) -> None:
    """Equal days and amounts, another balance: a second account of the bank, or a file that is not whole."""
    model_names_rows({"RENT": "HOUSING", "RENT B": "HOUSING"})
    account = await _account(client, "DBS Savings", "ASSET")
    may = _bank_csv("2026-05-01", "2026-05-31", "1000.00", "900.00", [("2026-05-08", "RENT", "100.00", "")])
    await _post(client, "may.csv", may, "DBS", account)
    other = _bank_csv("2026-05-01", "2026-05-31", "7000.00", "6900.00", [("2026-05-08", "RENT B", "100.00", "")])
    model_names_rows({"RENT B": "HOUSING"}, confidence=40 if fills else 95)
    second = await _upload(client, "other.csv", other, "DBS", account_id=account)

    refused = await _approve(client, second, auto_fill_default_categories=fills)

    assert refused.status_code == 400 and "overlaps an approved statement" in refused.text
    assert await _flows(client) == _money("0.00", "100.00", "-100.00")
    assert (await _balances(client))["DBS Savings"] == Decimal("900.00")


@pytest.mark.parametrize("alike", [True, False], ids=["worded-alike", "worded-anew"])
async def test_the_rows_read_for_all_statements_are_those_proved_for_each(
    client, db, model_names_rows, alike: bool
) -> None:
    model_names_rows(CATEGORIES)
    files = [content.replace(b" REF 7", b"") if alike else content for content in CUTS["from-the-middle-of-may"]]
    await _upload_all(client, files)
    statements = list(await db.scalars(select(StatementSummary)))

    listings = await listings_of(db, statements[0].user_id, [statement.id for statement in statements])

    assert len(statements) == 2
    for statement in statements:
        proved = {row.id for row in await resolve_statement_transactions(db, statement)}
        assert {row.row_id for row in listings[statement.id]["SGD"].rows} == proved
        assert len(proved) == len(listings[statement.id]["SGD"].rows) > 0
