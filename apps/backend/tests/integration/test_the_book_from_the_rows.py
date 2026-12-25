"""Files of several accounts in, reports out, with the entries worked out from the rows of all files together."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.book.base.categories import CATEGORIES, Category
from src.book.extension import payers
from src.config import settings
from src.extraction import wait_for_parse_tasks
from src.extraction.base.validation import split_multi_account_extraction
from src.extraction.extension import statement_classification_run
from src.extraction.extension.service import ExtractionService
from src.extraction.orm.statement_run import StatementRun
from src.ledger import AccountType
from src.ledger.orm.account import Account
from src.llm import ModelCallFailed, ModelFailureKind
from src.pricing.orm.market_data import FxRate
from tests.api._statement_router_fixtures import approve_reviewed
from tests.api.test_multi_tenant_idor_matrix import _attacker_client
from tests.integration.test_a_deleted_file_comes_back import _pdf_of_two_accounts
from tests.integration.test_core_journeys_books import _flows
from tests.integration.test_files_without_an_account_number import (
    FILES as FILES_OF_TWO_ACCOUNTS,
    MIXED,
    _assert_two_accounts,
    _file,
)
from tests.integration.test_user_case_journeys import _account, _balances, _bank_csv, _get, _money, _say, _upload

pytestmark = [pytest.mark.integration, pytest.mark.uc("UC-11")]

SAYS = {
    "PAY ACME": "SALARY",
    "GROCER": "GROCERIES",
    "CITI CARD PAYMENT": "CARD_REPAYMENT",
    "PAYMENT THANK YOU": "CARD_REPAYMENT",
    "SHOES": "SHOPPING",
    "FX TO USD": "TRANSFER",
    "FX FROM SGD": "TRANSFER",
    "RENT": "HOUSING",
}
# Name, account, and the file. The last day of January is on both bank files, and the bill is paid from the bank.
FILES = {
    "january": (
        "DBS Savings",
        _bank_csv(
            "2026-01-01",
            "2026-01-31",
            "1000.00",
            "1350.00",
            [
                ("2026-01-05", "PAY ACME", "", "500.00"),
                ("2026-01-20", "CITI CARD PAYMENT", "120.00", ""),
                ("2026-01-31", "GROCER", "30.00", ""),
            ],
        ),
    ),
    "february": (
        "DBS Savings",
        _bank_csv(
            "2026-01-31",
            "2026-02-28",
            "1380.00",
            "1310.00",
            [("2026-01-31", "GROCER", "30.00", ""), ("2026-02-10", "XK 4471", "40.00", "")],
        ),
    ),
    "card": (
        "Citi Card",
        _bank_csv(
            "2026-01-01",
            "2026-01-31",
            "120.00",
            "60.00",
            [("2026-01-21", "PAYMENT THANK YOU", "", "120.00"), ("2026-01-25", "SHOES", "60.00", "")],
        ),
    ),
}


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The model knows the payers of ``SAYS``. Gives the texts that it was asked for."""
    texts: list[str] = []

    async def answer(_site, _role, prompt: str, **_options) -> str:
        rows = [json.loads(line) for line in prompt.splitlines() if line.startswith('{"index"')]
        texts.extend(row["text"] for row in rows)
        return json.dumps([{"index": row["index"], "category": SAYS.get(row["text"], "TO_CONFIRM")} for row in rows])

    monkeypatch.setattr(settings, "enable_ai_classification", True)
    monkeypatch.setattr(payers, "complete_text", answer)
    return texts


