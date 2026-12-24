"""The one-household measurement: its truth ledger, its scores and when it refuses to report.

The measurement itself runs against a real backend in the ``backend-integration`` job. Here the
instrument is checked: the ledger holds the cases it claims, its arithmetic agrees with figures
worked out by hand, and a set of books with a known defect gets the number that names it.
"""

from __future__ import annotations

import copy
import csv
import dataclasses
import io
import json
import zipfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from common.testing import board_baseline
from common.testing import household_book as book
from common.testing import household_ledger as truth
from common.testing.household_client import (
    Books,
    ModelStub,
    RunFailed,
    StatementOutcome,
)

ROOT = Path(__file__).resolve().parents[2]
LEDGER = truth.load_ledger()
ZERO = Decimal("0")


def _money(value: str) -> Decimal:
    return Decimal(value)


def _statement(statement_id: str) -> truth.Statement:
    return next(s for s in LEDGER.statements if s.id == statement_id)


def _csv_rows(statement: truth.Statement) -> list[dict[str, str]]:
    lines = truth.render_statement(LEDGER, statement).decode().splitlines()
    return list(csv.DictReader(io.StringIO("\n".join(lines[2:]))))


# --- The ledger ----------------------------------------------------------------------------------


def test_the_household_has_the_accounts_and_months_the_owner_asked_for() -> None:
    accounts = LEDGER.accounts.values()
    assert 4 <= len(accounts) <= 6
    assert sum(a.currency == "SGD" and not a.card for a in accounts) >= 2
    assert any(a.currency == "USD" for a in accounts)
    assert any(a.card for a in accounts)
    assert {row.day.month for row in LEDGER.rows} == {1, 2, 3}
    assert len({s.holder for s in LEDGER.statements}) >= 3


def test_the_ledger_holds_every_case_it_exists_to_measure() -> None:
    legs: dict[str, list[truth.Row]] = {}
    for row in LEDGER.rows:
        legs.setdefault(row.event, []).append(row)
    moves = [rows for rows in legs.values() if rows[0].category == "TRANSFER"]
    repayments = [
        rows for rows in legs.values() if rows[0].category == "CARD_REPAYMENT"
    ]
    currencies = [{LEDGER.accounts[r.account].currency for r in rows} for rows in moves]

    assert {"SGD"} in currencies, "an own-account transfer in one currency"
    assert {"SGD", "USD"} in currencies, "an SGD to USD conversion"
    assert any(r.category == "FEES" for r in LEDGER.rows), "with a fee"
    assert any(len(rows) == 2 and rows[0].day != rows[1].day for rows in repayments), (
        "a card repayment on both statements, posted on different days"
    )
    assert any(
        rows[0].event in LEDGER.external and len(rows) == 1 for rows in repayments
    ), "a repayment to a card whose statement is not uploaded"

    shared: list[bool] = []  # one entry per shared row: is it worded the same?
    overlapping_export = False
    for index, first in enumerate(LEDGER.statements):
        for second in LEDGER.statements[index + 1 :]:
            if first.account != second.account:
                continue
            a, b = dict(LEDGER.listed(first)), dict(LEDGER.listed(second))
            both = a.keys() & b.keys()
            if first.end == second.start:
                shared += [a[row] == b[row] for row in both]
            elif len(both) > 1:
                overlapping_export = True
    assert True in shared and False in shared
    assert overlapping_export


def test_every_statement_is_consistent_and_joined_statements_repeat_the_shared_day() -> (
    None
):
    for statement in LEDGER.statements:
        rows = _csv_rows(statement)
        moved = sum(
            (
                Decimal(r.get("Credit") or r.get("Credit Amount") or "0")
                - Decimal(r.get("Debit") or r.get("Debit Amount") or "0")
                for r in rows
            ),
            ZERO,
        )
        opening = Decimal(rows[0]["Statement Opening Balance"])
        closing = Decimal(rows[0]["Statement Closing Balance"])
        assert opening + moved == closing, statement.id
        assert Decimal(rows[-1]["Balance"]) == closing, statement.id

    january, february = (
        _statement("dbs-current-2026-01"),
        _statement("dbs-current-2026-02"),
    )
    assert january.end == february.start
    shared = [r for r in _csv_rows(january) if r["Transaction Date"] == "2026-02-01"]
    assert shared == [
        {**r, **{k: shared[0][k] for k in r if k.startswith("Statement ")}}
        for r in _csv_rows(february)
        if r["Transaction Date"] == "2026-02-01"
    ]
    # The second statement opens at 00:00 of the shared day: before the shared row.
    before = LEDGER.balance("dbs_current", february.start - timedelta(days=1))
    assert Decimal(_csv_rows(february)[0]["Statement Opening Balance"]) == before


