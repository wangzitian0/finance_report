"""The books check of the browser journeys fails on each broken rule, over a planted public API.

``tests/e2e/conftest.py`` relies on ``check_books`` to fail. A reader or a rule
that stopped seeing a violation would pass every journey.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import httpx
import pytest

from common.testing import matrix
from src.ledger.base.processing import PROCESSING_ACCOUNT_NAME
from tests.e2e import _books
from tests.e2e import conftest as e2e_conftest

USER = "11111111-1111-1111-1111-111111111111"
BANK, SALARY, TRANSIT, FOREIGN = (
    f"{n}{n}{n}{n}{n}{n}{n}{n}-0000-0000-0000-000000000000" for n in "abcd"
)


def _line(account: str, direction: str, amount: str = "100.00") -> dict:
    return {
        "account_id": account,
        "direction": direction,
        "amount": amount,
        "currency": "SGD",
        "fx_rate": None,
    }


def _entry(*lines: dict) -> dict:
    return {
        "id": "22222222-2222-2222-2222-222222222222",
        "user_id": USER,
        "memo": "planted",
        "status": "posted",
        "entry_date": "2026-03-01",
        "void_reversal_entry_id": None,
        "lines": list(lines),
    }


SOUND = _entry(_line(BANK, "DEBIT"), _line(SALARY, "CREDIT"))


def _api(
    entries: list[dict],
    *,
    net_income: str = "100.00",
    trouble: dict[str, list[httpx.Response]] | None = None,
    calls: list[str] | None = None,
) -> httpx.MockTransport:
    """A public API over ``entries``. A path in ``trouble`` gives those answers first, one per request."""
    accounts = [
        {"id": i, "user_id": USER, "type": t}
        for i, t in ((BANK, "ASSET"), (SALARY, "INCOME"))
    ]
    sheet = {
        "is_balanced": True,
        "equation_delta": "0.00",
        "net_income": net_income,
        "total_assets": net_income,
        "total_liabilities": "0.00",
        "total_equity": "0.00",
        "unrealized_fx_gain_loss": "0.00",
        "net_worth_adjustment_gain_loss": "0.00",
        "cta_adjustment": "0.00",
    }
    answers = {
        "/api/auth/me": {"id": USER},
        "/api/accounts": {"items": accounts, "total": len(accounts)},
        "/api/users/me/settings/base-currency": {"base_currency": "SGD"},
        "/api/reports/balance-sheet": sheet,
        "/api/reports/income-statement": {
            "net_income": net_income,
            "income": [{}],
            "expenses": [],
        },
        "/api/reports/cash-flow": {
            "cash_bridge": None,
            "summary": {
                "beginning_cash": "0.00",
                "ending_cash": "100.00",
                "net_cash_flow": "100.00",
            },
        },
    }

    def answer(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request.url.path)
        if trouble and trouble.get(request.url.path):
            return trouble[request.url.path].pop(0)
        if request.url.path == "/api/reports/account-lineage":
            if request.url.params["account_id"] != TRANSIT:
                return httpx.Response(404, json={"detail": "Account not found"})
            return httpx.Response(
                200, json={"account_type": "ASSET", "account_name": "Processing"}
            )
        if request.url.path == "/api/journal-entries":
            voided = request.url.params.get("status_filter") == "void"
            items = [e for e in entries if (e["status"] == "void") == voided]
            return httpx.Response(200, json={"items": items, "total": len(items)})
        return httpx.Response(200, json=answers[request.url.path])

    return httpx.MockTransport(answer)


def _journey(**markers: pytest.MarkDecorator) -> SimpleNamespace:
    return SimpleNamespace(
        get_closest_marker=lambda name: markers[name].mark if name in markers else None
    )


@pytest.mark.parametrize(
    ("api", "broken"),
    [
        (
            _api([_entry(_line(BANK, "DEBIT"), _line(SALARY, "CREDIT", "90.00"))]),
            "entry_balance",
        ),
        (
            _api([_entry(_line(BANK, "DEBIT"), _line(FOREIGN, "CREDIT"))]),
            "line_ownership",
        ),
        (
            _api([_entry(_line(TRANSIT, "DEBIT"), _line(SALARY, "CREDIT"))]),
            "processing_not_cleared",
        ),
        (_api([SOUND], net_income="90.00"), "articulation"),
        (_api([]), "no_posted_entry"),
    ],
)
async def test_each_broken_rule_fails_the_journey(
    api: httpx.MockTransport, broken: str
) -> None:
    with pytest.raises(AssertionError, match=rf"(?m)^{broken}\b"):
        await _books.check_books(_journey(), ["token"], transport=api)


async def test_sound_books_pass_and_a_stale_marker_fails() -> None:
    await _books.check_books(_journey(), ["token"], transport=_api([SOUND]))

    with pytest.raises(AssertionError, match="Declared by known_invariant_gap"):
        gap = pytest.mark.known_invariant_gap(
            "processing_not_cleared: 1.00 SGD is still in transit", reason="r"
        )
        await _books.check_books(
            _journey(known_invariant_gap=gap), ["token"], transport=_api([SOUND])
        )
    with pytest.raises(AssertionError, match="the test posted 1 entries"):
        outside = pytest.mark.no_ledger_journey(reason="r")
        await _books.check_books(
            _journey(no_ledger_journey=outside), ["token"], transport=_api([SOUND])
        )


async def test_a_journey_outside_the_ledger_cannot_pass_over_books_nobody_read() -> (
    None
):
    signed_in = _journey(no_ledger_journey=pytest.mark.no_ledger_journey(reason="r"))
    anonymous = _journey(
        no_ledger_journey=pytest.mark.no_ledger_journey(reason="r", no_user=True)
    )

    await _books.check_books(signed_in, ["token"], transport=_api([]))
    await _books.check_books(anonymous, [], transport=_api([]))
    with pytest.raises(AssertionError, match="no user's books were read"):
        await _books.check_books(signed_in, [], transport=_api([]))
    with pytest.raises(AssertionError, match="the test used a user"):
        await _books.check_books(anonymous, ["token"], transport=_api([]))


def test_the_browser_check_knows_the_processing_account_by_the_products_name() -> None:
    # The public account list hides system accounts, so the browser check knows this one by its name only.
    assert _books.PROCESSING_ACCOUNT_NAME == PROCESSING_ACCOUNT_NAME


async def test_the_fixture_fails_a_browser_journey_that_leaves_broken_books(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ``autouse`` is what gives a new journey the check without code of its own.
    assert e2e_conftest.books_check._fixture_function_marker.autouse is True
    read_books = _books.read_books
    api = _api([_entry(_line(BANK, "DEBIT"), _line(SALARY, "CREDIT", "90.00"))])

    async def planted(tokens, *, transport=None):
        return await read_books(tokens, transport=api)

    monkeypatch.setattr(_books, "read_books", planted)
    node = _journey()
    node.path = e2e_conftest.ROOT / matrix.ci_browser_smoke_selection()[0]
    fixture = inspect.unwrap(e2e_conftest.books_check)(SimpleNamespace(node=node))

    await anext(fixture)
    _books.record_journey_user(node, "token")

    with pytest.raises(AssertionError, match=r"(?m)^entry_balance\b"):
        await anext(fixture)


def _pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    pauses: list[float] = []

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)

    monkeypatch.setattr(_books, "_sleep", sleep)
    return pauses


async def test_a_passing_refusal_of_the_environment_is_asked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pauses = _pauses(monkeypatch)
    api = _api(
        [SOUND],
        trouble={
            "/api/auth/me": [
                httpx.Response(429, headers={"Retry-After": "7"}),
                httpx.Response(429, headers={"Retry-After": "9999"}),
            ],
            "/api/journal-entries": [
                httpx.Response(502, text="<html>Bad gateway</html>")
            ],
            "/api/reports/balance-sheet": [httpx.Response(503), httpx.Response(504)],
        },
    )

    await _books.check_books(_journey(), ["token"], transport=api)

    # What ``Retry-After`` asks for, capped; without the header, one second more per attempt.
    assert pauses == [7, 60, 1, 1, 2]


@pytest.mark.parametrize(
    ("path", "status", "failure", "asked"),
    [
        ("/api/auth/me", 429, "GET /auth/me answered 429", 3),
        ("/api/journal-entries", 502, "GET /journal-entries answered 502", 3),
        ("/api/reports/cash-flow", 503, "cash flow answered 503: <html>", 3),
        ("/api/auth/me", 500, "GET /auth/me answered 500", 1),
    ],
)
async def test_an_answer_that_stays_still_fails_the_journey(
    monkeypatch: pytest.MonkeyPatch, path: str, status: int, failure: str, asked: int
) -> None:
    _pauses(monkeypatch)
    calls: list[str] = []
    refusals = [httpx.Response(status, text="<html>no</html>") for _ in range(10)]

    with pytest.raises(AssertionError, match=failure):
        await _books.check_books(
            _journey(),
            ["token"],
            transport=_api([SOUND], trouble={path: refusals}, calls=calls),
        )

    assert calls.count(path) == asked