@pytest.mark.parametrize(
    "order", [("january", "february", "card"), ("card", "february", "january")], ids=["in-order", "backwards"]
)
async def test_the_reports_are_the_same_in_any_order_of_upload(client: AsyncClient, asked: list[str], order) -> None:
    accounts = {
        name: await _account(client, name, kind)
        for name, kind in (("DBS Savings", "ASSET"), ("Citi Card", "LIABILITY"))
    }
    statements = {}
    for name in order:
        account, content = FILES[name]
        statements[name] = await _upload(client, f"{name}.csv", content, account[:4], account_id=accounts[account])

    for statement in statements.values():
        assert (await _get(client, f"/statements/{statement}/review"))["status"] == "approved"
    # Earned: 500. Spent: 30 once, 60 on the card and 40 that nobody knows. The payment of the bill is neither.
    assert await _flows(client) == _money("500.00", "130.00", "370.00")
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Citi Card"]) == (Decimal("1310.00"), Decimal("60.00"))
    assert balances["Expense - To Confirm"] == Decimal("40.00")
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-02-28")
    assert (Decimal(sheet["total_assets"]), Decimal(sheet["total_liabilities"])) == (
        Decimal("1310.00"),
        Decimal("60.00"),
    )
    assert sheet["is_balanced"]

    # A file that is taken away takes only its own rows along: the day that both bank files list stays.
    gone = await client.delete(f"/statements/{statements['february']}")
    assert gone.status_code == 204, gone.text
    assert await _flows(client) == _money("500.00", "90.00", "410.00")
    assert (await _balances(client))["DBS Savings"] == Decimal("1350.00")


async def test_money_changed_into_another_currency_is_not_income(client: AsyncClient, db, asked: list[str]) -> None:
    """The dollars arrive two days after the money left, on a day on which nothing left in dollars."""
    db.add(
        FxRate(base_currency="USD", quote_currency="SGD", rate_date=date(2026, 1, 1), rate=Decimal("1.25"), source="t")
    )
    await db.commit()
    month = ("2026-01-01", "2026-01-31")
    left = _bank_csv(*month, "1000.00", "750.00", [("2026-01-10", "FX TO USD", "250.00", "")])
    came = _bank_csv(*month, "0.00", "200.00", [("2026-01-12", "FX FROM SGD", "", "200.00")])

    await _upload(client, "sgd.csv", left, "DBS")
    await _upload(client, "usd.csv", came.replace(b"SGD,2026", b"USD,2026"), "HSBC")

    assert await _flows(client) == _money("0.00", "0.00", "0.00")
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-01-31")
    assert Decimal(sheet["total_assets"]) == Decimal("1000.00")


@pytest.mark.uc("UC-18", "UC-21")
async def test_a_person_says_what_the_money_was_and_the_reports_follow(client: AsyncClient, asked: list[str]) -> None:
    """What nobody knows is a list with the most money first. A payer or one movement gets an answer, and loses it."""

    async def spent() -> dict[str, Decimal]:
        balances = await _balances(client)
        return {name: amount for name, amount in balances.items() if name.startswith("Expense") and amount}

    async def say(about: str, category: str | None) -> int:
        return (await client.put("/book/judgements", json={"about": about, "category": category})).status_code

    account = await _account(client, "DBS Savings", "ASSET")
    statements = {}
    for name in ("january", "february"):
        statements[name] = await _upload(client, f"{name}.csv", FILES[name][1], "DBS", account_id=account)

    unknown = await _get(client, "/book/payers?to_confirm=true")
    assert [(of["payer"], of["text"], of["amount"], of["times"]) for of in unknown["items"]] == [
        ("out XK", "XK 4471", "40.00", 1)
    ]
    # Both bank files list the grocer on the last day of January. It counts once.
    grocer = next(of for of in (await _get(client, "/book/payers"))["items"] if of["payer"] == "out GROCER")
    assert (grocer["amount"], grocer["times"], grocer["category"]) == ("30.00", 1, "GROCERIES")

    assert await say("out XK", "UTILITIES") == 204
    assert (await _get(client, "/book/payers?to_confirm=true"))["items"] == []
    shared = next(
        row
        for row in (await _get(client, f"/book/rows?statement_id={statements['february']}"))["items"]
        if row["text"] == "GROCER"
    )
    assert await say(f"event {shared['event_id']}", "DINING") == 204
    # The bill is paid to a card that is not in these books, so it stays spending of its own kind.
    assert await spent() == {
        "Expense - Utilities": Decimal("40.00"),
        "Expense - Dining": Decimal("30.00"),
        "Expense - Card Bills": Decimal("120.00"),
    }
    january = (await _get(client, f"/book/rows?statement_id={statements['january']}"))["items"]
    assert [(row["text"], row["category"], row["by_person"], row["single"]) for row in january] == [
        ("PAY ACME", "SALARY", False, False),
        ("CITI CARD PAYMENT", "CARD_REPAYMENT", False, False),
        ("GROCER", "DINING", True, True),
    ]

    assert await say(f"event {shared['event_id']}", None) == 204
    assert await say("out XK", None) == 204
    assert await spent() == {
        "Expense - To Confirm": Decimal("40.00"),
        "Expense - Groceries": Decimal("30.00"),
        "Expense - Card Bills": Decimal("120.00"),
    }
    assert await say("out NOBODY", "DINING") == 404