def test_the_truth_agrees_with_figures_worked_out_by_hand() -> None:
    lines = truth.truth_lines(LEDGER)
    totals = truth.totals(LEDGER, lines)
    january, march = "balance sheet 2026-01-31", "balance sheet 2026-03-31"
    # 12000 - 2200 - 600 + 5800 - 1000 - 245.25
    assert lines[january, "DBS Current"] == _money("13754.75")
    # The bank has paid 245.25 that the card posts on 02-02.
    assert lines[january, truth.IN_TRANSIT] == _money("245.25")
    # Only the card whose statement is missing is still on the way.
    assert lines[march, truth.IN_TRANSIT] == _money("350.00")
    # 2000 + 1000 - 3 * 12 - 180 = 2784 USD at 1.35
    assert lines[march, "Citibank USD"] == _money("3758.40")
    # 600 + 101.45 + 38.60 - 600 - 197: the debt left on the card
    assert lines[march, "UOB Credit Card"] == _money("140.05")
    # 3 * 5800 + 4.10 + 3.85 + 4.45
    assert totals[truth.INCOME_STATEMENT, "total income"] == _money("17412.40")
    # 180 USD at 1.35, and the three savings accounts plus 2000 USD before any row
    assert lines[truth.INCOME_STATEMENT, "expense TRAVEL"] == _money("243.00")
    assert lines[truth.CASH_FLOW, "beginning cash"] == _money("26600.00")


def test_every_converted_amount_is_exact_to_the_cent() -> None:
    """A product and the truth can then differ by a rate or a row, never by rounding."""
    for row in LEDGER.rows:
        currency = LEDGER.accounts[row.account].currency
        if currency != LEDGER.base_currency:
            exact = row.amount * LEDGER.rates[currency]
            assert LEDGER.base_amount(row) == exact, row.event


def test_net_worth_is_the_opening_worth_plus_what_was_earned_less_what_was_spent() -> (
    None
):
    lines = truth.truth_lines(LEDGER)
    totals = truth.totals(LEDGER, lines)
    opening = sum(
        (LEDGER.to_base(a.opening, a.currency) for a in LEDGER.accounts.values()), ZERO
    )
    assert (
        totals["balance sheet 2026-03-31", "net worth"]
        == opening + totals[truth.INCOME_STATEMENT, "net income"]
    )


def _ledger_data() -> dict[str, Any]:
    return yaml.safe_load(truth.LEDGER_PATH.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (lambda d: d["accounts"][0].update(opening=12000.0), "quoted string"),
        (
            lambda d: d["events"][0].update(category="SALARIES"),
            "unknown category",
        ),
        (
            lambda d: d["statements"].pop(0),
            "no statement lists",
        ),
        (
            lambda d: next(e for e in d["events"] if e["id"] == "to-savings")["rows"][
                1
            ].update(amount="499.00"),
            "add up to nothing",
        ),
    ],
)
def test_a_ledger_that_can_not_be_a_households_books_is_refused(
    damage: Any, message: str
) -> None:
    data = _ledger_data()
    damage(data)
    with pytest.raises(truth.LedgerError, match=message):
        truth.parse_ledger(data)


# --- The scores ----------------------------------------------------------------------------------


def _entry(
    entry_id: str, day: str, memo: str, *lines: tuple[str, str, Decimal, str]
) -> dict[str, Any]:
    return {
        "id": entry_id,
        "entry_date": day,
        "memo": memo,
        "status": "posted",
        "lines": [
            {
                "account_id": account,
                "direction": direction,
                "amount": str(amount),
                "currency": currency,
            }
            for account, direction, amount, currency in lines
        ],
    }


def _category_account(category: str) -> tuple[str, str]:
    """The name and type of the account the product books one category to."""
    side = "Income" if category in truth.INCOME_CATEGORIES else "Expense"
    title = "Other" if category == "OTHER_EXPENSE" else category.title()
    return f"{side} - {title}", side.upper()


