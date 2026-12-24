"""The second book of the household measurement: a public ledger, fetched and turned into statements.

The public file is never in this repository, so these tests use an invented ledger in the same
syntax, with invented people, to check the reading, the mapping and that no name gets out.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal

import fitz
import httpx
import pytest

from common.testing import household_book as book
from common.testing import household_ledger as truth
from common.testing import household_pdf as pdf
from common.testing import household_public as public
from common.testing.household_client import RunFailed
from tests.tooling.household_public_sample import SAMPLE

NAMES = ("Quillon", "Vance", "Ottilie", "Brandt", "Perpetua", "Ngata")
WINDOW = (date(2016, 9, 1), date(2016, 11, 30))


def _sample_book() -> truth.Ledger:
    return public.build(public.parse(SAMPLE), *WINDOW).ledger


def _money(value: str) -> Decimal:
    return Decimal(value)


def test_the_openings_are_what_the_ledger_holds_before_the_window() -> None:
    ledger = _sample_book()

    assert {a.name: a.opening for a in ledger.accounts.values()} == {
        "Wells Fargo Checking": _money("4900.00"),
        "Wells Fargo Savings": _money("100.00"),
        "Chase Checking": _money("0.00"),
    }
    assert ledger.base_currency == "USD"
    assert (ledger.start, ledger.end) == WINDOW


def test_each_bank_posting_is_a_row_with_the_category_the_mapping_states() -> None:
    ledger = _sample_book()
    rows = [
        (r.day.isoformat(), r.account, str(r.amount), r.category, r.unanswered)
        for r in ledger.rows
    ]

    assert rows == [
        ("2016-09-02", "wf_checking", "-1200.00", "OTHER_EXPENSE", False),
        # Money paid back to a person: the statement can not say what it paid for.
        ("2016-09-09", "wf_checking", "-40.00", "OTHER_EXPENSE", True),
        ("2016-09-15", "wf_checking", "0.17", "OTHER_INCOME", False),
        ("2016-09-15", "wf_checking", "0.52", "OTHER_INCOME", False),
        ("2016-09-30", "wf_savings", "0.01", "INTEREST", False),
        ("2016-10-07", "chase_checking", "900.00", "OTHER_INCOME", False),
        # One line of a statement has one category: that of the largest part.
        ("2016-10-08", "chase_checking", "-325.00", "OTHER_EXPENSE", False),
        ("2016-10-11", "chase_checking", "-12.50", "TRANSPORT", False),
        ("2016-10-12", "chase_checking", "-210.00", "TRAVEL", False),
        # Money back against an expense.
        ("2016-10-20", "chase_checking", "12.50", "REFUND", False),
        ("2016-11-01", "chase_checking", "2000.00", "TRANSFER", False),
        ("2016-11-01", "wf_checking", "-2000.00", "TRANSFER", False),
    ]


def test_every_account_has_one_statement_for_each_month_it_has_rows() -> None:
    ledger = _sample_book()

    assert [s.id for s in ledger.statements] == [
        "wf-checking-2016-09",
        "wf-savings-2016-09",
        "chase-checking-2016-10",
        "wf-checking-2016-11",
        "chase-checking-2016-11",
    ]
    assert {s.format for s in ledger.statements} == {"pdf"}


def test_no_name_of_a_person_reaches_a_statement() -> None:
    ledger = _sample_book()
    texts = [r.text for r in ledger.rows]
    for statement in ledger.statements:
        data = pdf.render(pdf.document(ledger, statement))
        with fitz.open(stream=data, filetype="pdf") as file:
            texts += [page.get_text() for page in file]

    assert not [
        name for name in NAMES for text in texts if name.lower() in text.lower()
    ]
    # One token for one payee: the two cab fares of one payee stay alike.
    cabs = [r.text for r in ledger.rows if abs(r.amount) == _money("12.50")]
    assert len(set(cabs)) == 1 and cabs[0].startswith("PAYEE ")
    assert "TRANSFER TO CHASE CHECKING" in [r.text for r in ledger.rows]


def test_the_ledgers_own_totals_include_what_no_statement_shows() -> None:
    own = public.build(public.parse(SAMPLE), *WINDOW).own

    # 1200 + 40 lunch + 325 + 12.50 + 210 - 12.50, and 0.69 + 0.01 + 900 of income
    assert own == {
        "income": _money("900.70"),
        "expenses": _money("1775.00"),
        "expenses no bank statement shows": _money("40.00"),
    }


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (("$1,200.00", "1200 EUR"), "line 11: an amount"),
        (
            ("Assets:Chase:Checking  $900.00", "Assets:Cash Box  $900.00"),
            "not a bank account",
        ),
        (
            (
                "$40.00\n  Assets:Wells Fargo:Checking",
                "$40.00\n  Assets:Wells Fargo:Checking  $-39.00",
            ),
            "does not balance",
        ),
    ],
)
def test_a_file_that_is_not_as_expected_is_refused_without_quoting_it(
    damage: tuple[str, str], message: str
) -> None:
    text = SAMPLE.replace(*damage)
    assert text != SAMPLE

    with pytest.raises(RunFailed, match=message) as refused:
        public.build(public.parse(text), *WINDOW)

    assert not [name for name in NAMES if name in str(refused.value)]


def test_the_file_is_taken_only_with_its_pinned_checksum() -> None:
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200, content=b"tampered")

    with pytest.raises(RunFailed, match="sha256"):
        public.fetch(transport=httpx.MockTransport(answer))
    assert asked == [public.FILE_URL]
    assert public.COMMIT in public.FILE_URL

    good = public.fetch(
        transport=httpx.MockTransport(answer),
        sha256=hashlib.sha256(b"tampered").hexdigest(),
    )
    assert good == "tampered"


def test_a_file_that_can_not_be_fetched_is_no_measurement() -> None:
    tried: list[int] = []

    def answer(request: httpx.Request) -> httpx.Response:
        tried.append(1)
        return httpx.Response(503)

    with pytest.raises(RunFailed, match="could not be fetched"):
        public.fetch(transport=httpx.MockTransport(answer), pause=0)
    assert len(tried) == public.ATTEMPTS


def test_the_mapping_on_the_page_is_the_mapping_the_book_uses() -> None:
    listed = dict(public.mapping_table())

    assert listed["Expenses: …:Transportation:Ground"] == "TRANSPORT"
    assert listed["Income:Bank Interest"] == "INTEREST"
    assert "Liabilities:Reimbursement (any person)" in listed
    known = truth.INCOME_CATEGORIES | truth.EXPENSE_CATEGORIES | truth.MOVE_CATEGORIES
    assert set(listed.values()) <= known


def test_the_page_states_the_source_the_licence_and_what_is_generated() -> None:
    from tests.tooling.test_household_book import _perfect_books

    built = public.build(public.parse(SAMPLE), *WINDOW)
    scored = book.score(built.ledger, _perfect_books(built.ledger))
    section = book.render_public(
        {
            "public": {
                "ledger": {
                    "accounts": 3,
                    "statements": 5,
                    "period": "2016-09-01 to 2016-11-30",
                },
                "runs": {
                    label: {**scored, "model_calls": {}, "model_rows": {}}
                    for path in book.PATHS
                    for label in book._labels(path)
                },
                "own": {k: f"{v:.2f}" for k, v in built.own.items()},
                "bank": book.bank_totals(built.ledger),
            }
        },
        None,
    )
    page = "\n".join(section)

    assert "ODC Attribution License" in page
    assert public.SOURCE_URL in page
    assert "layouts" in page and "generated" in page
    assert "Only the transactions are real" in page
    assert "TRANSPORT" in page
    assert not [name for name in NAMES if name in page]
    json.dumps(scored)
