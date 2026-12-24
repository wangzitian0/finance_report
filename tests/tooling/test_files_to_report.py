"""The files-to-report run: the pinned file, the pages of one statement, and the page it prints."""

from __future__ import annotations

import hashlib
from decimal import Decimal

import fitz
import httpx
import pytest
import yaml

from common.testing import files_to_report as run


def _pack(texts: list[str]) -> bytes:
    with fitz.open() as pack:
        for text in texts:
            pack.new_page().insert_text((72, 72), text)
        return pack.tobytes()


def test_a_file_is_downloaded_once_and_another_file_at_the_address_is_refused(
    tmp_path,
) -> None:
    asked: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200, content=b"the pack")

    address, web = "https://example.com/pack.pdf", httpx.MockTransport(serve)
    pinned = hashlib.sha256(b"the pack").hexdigest()
    assert run.fetch(address, pinned, tmp_path, transport=web) == b"the pack"
    assert run.fetch(address, pinned, tmp_path, transport=web) == b"the pack"
    assert asked == [address]
    with pytest.raises(ValueError, match="not the pinned file"):
        run.fetch(
            address, hashlib.sha256(b"other").hexdigest(), tmp_path, transport=web
        )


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
    result.totals = {"income": Decimal("0.67")}
    page = run.render(result)
    assert "1 of 2 files are in the books" in page and "- card: never read" in page
    assert "| income | 3,638.97 | 0.67 | -3,638.30 |" in page


def test_each_case_is_a_pinned_reference_and_a_report() -> None:
    cases = [
        yaml.safe_load(path.read_text(encoding="utf-8"))
        for path in run.CASES.glob("*.yaml")
    ]
    assert len(cases) >= 2
    for case in cases:
        assert case["url"].startswith("https://") and len(case["sha256"]) == 64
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