def _perfect_books(ledger: truth.Ledger = LEDGER) -> Books:
    """What the public API would answer if the product booked the household exactly."""
    books = Books(order=[s.id for s in ledger.statements])
    books.statements = [
        StatementOutcome(s.id, uploaded=True, parsed=True, approved=True)
        for s in ledger.statements
    ]
    books.held = {key: {key} for key in ledger.accounts}
    books.accounts = {
        key: {"name": a.name, "type": "LIABILITY" if a.card else "ASSET"}
        for key, a in ledger.accounts.items()
    }
    books.accounts["processing"] = {"name": book.PROCESSING, "type": "ASSET"}
    for index, row in enumerate(ledger.rows):
        currency = ledger.accounts[row.account].currency
        direction = "DEBIT" if row.amount > 0 else "CREDIT"
        other = "CREDIT" if row.amount > 0 else "DEBIT"
        counter = "processing"
        if row.category not in truth.MOVE_CATEGORIES:
            counter, kind = _category_account(row.category)
            books.accounts[counter] = {"name": counter, "type": kind}
        books.entries.append(
            _entry(
                f"e{index}",
                row.day.isoformat(),
                row.text,
                (row.account, direction, abs(row.amount), currency),
                (counter, other, abs(row.amount), currency),
            )
        )

    lines = truth.truth_lines(ledger)
    totals = truth.totals(ledger, lines)
    for day in ledger.checkpoints():
        report = truth.balance_sheet_key(day)
        assets = [
            {
                "account_id": a.key,
                "name": a.name,
                "amount": str(lines[report, a.name]),
            }
            for a in ledger.accounts.values()
            if not a.card
        ]
        assets.append(
            {
                "account_id": "processing",
                "name": book.PROCESSING,
                "amount": str(lines[report, truth.IN_TRANSIT]),
            }
        )
        books.balance_sheets[day] = {
            "assets": assets,
            "liabilities": [
                {
                    "account_id": a.key,
                    "name": a.name,
                    "amount": str(lines[report, a.name]),
                }
                for a in ledger.accounts.values()
                if a.card
            ],
            "total_assets": str(totals[report, "total assets"]),
            "total_liabilities": str(totals[report, "total liabilities"]),
        }
    statement: dict[str, Any] = {"income": [], "expenses": []}
    for (report, line), value in lines.items():
        if report != truth.INCOME_STATEMENT:
            continue
        side, category = line.split(" ", 1)
        name = _category_account(category)[0]
        statement["income" if side == "income" else "expenses"].append(
            {"name": name, "amount": str(value)}
        )
    for total, key in (
        ("total income", "total_income"),
        ("total expenses", "total_expenses"),
        ("net income", "net_income"),
    ):
        statement[key] = str(totals[truth.INCOME_STATEMENT, total])
    books.income_statement = statement
    books.cash_flow = {
        "summary": {
            "beginning_cash": str(lines[truth.CASH_FLOW, "beginning cash"]),
            "ending_cash": str(lines[truth.CASH_FLOW, "ending cash"]),
        }
    }
    return books


def test_books_that_match_the_household_score_zero() -> None:
    result = book.score(LEDGER, _perfect_books())
    assert result["difference_amount"] == "0.00"
    assert result["unexplained"]["total"] == "0.00"
    assert result["accounts_with_wrong_balance"] == []
    assert result["events"]["counted_twice"] == []
    assert result["events"]["missed"] == []
    assert result["events"]["booked_without_a_row"] == []
    assert result["figures_compared"] > 30


@pytest.mark.parametrize("rate", ["1", "0.740741"], ids=["one to one", "inverted"])
def test_a_wrong_exchange_rate_changes_the_converted_figures(rate: str) -> None:
    """Exact figures, not a floor: the SGD assets stay large under either wrong rate."""
    converted_wrongly = dataclasses.replace(LEDGER, rates={"USD": Decimal(rate)})

    result = book.score(LEDGER, _perfect_books(converted_wrongly))

    wrong = {
        (f["report"], f["line"])
        for f in result["figures"]
        if f["truth"] != f["product"]
    }
    end = "balance sheet 2026-03-31"
    assert result["accounts_with_wrong_balance"] == ["Citibank USD"]
    assert (end, "Citibank USD") in wrong
    # The two legs of the SGD to USD conversion no longer cancel.
    assert (end, truth.IN_TRANSIT) in wrong
    assert (truth.INCOME_STATEMENT, "expense TRAVEL") in wrong
    assert (truth.CASH_FLOW, "ending cash") in wrong