@pytest.mark.uc("UC-23")
async def test_one_answer_about_a_payer_settles_all_of_its_rows(client: AsyncClient, asked: list[str]) -> None:
    """Three rows of one payer wait, in two files. One answer files all of them, and the payer leaves the list."""
    account = await _account(client, "DBS Savings", "ASSET")
    files = {
        "january": _bank_csv(
            "2026-01-01",
            "2026-01-31",
            "1000.00",
            "920.00",
            [("2026-01-10", "XK 4471", "30.00", ""), ("2026-01-20", "XK 4471", "50.00", "")],
        ),
        "february": _bank_csv("2026-02-01", "2026-02-28", "920.00", "880.00", [("2026-02-10", "XK 4471", "40.00", "")]),
    }
    for name, content in files.items():
        await _upload(client, f"{name}.csv", content, "DBS", account_id=account)

    [waits] = (await _get(client, "/book/payers?to_confirm=true"))["items"]
    assert (waits["payer"], waits["amount"], waits["times"]) == ("out XK", "120.00", 3)
    assert await _get(client, "/book/stats") == {"movements": 3, "to_confirm": 3}

    said = await client.put("/book/judgements", json={"about": "out XK", "category": "UTILITIES"})

    assert said.status_code == 204, said.text
    assert (await _get(client, "/book/payers?to_confirm=true"))["items"] == []
    assert await _get(client, "/book/stats") == {"movements": 3, "to_confirm": 0}
    balances = await _balances(client)
    assert (balances["Expense - Utilities"], balances["Expense - To Confirm"]) == (Decimal("120.00"), Decimal("0"))


async def test_the_report_package_is_made_from_the_book(client: AsyncClient, db, asked: list[str]) -> None:
    """The package says which money nobody knows, and is ready once a person has said it."""
    dates = "start_date=2026-01-01&end_date=2026-02-28&as_of_date=2026-02-28"
    for name in ("january", "february"):
        await _upload(client, f"{name}.csv", FILES[name][1], "DBS")
    [bank] = [of for of in (await _get(client, "/accounts"))["items"] if of["type"] == "ASSET"]
    confirmed = await client.put(f"/accounts/{bank['id']}", json={"nature": "cash"})
    assert confirmed.status_code == 200, confirmed.text

    package = await _get(client, f"/reports/package?{dates}")
    [asks] = package["readiness"]["blockers"]
    assert (asks["code"], asks["count"]) == ("transactions_to_confirm", 1)
    assert "XK 4471 (40.00 SGD)" in asks["reason"]

    said = await client.put("/book/judgements", json={"about": "out XK", "category": "UTILITIES"})
    assert said.status_code == 204, said.text
    package = await _get(client, f"/reports/package?{dates}")
    assert (package["readiness"]["state"], package["readiness"]["blockers"]) == ("ready", [])
    assert Decimal(package["sections"]["income_statement"]["net_income"]) == Decimal("310.00")


async def test_the_books_follow_a_new_base_currency(client: AsyncClient, db, asked: list[str]) -> None:
    db.add(
        FxRate(base_currency="SGD", quote_currency="USD", rate_date=date(2026, 1, 1), rate=Decimal("0.80"), source="t")
    )
    await db.commit()
    await _upload(client, "january.csv", FILES["january"][1], "DBS")
    assert await _flows(client) == _money("500.00", "150.00", "350.00")

    changed = await client.put("/users/me/settings/base-currency", json={"base_currency": "USD"})
    assert changed.status_code == 200, changed.text
    assert await _flows(client) == _money("400.00", "120.00", "280.00")


async def test_a_later_file_corrects_the_account_of_an_earlier_one(client: AsyncClient, asked: list[str]) -> None:
    """Two accounts of one bank, no file prints a number, and each one is in the books before the next one comes."""
    for number in MIXED:
        account, month = FILES_OF_TWO_ACCOUNTS[number]
        await _upload(client, f"{account}-{month}.csv", _file(account, month), "DBS")

    await _assert_two_accounts(client)


