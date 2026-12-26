"""A statement names no payee for a cheque; the picture of the cheque in the file does."""

from __future__ import annotations

import json
from copy import deepcopy
from decimal import Decimal

import fitz
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.book.extension import payers
from src.config import settings
from src.extraction import wait_for_parse_tasks
from src.extraction.base.validation import split_multi_account_extraction
from src.extraction.extension.service import ExtractionService
from src.extraction.orm.source_row import RowPicture
from tests._support.fake_llm import install_fake_model
from tests.integration.test_user_case_journeys import _bank_csv, _get, _upload

pytestmark = [pytest.mark.integration, pytest.mark.uc("UC-11")]

# What the statement prints: day, text, amount, money in.
ROWS = [
    ("2026-03-02", "PAY ACME", "1000.00", True),
    ("2026-03-03", "DEPOSIT", "300.00", True),
    ("2026-03-05", "CHECK 101", "120.00", False),
    ("2026-03-06", "CHECK 102", "120.00", False),
    ("2026-03-09", "CHECK 103", "45.00", False),
    ("2026-03-10", "CHECK 104", "45.00", False),
    ("2026-03-12", "WIRE 7781", "5000.00", False),
    # The printed line already says something of these two.
    ("2026-03-16", "TICKET SHOP 888", "200.00", False),
    ("2026-03-17", "BOOK STORE 889", "30.00", False),
]
# What the pictures say. The number tells the two cheques of 120.00 apart. The others name no row or two.
PICTURES = [
    {"number": "102", "amount": "$120.00", "date": "2026-03-06", "payee": "Green Field", "memo": "pitch"},
    {"number": "101", "amount": "120.00", "date": "2026-03-05", "payee": "City League", "memo": "fees"},
    {"number": "", "amount": "45.00", "date": "2026-03-09", "payee": "Either Of Two"},
    {"number": "900", "amount": "999.00", "date": "2026-03-09", "payee": "No Such Row"},
    # A deposit slip of the holder: it does not say who paid.
    {"number": "", "amount": "300.00", "date": "2026-03-03", "payee": "Our Own Club", "payer": ""},
    {"number": "888", "amount": "200.00", "date": "2026-03-16", "payee": "City League", "memo": "dues"},
    {"number": "889", "amount": "30.00", "date": "2026-03-17", "payee": "Unreadable Scrawl"},
]
# Where the two cheques are drawn, in thousandths of the page, and how each question of a look begins.
BOXES = [[121, 86, 793, 276], [121, 323, 793, 513]]
LOOKS = {"Which pages": "find", "Where on it": "where", "This is one page": "page", "These are parts": "cut out"}
ONE_FILE = ["cut out, 2 drawn", "find, 1 drawn", "page, 1 drawn", "where, 1 drawn"]
KNOWN = {
    "PAY ACME": "SALARY",
    "TICKET SHOP": "TRAVEL",
    "BOOK STORE": "SHOPPING",
    "Green Field": "HOUSING",
    "City League": "MEMBERSHIP",
    "Our Own Club": "SALES",
}


def _pdf(*, pictures: bool = True, title: str = "March") -> bytes:
    """A page of text and, on the next page, the drawn pictures of cheques."""
    with fitz.open() as document:
        document.new_page().insert_text((72, 72), f"{title} statement, account 1234")
        if pictures:
            page = document.new_page()
            for at, words in enumerate(("Pay to City League 120.00", "Pay to Green Field 120.00")):
                with fitz.open() as drawing:
                    cheque = drawing.new_page(width=400, height=160)
                    cheque.insert_text((20, 80), words)
                    image = cheque.get_pixmap()
                page.insert_image(fitz.Rect(72, 72 + 200 * at, 472, 232 + 200 * at), pixmap=image)
        return document.tobytes()


def _reading(last4: str = "1234") -> dict:
    money = {True: Decimal(0), False: Decimal(0)}
    for _, _, amount, money_in in ROWS:
        money[money_in] += Decimal(amount)
    return {
        "institution": "DBS",
        "accounts": [
            {
                "account_last4": last4,
                "currency": "SGD",
                "period_start": "2026-03-01",
                "period_end": "2026-03-31",
                "opening_balance": "10000.00",
                "closing_balance": str(Decimal("10000.00") + money[True] - money[False]),
                "transactions": [
                    {
                        "date": on,
                        "description": text,
                        "amount": amount,
                        "direction": "IN" if money_in else "OUT",
                        "currency": "SGD",
                    }
                    for on, text, amount, money_in in ROWS
                ],
            }
        ],
    }