def test_a_row_booked_twice_is_counted_although_a_gap_adjustment_keeps_the_balance() -> (
    None
):
    """Balances alone would call these books right."""
    books = _perfect_books()
    shared = next(e for e in books.entries if e["memo"] == "PAYNOW TO HUI LING")
    books.entries.append({**copy.deepcopy(shared), "id": "again"})
    books.entries.append(
        _entry(
            "gap",
            "2026-02-01",
            f"{book.GAP_MEMO} (2026-02-01 to 2026-02-01)",
            ("sc_paynow", "DEBIT", Decimal("120.00"), "SGD"),
            ("gap-equity", "CREDIT", Decimal("120.00"), "SGD"),
        )
    )
    books.accounts["gap-equity"] = {"name": "Unexplained", "type": "EQUITY"}
    for line in books.income_statement["expenses"]:
        if line["name"] == "Expense - Other":
            line["amount"] = str(Decimal(line["amount"]) + 120)
    books.income_statement["total_expenses"] = str(
        Decimal(books.income_statement["total_expenses"]) + 120
    )

    result = book.score(LEDGER, books)

    expected, booked = result["events"]["expense_events"]
    assert result["accounts_with_wrong_balance"] == []
    assert result["events"]["counted_twice"] == [
        "Standard Chartered PayNow 2026-02-01 -120.00"
    ]
    assert booked == expected + 1
    assert result["unexplained"]["statement gap adjustments"] == "120.00"
    assert result["difference_amount"] == "120.00"


def test_auto_fills_account_of_one_currency_is_read_as_other_spending() -> None:
    books = _perfect_books()
    for line in books.income_statement["expenses"]:
        if line["name"] == "Expense - Other":
            line["name"] = "General Expense (SGD)"
    assert book.score(LEDGER, books)["difference_amount"] == "0.00"


def test_a_row_is_matched_once_and_only_near_its_date() -> None:
    day = LEDGER.start
    rows = [(day, Decimal("-5.00")), (day, Decimal("-5.00"))]
    assert book.match_rows(rows, rows) == ([], [], [])
    late = (day + timedelta(days=book.DATE_TOLERANCE_DAYS), Decimal("-5.00"))
    assert book.match_rows(rows[:1], [late]) == ([], [], [])
    far = (day + timedelta(days=book.DATE_TOLERANCE_DAYS + 1), Decimal("-5.00"))
    assert book.match_rows(rows[:1], [far]) == (rows[:1], [], [far])
    assert book.match_rows(rows[:1], rows) == ([], rows[:1], [])


def test_there_is_no_report_when_a_declared_statement_was_not_uploaded() -> None:
    books = _perfect_books()
    books.statements[0].uploaded = False
    with pytest.raises(RunFailed, match="uploaded 17 of 18"):
        book.score(LEDGER, books)


@pytest.mark.parametrize("empty", ["approvals", "entries"])
def test_there_is_no_report_when_nothing_reached_the_books(empty: str) -> None:
    books = _perfect_books()
    if empty == "entries":
        books.entries = []
    else:
        for outcome in books.statements:
            outcome.approved = False
    with pytest.raises(RunFailed, match="nothing to compare"):
        book.score(LEDGER, books)


def test_there_is_no_report_when_the_truth_states_no_figure() -> None:
    with pytest.raises(RunFailed, match="nothing can be compared"):
        book.weighted_difference({}, {})


def test_the_command_fails_without_a_report_when_there_is_no_measurement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_measurement(ledger: truth.Ledger, seed: int) -> None:
        raise RunFailed("the backend was not healthy")

    monkeypatch.setattr(book, "measure", no_measurement)
    report = tmp_path / "household_book.json"
    assert book.main(["--json", str(report)]) == 1
    assert "no measurement" in capsys.readouterr().err
    assert not report.exists()


def test_the_report_shows_the_change_against_an_earlier_one() -> None:
    books = _perfect_books()
    run = {**book.score(LEDGER, books), "model_calls": {"classify": 1}}
    worse = copy.deepcopy(run)
    worse["difference_amount"] = "120.00"
    worse["events"]["counted_twice"] = ["a row"]
    report = {
        "schema_version": book.SCHEMA_VERSION,
        "ledger": {"accounts": 6, "period": "three months"},
        "stubbed": list(book.STUBBED),
        "runs": {book.DECLARED: run, book.SHUFFLED: run},
        "order_difference": book.order_difference(run, run),
    }
    before = {**report, "runs": {book.DECLARED: worse, book.SHUFFLED: worse}}

    page = book.render(report, json.loads(json.dumps(before)), "")

    assert "| amount-weighted difference | 0.00 | 0.00 | -120.00 | -120.00 |" in page
    assert "| events counted twice | 0 | 0 | -1 | -1 |" in page
    assert book.order_difference(run, worse) != []