async def test_a_file_stays_in_the_account_that_a_person_chose(client: AsyncClient, asked: list[str]) -> None:
    """March goes on with February, but a person put it into another account."""
    chosen = await _account(client, "Joint", "ASSET")
    await _upload(client, "march.csv", _file("current", 2), "DBS", account_id=chosen)
    for month in (0, 1):
        await _upload(client, f"{month}.csv", _file("current", month), "DBS")

    statements = (await _get(client, "/statements"))["items"]
    assert [of["account_id"] == chosen for of in sorted(statements, key=lambda of: of["period_start"])] == [
        True,
        True,
        True,
    ]


async def test_a_payment_that_a_person_splits_by_hand_counts_once(client: AsyncClient, asked) -> None:
    """The bank shows one amount. The person types its two parts, and takes the entry back later."""
    bank = await _account(client, "DBS Savings", "ASSET")
    await _upload(client, "february.csv", FILES["february"][1], "DBS", account_id=bank)
    parts = [await _account(client, name, "EXPENSE") for name in ("School Fees", "School Bus")]
    assert await _flows(client) == _money("0.00", "70.00", "-70.00")
    lines = [
        {"account_id": account, "direction": side, "amount": amount, "currency": "SGD"}
        for account, side, amount in (
            (parts[0], "DEBIT", "35.00"),
            (parts[1], "DEBIT", "5.00"),
            (bank, "CREDIT", "40.00"),
        )
    ]
    draft = await client.post("/journal-entries", json={"entry_date": "2026-02-10", "memo": "School", "lines": lines})
    assert draft.status_code == 201, draft.text
    posted = await client.post(f"/journal-entries/{draft.json()['id']}/postings")
    assert posted.status_code == 200, posted.text

    assert await _flows(client) == _money("0.00", "70.00", "-70.00")
    balances = await _balances(client)
    assert [balances[name] for name in ("DBS Savings", "School Fees", "School Bus")] == [
        Decimal("1310.00"),
        Decimal("35.00"),
        Decimal("5.00"),
    ]

    voided = await client.post(f"/journal-entries/{draft.json()['id']}/voidings", json={"reason": "Wrong"})
    assert voided.status_code == 200, voided.text
    assert await _flows(client) == _money("0.00", "70.00", "-70.00")
    assert (await _balances(client))["DBS Savings"] == Decimal("1310.00")


JANUARY_PAYERS = {"in PAY ACME", "out CITI CARD PAYMENT", "out GROCER"}


@pytest.mark.parametrize(
    "fault,state,code,says",
    [
        pytest.param(
            "refused", "failed", "classification_failed", "Every model call failed: unavailable x3.", id="all-refused"
        ),
        pytest.param("error", "failed", "classification_failed", "The classification failed.", id="error"),
        pytest.param("no_answer", "failed", "classification_timeout", "ran past its deadline", id="no-answer-in-time"),
        pytest.param("one_refused", "succeeded", None, None, id="some-answered"),
    ],
)
async def test_a_statement_is_in_the_books_when_asking_the_model_goes_wrong(
    client: AsyncClient,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    state: str,
    code: str | None,
    says: str | None,
) -> None:
    """The file is booked all the same, and the run says what became of the question about the payers."""
    calls: list[str] = []

    async def model(_site, _role, prompt: str, **_options) -> str:
        calls.append(prompt)
        if fault == "no_answer":
            await asyncio.sleep(60)
        if fault == "error":
            raise RuntimeError("the model is gone")
        if fault == "refused" or len(calls) == 1:
            raise ModelCallFailed(ModelFailureKind.UNAVAILABLE, "the stub refuses")
        rows = [json.loads(line) for line in prompt.splitlines() if line.startswith('{"index"')]
        return json.dumps([{"index": row["index"], "category": SAYS.get(row["text"], "TO_CONFIRM")} for row in rows])

    monkeypatch.setattr(payers, "complete_text", model)
    # One payer in each question, so that three calls are made.
    monkeypatch.setattr(payers, "AT_ONCE", 1)
    monkeypatch.setattr(settings, "enable_ai_classification", True)
    monkeypatch.setattr(
        statement_classification_run, "CLASSIFY_DEADLINE_SECONDS", 0.5 if fault == "no_answer" else 30.0
    )

    statement = await _upload(client, "january.csv", FILES["january"][1], "DBS")

    assert (await _get(client, f"/statements/{statement}/review"))["status"] == "approved"
    # 500.00 in and 150.00 out, whether or not somebody knows what for.
    assert await _flows(client) == _money("500.00", "150.00", "350.00")
    unknown = (await _get(client, "/book/payers?to_confirm=true"))["items"]
    assert {of["payer"] for of in unknown} == ({"in PAY ACME"} if state == "succeeded" else JANUARY_PAYERS)

    runs = (await _get(client, f"/statements/{statement}/runs"))["items"]
    classify = next(run for run in runs if run["kind"] == "classify")
    assert (classify["state"], classify["error_code"]) == (state, code)
    if says is None:
        summary = await db.scalar(select(StatementRun.result_summary).where(StatementRun.id == UUID(classify["id"])))
        assert summary == {"model_failures": {"unavailable": 1}}
    else:
        assert says in classify["error_message"]