class Model:
    """Knows the payers of ``KNOWN`` and reads ``PICTURES`` on a page. Counts the calls with a picture."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.looks: list[str] = []
        self.asked: list[dict] = []
        self.broken = False
        install_fake_model(monkeypatch, self.answer)
        monkeypatch.setattr(settings, "enable_ai_classification", True)

    def answer(self, content) -> str:
        if isinstance(content, str):
            lines = [json.loads(line) for line in content.splitlines() if line.startswith('{"index"')]
            self.asked.extend(lines)
            return json.dumps(
                [
                    {
                        "index": line["index"],
                        "category": next(
                            (of for name, of in KNOWN.items() if name in line.get("picture", line["text"])),
                            "TO_CONFIRM",
                        ),
                    }
                    for line in lines
                ]
            )
        question = next(part for part in content if isinstance(part, str))
        look = next(of for says, of in LOOKS.items() if says in question)
        self.looks.append(f"{look}, {len(content) - 1} drawn")
        if self.broken:
            raise RuntimeError("the stand-in cannot see")
        if look in ("find", "where"):
            return "[1]" if look == "find" else json.dumps(BOXES)
        # Cut out, one of the memos reads otherwise.
        again = [{**said, "memo": "pitch hire"} if said["number"] == "102" else said for said in PICTURES]
        return f"```json\n{json.dumps(PICTURES if look == 'page' else again)}\n```"


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> Model:
    async def read(*_args, **_kwargs):
        return split_multi_account_extraction(deepcopy(_reading())), None

    monkeypatch.setattr(ExtractionService, "_extract_vision_source", read)
    return Model(monkeypatch)


async def _budget(client: AsyncClient, tokens: int) -> None:
    saved = await client.patch("/users/me/settings", json={"look_budget_tokens": tokens})
    assert saved.status_code == 200, saved.text
    assert saved.json()["look_budget_tokens"] == tokens


async def _another_file(client: AsyncClient, month: str = "05") -> None:
    """A later upload of a file without pictures. After it the product looks again."""
    day = f"2026-{month}"
    opening, closing = ("0.00", "7.00") if month == "05" else ("7.00", "14.00")
    other = _bank_csv(f"{day}-01", f"{day}-28", opening, closing, [(f"{day}-02", "PAY ACME", "", "7.00")])
    await _upload(client, f"{month}.csv", other, "HSBC")


async def _rows(client: AsyncClient, statement: str) -> dict[str, dict]:
    return {row["text"]: row for row in (await _get(client, f"/book/rows?statement_id={statement}"))["items"]}


async def _categories(client: AsyncClient, statement: str) -> dict[str, str]:
    return {text: row["category"] for text, row in (await _rows(client, statement)).items()}


async def _looks(client: AsyncClient, statement: str) -> list[dict]:
    runs = (await _get(client, f"/statements/{statement}/runs"))["items"]
    return [run for run in runs if run["kind"] == "look"]


async def _say(client: AsyncClient, about: str, category: str) -> None:
    said = await client.put("/book/judgements", json={"about": about, "category": category})
    assert said.status_code == 204, said.text


async def test_a_cheque_is_named_by_its_picture(client: AsyncClient, db: AsyncSession, model: Model) -> None:
    statement = await _upload(client, "march.pdf", _pdf(), "DBS")

    assert await _categories(client, statement) == {
        "PAY ACME": "SALARY",
        "DEPOSIT": "TO_CONFIRM",
        "CHECK 101": "MEMBERSHIP",
        "CHECK 102": "HOUSING",
        "CHECK 103": "TO_CONFIRM",
        "CHECK 104": "TO_CONFIRM",
        "WIRE 7781": "TO_CONFIRM",
        # The picture says more than the printed line, and one that the model cannot judge takes nothing away.
        "TICKET SHOP 888": "MEMBERSHIP",
        "BOOK STORE 889": "SHOPPING",
    }
    rows = await _rows(client, statement)
    assert (rows["CHECK 101"]["picture"], rows["CHECK 103"]["picture"]) == ("paid to City League, for fees", "")
    spent = await _get(client, "/reports/income-statement?start_date=2026-03-01&end_date=2026-03-31")
    assert (Decimal(spent["total_income"]), Decimal(spent["total_expenses"])) == (
        Decimal("1300.00"),
        Decimal("5560.00"),
    )
    [look] = await _looks(client, statement)
    assert (look["state"], look["named"]) == ("succeeded", 4)
    assert look["tokens"] > 0
    assert sorted(model.looks) == ONE_FILE
    # A payer is judged once: both checks to the league are one line of the question.
    lines = [
        "paid to City League, for fees",
        "paid to Green Field, for pitch / pitch hire",
        "paid to Unreadable Scrawl",
    ]
    assert sorted(line["picture"] for line in model.asked if "picture" in line) == sorted(payers.ANSWERS * lines)

    # The same reading is not looked at twice.
    await _another_file(client)
    assert len(await _looks(client, statement)) == 1
    assert sorted(model.looks) == ONE_FILE

    # A file that is read again is looked at again.
    again = await client.post(f"/statements/{statement}/runs", json={"kind": "extract"})
    assert again.status_code == 202, again.text
    await wait_for_parse_tasks()
    assert [look["state"] for look in await _looks(client, statement)] == ["succeeded", "succeeded"]
    assert (await _categories(client, statement))["CHECK 102"] == "HOUSING"

    # What the pictures of a deleted file said goes with it.
    assert await db.scalar(select(func.count()).select_from(RowPicture))
    assert (await client.delete(f"/statements/{statement}")).status_code == 204
    assert not await db.scalar(select(func.count()).select_from(RowPicture))


async def test_the_words_of_a_person_win_over_a_picture(client: AsyncClient, model: Model) -> None:
    await _budget(client, 0)
    statement = await _upload(client, "march.pdf", _pdf(), "DBS")
    assert model.looks == []
    assert await _looks(client, statement) == []

    # Said before the look: one movement, and the printed text of the others.
    await _say(client, f"event {(await _rows(client, statement))['CHECK 101']['event_id']}", "DINING")
    await _say(client, "out CHECK", "UTILITIES")
    await _budget(client, 100_000)
    await _another_file(client)

    after = await _categories(client, statement)
    assert [after[f"CHECK {number}"] for number in (101, 102, 103)] == ["DINING", "UTILITIES", "UTILITIES"]
    # Said after the look: the payee that the picture names.
    await _say(client, (await _rows(client, statement))["CHECK 102"]["payer"], "TRAVEL")
    after = await _categories(client, statement)
    assert [after[f"CHECK {number}"] for number in (101, 102, 103)] == ["DINING", "TRAVEL", "UTILITIES"]


async def test_the_looking_ends_with_the_budget(client: AsyncClient, model: Model) -> None:
    await _budget(client, 0)
    march = await _upload(client, "march.pdf", _pdf(), "DBS")
    plain = await _upload(client, "plain.pdf", _pdf(pictures=False, title="Plain"), "Citi")
    april = await _upload(client, "april.pdf", _pdf(title="April"), "OCBC")

    await _budget(client, 1)
    await _another_file(client)
    looked = [look for statement in (march, plain, april) for look in await _looks(client, statement)]
    # One token is spent by the first file that has a picture, and no file after it is looked at.
    assert sum(look["tokens"] > 0 for look in looked) == 1
    assert sorted(model.looks) == ONE_FILE

    await _budget(client, 100_000)
    await _another_file(client, month="06")
    looked = {name: await _looks(client, name) for name in (march, plain, april)}
    # Each file is looked at once; the one without a picture costs no call.
    assert [len(looks) for looks in looked.values()] == [1, 1, 1]
    assert looked[plain][0]["tokens"] == 0
    assert sorted(model.looks) == sorted(2 * ONE_FILE)


async def test_a_look_that_fails_changes_nothing(client: AsyncClient, model: Model) -> None:
    model.broken = True

    statement = await _upload(client, "march.pdf", _pdf(), "DBS")

    [look] = await _looks(client, statement)
    assert (look["state"], look["error_code"], look["named"]) == ("failed", "look_failed", 0)
    assert (await _get(client, f"/statements/{statement}"))["status"] == "approved"
    categories = await _categories(client, statement)
    assert [categories[f"CHECK {number}"] for number in (101, 102)] == ["TO_CONFIRM", "TO_CONFIRM"]