@pytest.mark.parametrize("same_ledger", [True, False])
def test_a_delta_is_shown_only_against_a_report_of_the_same_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same_ledger: bool
) -> None:
    run = {
        **book.score(LEDGER, _perfect_books()),
        "model_calls": {"classify": 1},
    }

    def measured(ledger: truth.Ledger, seed: int) -> dict[str, Any]:
        return {
            "schema_version": book.SCHEMA_VERSION,
            "ledger": {"accounts": 6, "period": "three months"},
            "stubbed": list(book.STUBBED),
            "runs": {book.DECLARED: run, book.SHUFFLED: run},
            "order_difference": [],
        }

    monkeypatch.setattr(book, "measure", measured)
    first, second = tmp_path / "main.json", tmp_path / "change.json"
    page = tmp_path / "change.md"
    assert (
        book.main(["--json", str(first), "--markdown", str(tmp_path / "main.md")]) == 0
    )
    if not same_ledger:
        other = json.loads(first.read_text())
        other["ledger"]["digest"] = "0" * 64
        first.write_text(json.dumps(other))

    argv = ["--json", str(second), "--markdown", str(page), "--previous", str(first)]
    assert book.main(argv) == 0

    text = page.read_text()
    assert ("delta to main" in text) is same_ledger
    assert ("measured another ledger" in text) is not same_ledger


# --- The stubbed model ---------------------------------------------------------------------------


def test_the_stubbed_model_answers_from_the_ledger_and_reports_what_it_does_not_know() -> (
    None
):
    stub = ModelStub(LEDGER)
    base = {"direction": "OUT", "currency": "SGD"}
    rows = [
        {
            **base,
            "index": 0,
            "date": "2026-01-02",
            "amount": "2200.00",
            "description": "GIRO TEMBUSU RESIDENCES RENT JAN",
        },
        {
            **base,
            "index": 1,
            "date": "2026-02-19",
            "amount": "36.00",
            "description": "PAYNOW TO AH SENG",
        },
        {
            **base,
            "index": 2,
            "date": "2026-02-19",
            "amount": "36.00",
            "description": "a row of no statement",
        },
    ]
    prompt = "Classify each personal-finance transaction\n" + "\n".join(
        json.dumps(row) for row in rows
    )

    answers = json.loads(stub.reply(prompt) or "")

    assert [(a["index"], a["category"]) for a in answers] == [(0, "HOUSING")]
    assert [row["index"] for row in stub.unknown_rows] == [2]
    assert stub.reply("Score how similar these are") is None


# --- CI ------------------------------------------------------------------------------------------


def test_ci_measures_the_household_and_lets_a_run_without_a_measurement_fail() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    steps = {s.get("name"): s for s in workflow["jobs"]["backend-integration"]["steps"]}
    measure = steps["Measure one household, one set of books"]
    assert "-m common.testing.household_book" in measure["run"]
    assert "--previous" in measure["run"]
    assert "GITHUB_STEP_SUMMARY" in measure["run"]
    assert "if" not in measure and not measure.get("continue-on-error")
    assert "||" not in measure["run"]
    assert steps["Upload the household book"]["with"]["name"] == "household-book"
    assert steps["Upload the household book"]["with"]["if-no-files-found"] == "error"
    fetch = steps["Fetch the household book of main"]
    assert "--artifact household-book --member household_book.json" in fetch["run"]
    assert fetch["continue-on-error"] is True


def test_the_baseline_of_main_is_read_from_the_household_artifact(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("household_book.json", "{}")
        bundle.writestr("uc_report.json", "{}")
    run = {"id": 7, "head_sha": "a" * 40, "created_at": "2026-05-01T00:00:00Z"}

    def fetch(path: str) -> bytes:
        if "/workflows/" in path:
            return json.dumps({"workflow_runs": [run]}).encode()
        if path.endswith("/zip"):
            return archive.getvalue()
        assert path.endswith("artifacts?name=household-book")
        artifact = {"id": 3, "name": "household-book", "expired": False}
        return json.dumps({"artifacts": [artifact]}).encode()

    argv = ["--repo", "o/r", "--out-dir", str(tmp_path)]
    argv += ["--artifact", "household-book", "--member", "household_book.json"]
    assert board_baseline.main(argv, fetch) == 0

    assert [p.name for p in tmp_path.iterdir()] == ["household_book.json"]
    assert "household-book baseline: main at aaaaaaaa" in capsys.readouterr().out
