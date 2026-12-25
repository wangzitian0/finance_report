"""The files-to-report run: the pinned file, the pages of one statement, and the page it prints."""

from __future__ import annotations

import hashlib
from decimal import Decimal

import fitz
import httpx
import pytest

from common.testing import files_to_report as run


def _pack(texts: list[str]) -> bytes:
    with fitz.open() as pack:
        for text in texts:
            pack.new_page().insert_text((72, 72), text)
        return pack.tobytes()


def test_a_file_is_downloaded_once_and_another_file_at_the_address_is_refused(
    tmp_path,
) -> None:
    """The first answer is an error, as from a busy host: it is asked again."""
    asked: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(429 if len(asked) == 1 else 200, content=b"the pack")

    address, web = "https://example.com/pack.pdf", httpx.MockTransport(serve)
    pinned = hashlib.sha256(b"the pack").hexdigest()
    for _ in range(2):
        found = run.fetch(address, pinned, tmp_path, transport=web, pause=0)
        assert found == b"the pack"
    assert asked == [address, address]

    # What lies in the cache counts by its content, not by its name.
    (tmp_path / pinned).write_bytes(b"another pack")
    found = run.fetch(address, pinned, tmp_path, transport=web, pause=0)
    assert (found, len(asked)) == (b"the pack", 3)
    assert (tmp_path / pinned).read_bytes() == b"the pack"

    with pytest.raises(ValueError, match="not the pinned file"):
        run.fetch(
            address, hashlib.sha256(b"other").hexdigest(), tmp_path, transport=web
        )

    def busy(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(503)

    with pytest.raises(httpx.HTTPStatusError):
        run.fetch(
            address,
            pinned,
            tmp_path / "empty",
            transport=httpx.MockTransport(busy),
            pause=0,
        )
    assert len(asked) == 7


def test_the_pages_of_a_statement_give_the_same_file_each_time() -> None:
    """The cached answers of the model belong to the bytes of the request."""
    pack = _pack(["report", "statement one", "statement two"])
    cut = run.pages(pack, [2, 3])
    assert cut == run.pages(pack, [2, 3])
    with fitz.open(stream=cut, filetype="pdf") as statement:
        assert [page.get_text().strip() for page in statement] == [
            "statement one",
            "statement two",
        ]


def test_the_page_shows_the_difference_and_the_file_that_is_missing() -> None:
    result = run.Result({"title": "A club", "report": {"income": "3638.97"}})
    result.files = {"checking": "in the books", "card": "never read"}
    result.totals, result.unpressed = (
        {"income": Decimal("0.67")},
        {"income": Decimal("0")},
    )
    page = run.render(result)
    assert "1 of 2 files are in the books" in page and "- card: never read" in page
    assert "| income | 3,638.97 | 0.67 | -3,638.30 | -3,638.97 |" in page


def test_each_case_is_a_pinned_reference_and_a_report() -> None:
    cases = [run.load(path.stem) for path in run.CASES.glob("*.yaml")]
    assert len(cases) >= 4
    for case in cases:
        for file in case["files"].values():
            assert file["url"].startswith("https://") and len(file["sha256"]) == 64
        assert case["files"] and set(case["report"]) <= {
            "assets",
            "liabilities",
            "net_worth",
            "income",
            "expenses",
        }
        assert Decimal(case["report"]["net_worth"]) == Decimal(
            case["report"]["assets"]
        ) - Decimal(case["report"]["liabilities"])


def test_a_case_of_other_cases_uploads_the_files_of_all_of_them() -> None:
    both = run.load("club-both")["files"]
    assert len(both) == 10
    assert both["club/card"] == run.load("club")["files"]["card"]
    assert both["club-december/card"] == run.load("club-december")["files"]["card"]


def test_a_pack_that_is_gone_is_reported_and_does_not_hide_the_others(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def answer(case: dict, app: str) -> run.Result:
        assert app == "https://app.example"
        if case["title"].startswith("A club"):
            raise ValueError("it is not the pinned file any more")
        result = run.Result(case, files={"account-1": "in the books"})
        result.totals = {
            name: Decimal(stated) for name, stated in case["report"].items()
        }
        result.unpressed = dict(result.totals)
        return result

    monkeypatch.setattr(run, "deployed", answer)
    assert run.main(["--app", "https://app.example", "company"]) == 0
    assert run.main(["--app", "https://app.example"]) == 1
    page = capsys.readouterr().out
    assert "No report: it is not the pinned file any more" in page
    assert page.count("| net worth | 699,895.65 | 699,895.65 | 0.00 | 0.00 |") == 2


def test_one_wrong_total_or_one_missing_file_is_a_wrong_report() -> None:
    case = {"title": "A club", "report": {"income": "10.00"}}
    right = run.Result(case, {"a": "in the books"}, totals={"income": Decimal("10")})
    assert not right.is_wrong
    assert run.Result(case, {"a": "never read"}, totals=right.totals).is_wrong
    assert run.Result(case, right.files, totals={"income": Decimal("9.99")}).is_wrong


def test_money_between_own_accounts_is_no_income_and_a_general_line_is_no_category() -> (
    None
):
    kinds = {"a": "ASSET", "b": "ASSET", "in": "INCOME", "out": "EXPENSE"}
    accounts = [{"id": name, "type": kind} for name, kind in kinds.items()]

    def entry(day: str, debit: str, credit: str, amount: str, status: str = "posted"):
        sides = ((debit, "DEBIT"), (credit, "CREDIT"))
        lines = [
            {"account_id": a, "direction": d, "amount": amount, "currency": "USD"}
            for a, d in sides
        ]
        return {"entry_date": day, "status": status, "lines": lines}

    left, came = (
        entry("2026-05-14", "out", "a", "500.00"),
        entry("2026-05-13", "b", "in", "500.00"),
    )
    assert run.moved_between_own_accounts([left, came], accounts) == 500
    for unlike in (
        entry("2026-05-13", "a", "in", "500.00"),
        entry("2026-05-09", "b", "in", "500.00"),
        entry("2026-05-13", "b", "in", "500.01"),
        entry("2026-05-13", "b", "in", "500.00", "void"),
        entry("2026-05-13", "b", "a", "500.00"),
        entry("2026-05-13", "b", "out", "500.00"),
        entry("2026-05-13", "b", "in", "500.00") | {"is_reversal": True},
    ):
        assert run.moved_between_own_accounts([left, unlike], accounts) == 0

    result = run.Result({"title": "A club", "report": {}}, {"a": "in the books"})
    result.lines = [
        ("expenses", "General Expense (USD)", Decimal("60")),
        ("expenses", "Expense - Other", Decimal("15")),
        ("expenses", "Expense - Rent", Decimal("25")),
    ]
    assert not result.is_wrong
    result.moved = Decimal("500")
    page = run.render(result)
    assert result.is_wrong
    assert "booked as income and spending: 500.00." in page
    assert "nothing booked of the income, 25 % of the spending" in page