async def test_a_proven_file_is_in_the_books_while_the_model_is_still_asked(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, asked: list[str]
) -> None:
    """The first pass gives the reports, for every account of the file. The model is asked once for all of them.
    Its answer makes the reports more right, and a person's word stays."""
    called, may_answer = asyncio.Event(), asyncio.Event()
    model, calls = payers.complete_text, []

    async def slow(*args, **options) -> str:
        calls.append(args)
        called.set()
        await may_answer.wait()
        return await model(*args, **options)

    file, accounts = _pdf_of_two_accounts()

    async def read(*_args, **_kwargs):
        return split_multi_account_extraction({"institution": "DBS", "accounts": deepcopy(accounts)}), None

    monkeypatch.setattr(payers, "complete_text", slow)
    monkeypatch.setattr(ExtractionService, "_extract_vision_source", read)

    async def reports() -> tuple[list[str], dict[str, Decimal], list[str]]:
        """The statements of the file, the lines of the income statement, and the classify runs."""
        report = await _get(client, "/reports/income-statement?start_date=2026-03-01&end_date=2026-03-31")
        statements = (await _get(client, "/statements"))["items"]
        runs = [
            next(
                run["state"]
                for run in (await _get(client, f"/statements/{of['id']}/runs"))["items"]
                if run["kind"] == "classify"
            )
            for of in statements
        ]
        return (
            [of["status"] for of in statements],
            {line["name"]: Decimal(line["amount"]) for line in report["income"] + report["expenses"]},
            sorted(runs),
        )

    uploaded = await client.post(
        "/statements", files={"file": ("both.pdf", file, "application/pdf")}, data={"institution": "DBS"}
    )
    assert uploaded.status_code == 202, uploaded.text
    try:
        await asyncio.wait_for(called.wait(), 30)

        assert await reports() == (
            ["approved", "approved"],
            {"Income - To Confirm": Decimal("500.00"), "Expense - To Confirm": Decimal("100.00")},
            ["running", "succeeded"],
        )
        # A person knows better than the model will answer.
        said = await client.put("/book/judgements", json={"about": "in PAY ACME", "category": "OTHER_INCOME"})
        assert said.status_code == 204, said.text
    finally:
        may_answer.set()
        await wait_for_parse_tasks()

    assert await reports() == (
        ["approved", "approved"],
        {"Income - Other": Decimal("500.00"), "Expense - Housing": Decimal("100.00")},
        ["succeeded", "succeeded"],
    )
    assert (len(calls), sorted(asked)) == (1, ["PAY ACME", "RENT"])


async def test_a_category_given_while_the_statement_waits_is_in_the_reports(client: AsyncClient) -> None:
    """A file that prints no balances waits for the person, who may first say what a row was."""
    rows = [("2026-01-05", "SUPERMARKET", "100.00", ""), ("2026-01-08", "CAR CO", "50.00", "")]
    savings = await _account(client, "DBS Savings", "ASSET")
    content = _bank_csv("2026-01-01", "2026-01-31", "", "", rows)
    statement = await _upload(client, "jan.csv", content, "DBS", account_id=savings)
    review = await _get(client, f"/statements/{statement}/review")
    assert review["status"] == "parsed"
    said = await client.put("/book/judgements", json={"about": "out SUPERMARKET", "category": "DINING"})
    assert said.status_code == 204, said.text

    confirmed = await client.post(
        f"/statements/{statement}/review-envelopes",
        json={
            "source_result_digest": review["source_result_digest"],
            "account_id": savings,
            "currency": "SGD",
            "period_start": "2026-01-01",
            "period_end": "2026-01-31",
            "opening_balance": "500.00",
            "closing_balance": "350.00",
            "rationale": "The balances as the statement shows them.",
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    approved = await approve_reviewed(client, statement, {})

    assert approved.status_code == 200, approved.text
    balances = await _balances(client)
    assert (balances["Expense - Dining"], balances["Expense - To Confirm"]) == (Decimal("100.00"), Decimal("50.00"))


@pytest.mark.parametrize("arrived,outside", [("1000.00", "0.00"), ("950.00", "50.00")])
async def test_two_sides_of_a_transfer_clear_each_other_only_for_the_same_amount(
    client: AsyncClient, arrived: str, outside: str
) -> None:
    """A difference of two amounts in one currency is never booked as a gain or loss on exchange."""
    for filename, name, opening, closing, out, into in [
        ("current.csv", "DBS Current", "5000.00", "4000.00", "1000.00", ""),
        ("savings.csv", "DBS Savings", "0.00", arrived, "", arrived),
    ]:
        bank = await _account(client, name, "ASSET")
        export = _bank_csv("2026-05-01", "2026-05-31", opening, closing, [("2026-05-08", "FAST TRANSFER", out, into)])
        statement = await _upload(client, filename, export, "DBS", account_id=bank)
        await _say(client, statement, "FAST TRANSFER", "TRANSFER")

    entries = (await _get(client, "/journal-entries"))["items"]
    assert not [entry for entry in entries if entry["memo"].startswith("Realized FX")]
    report = await _get(client, "/reports/income-statement?start_date=2026-05-01&end_date=2026-05-31")
    assert (Decimal(report["total_income"]), Decimal(report["total_expenses"])) == (0, 0)
    balances = await _balances(client)
    assert (balances["DBS Current"], balances["DBS Savings"]) == (Decimal("4000.00"), Decimal(arrived))
    # What left one account and reached no other one is of an account that these books do not hold.
    assert abs(balances.get("Own Accounts Outside These Books", Decimal(0))) == Decimal(outside)


@pytest.mark.uc("UC-04")
async def test_the_first_statement_of_an_account_opens_it_once(client: AsyncClient) -> None:
    """The bank printed 51730.82 before the first row. The next month goes on from the last closing balance."""
    june = [("2026-06-05", "LOAN PRINCIPAL PAYMENT", "48800.00", ""), ("2026-06-30", "INTEREST", "", "22.32")]
    july = [("2026-07-15", "SALARY CREDIT", "", "100.00")]
    bank = await _account(client, "GXS Savings", "ASSET")

    content = _bank_csv("2026-06-01", "2026-06-30", "51730.82", "2953.14", june)
    statement = await _upload(client, "june.csv", content, "GXS", account_id=bank)
    await _say(client, statement, "LOAN PRINCIPAL PAYMENT", "LOAN_PRINCIPAL")
    content = _bank_csv("2026-07-01", "2026-07-31", "2953.14", "3053.14", july)
    await _upload(client, "july.csv", content, "GXS", account_id=bank)

    entries = (await _get(client, "/journal-entries"))["items"]
    assert [entry["memo"] for entry in entries].count("Opening balance") == 1
    assert len(entries) == 4  # the opening balance and the three rows
    assert (await _balances(client))["GXS Savings"] == Decimal("3053.14")
    report = await _get(client, "/reports/income-statement?start_date=2026-06-01&end_date=2026-06-30")
    assert (Decimal(report["total_income"]), Decimal(report["total_expenses"])) == (Decimal("22.32"), 0)


async def test_an_account_that_opens_with_nothing_has_no_opening_entry(client: AsyncClient) -> None:
    rows = [("2026-06-05", "SALARY CREDIT", "", "100.00")]
    bank = await _account(client, "GXS Savings", "ASSET")

    await _upload(
        client, "june.csv", _bank_csv("2026-06-01", "2026-06-30", "0.00", "100.00", rows), "GXS", account_id=bank
    )

    entries = (await _get(client, "/journal-entries"))["items"]
    assert [entry["memo"] for entry in entries] == ["SALARY CREDIT"]
    assert (await _balances(client))["GXS Savings"] == Decimal("100.00")


async def test_the_money_that_no_file_shows_is_marked_again_when_its_file_is_removed(client: AsyncClient) -> None:
    """March says that the account held 55.00 before it. Without February, no row leads there from 70.00."""
    bank = await _account(client, "DBS Savings", "ASSET")
    statements = {}
    for month, opening, closing, amount in [
        ("01", "100.00", "70.00", "30.00"),
        ("03", "55.00", "50.00", "5.00"),
        ("02", "70.00", "55.00", "15.00"),
    ]:
        rows = [(f"2026-{month}-10", f"SHOP {month}", amount, "")]
        content = _bank_csv(f"2026-{month}-01", f"2026-{month}-28", opening, closing, rows)
        statements[month] = await _upload(client, f"{month}.csv", content, "DBS", account_id=bank)
    memo = "Balance that no statement row explains"
    assert memo not in [entry["memo"] for entry in (await _get(client, "/journal-entries"))["items"]]

    removed = await client.delete(f"/statements/{statements['02']}")

    assert removed.status_code == 204, removed.text
    entries = (await _get(client, "/journal-entries"))["items"]
    assert [entry["memo"] for entry in entries if entry["status"] != "void"].count(memo) == 1
    assert (await _balances(client))["DBS Savings"] == Decimal("50.00")


@pytest.mark.uc("UC-19")
async def test_a_proven_statement_is_booked_with_the_answers_of_the_model_without_a_click(
    client: AsyncClient, asked: list[str]
) -> None:
    """With the model off, the money is booked all the same, and waits for the person as To Confirm."""
    bank = await _account(client, "DBS Savings", "ASSET")
    paid = [("2026-01-05", "PAY ACME", "", "500.00"), ("2026-01-09", "GROCER", "30.00", "")]
    first = _bank_csv("2026-01-01", "2026-01-31", "100.00", "570.00", paid)
    statement = await _upload(client, "01.csv", first, "DBS", account_id=bank)

    assert (await _get(client, f"/statements/{statement}/review"))["status"] == "approved"
    balances = await _balances(client)
    assert (balances["Income - Salary"], balances["Expense - Groceries"]) == (Decimal("500.00"), Decimal("30.00"))

    off = await client.patch("/users/me/settings", json={"enable_ai_classification": False})
    assert off.status_code == 200, off.text
    asked.clear()
    second = _bank_csv("2026-02-01", "2026-02-28", "570.00", "510.00", [("2026-02-09", "SHOES", "60.00", "")])
    await _upload(client, "02.csv", second, "DBS", account_id=bank)

    assert asked == []
    balances = await _balances(client)
    assert (balances["DBS Savings"], balances["Expense - To Confirm"]) == (Decimal("510.00"), Decimal("60.00"))


@pytest.mark.uc("UC-06")
async def test_the_months_that_no_file_covers_are_named_until_their_files_arrive(client: AsyncClient) -> None:
    """January ends at 130.00 and April starts at 190.00: 60.00 moved in February and March."""
    bank = await _account(client, "DBS Savings", "ASSET")
    files = {
        "01": ("2026-01-31", "100.00", "130.00"),
        "02": ("2026-02-28", "130.00", "160.00"),
        "03": ("2026-03-31", "160.00", "190.00"),
        "04": ("2026-04-30", "190.00", "220.00"),
    }

    async def upload(month: str) -> None:
        end, opening, closing = files[month]
        paid = [(f"2026-{month}-10", "PAY ACME", "", "30.00")]
        content = _bank_csv(f"2026-{month}-01", end, opening, closing, paid)
        await _upload(client, f"{month}.csv", content, "DBS", account_id=bank)

    async def bridge() -> dict:
        return (await _get(client, "/reports/cash-flow?start_date=2026-01-01&end_date=2026-04-30"))["cash_bridge"]

    await upload("01")
    await upload("04")
    assert (await bridge())["opening_gap_months"] == ["2026-02", "2026-03"]

    await upload("02")
    assert (await bridge())["opening_gap_months"] == ["2026-03"]

    await upload("03")
    assert "opening_gap_months" not in await bridge()
    assert (await _balances(client))["DBS Savings"] == Decimal("220.00")


async def test_category_accounts_take_the_nature_of_their_category(client: AsyncClient, db: AsyncSession, test_user):
    """A person names each category that has an account of its own, one row each."""
    spoken = [category for category in Category if CATEGORIES[category].account]
    rows = [
        ("2026-01-05", f"ROW {number}", "", "1.00")
        if CATEGORIES[category].type is AccountType.INCOME
        else ("2026-01-05", f"ROW {number}", "1.00", "")
        for number, category in enumerate(spoken)
    ]
    closing = Decimal("1000.00") + sum(Decimal(row[3] or "0") - Decimal(row[2] or "0") for row in rows)
    content = _bank_csv("2026-01-01", "2026-01-31", "1000.00", f"{closing:.2f}", rows)
    statement = await _upload(client, "categories.csv", content, "DBS")
    listed = (await _get(client, f"/book/rows?statement_id={statement}"))["items"]
    events = {row["text"]: row["event_id"] for row in listed}
    for number, category in enumerate(spoken):
        about = f"event {events[f'ROW {number}']}"
        said = await client.put("/book/judgements", json={"about": about, "category": category.value})
        assert said.status_code == 204, said.text

    accounts = (await db.execute(select(Account).where(Account.user_id == test_user.id))).scalars().all()
    natures = {account.name: account.nature and account.nature.value for account in accounts}
    assert {
        name: nature for name, nature in natures.items() if name.startswith(("Income", "Expense", "Loans", "Inv"))
    } == {
        "Income - Salary": "operating_income",
        "Income - Sales": "operating_income",
        "Income - Grants and Donations": "operating_income",
        "Income - Interest": "interest_income",
        "Income - Investment": "investment_gain",
        "Income - Refunds": "operating_income",
        "Income - Other": "operating_income",
        "Expense - Dining": "operating_expense",
        "Expense - Groceries": "operating_expense",
        "Expense - Transport": "operating_expense",
        "Expense - Housing": "operating_expense",
        "Expense - Utilities": "operating_expense",
        "Expense - Shopping": "operating_expense",
        "Expense - Healthcare": "operating_expense",
        "Expense - Entertainment": "operating_expense",
        "Expense - Travel": "operating_expense",
        "Expense - Education": "operating_expense",
        "Expense - Insurance": "operating_expense",
        "Expense - Fees": "operating_expense",
        "Expense - Memberships": "operating_expense",
        "Expense - Office and Services": "operating_expense",
        "Expense - Customer Returns": "operating_expense",
        "Expense - Interest": "interest_expense",
        "Expense - Income Tax": "operating_expense",
        "Expense - Other": "operating_expense",
        "Loans Payable (SGD)": "loan",
        "Investments (SGD)": "listed_security",
        # What the rows were before the person named them.
        "Expense - To Confirm": "operating_expense",
        "Income - To Confirm": "operating_income",
    }


async def test_a_movement_of_another_user_is_not_seen_and_not_named(
    client: AsyncClient, db: AsyncSession, test_database_url: str
):
    export = _bank_csv("2026-01-01", "2026-01-31", "100.00", "60.00", [("2026-01-05", "XK 4471", "40.00", "")])
    statement = await _upload(client, "mine.csv", export, "DBS")
    [mine] = (await _get(client, f"/book/rows?statement_id={statement}"))["items"]
    assert mine["event_id"] is not None

    async with _attacker_client(db, test_database_url) as (other, _user):
        assert (await _get(other, f"/book/rows?statement_id={statement}"))["items"] == []
        said = await other.put("/book/judgements", json={"about": f"event {mine['event_id']}", "category": "DINING"})
        assert said.status_code == 404, said.text

    [after] = (await _get(client, f"/book/rows?statement_id={statement}"))["items"]
    assert (after["category"], after["by_person"]) == ("TO_CONFIRM", False)
