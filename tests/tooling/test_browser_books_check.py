"""The books check of the browser journeys fails on each broken rule, over a planted public API.

``tests/e2e/conftest.py`` relies on ``check_books`` to fail. A reader or a rule
that stopped seeing a violation would pass every journey.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from tests.e2e import _books

USER = "11111111-1111-1111-1111-111111111111"
BANK, SALARY, TRANSIT, FOREIGN = (f"{n}{n}{n}{n}{n}{n}{n}{n}-0000-0000-0000-000000000000" for n in "abcd")


def _line(account: str, direction: str, amount: str = "100.00") -> dict:
    return {"account_id": account, "direction": direction, "amount": amount, "currency": "SGD", "fx_rate": None}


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


def _api(entries: list[dict], *, net_income: str = "100.00") -> httpx.MockTransport:
    accounts = [{"id": i, "user_id": USER, "type": t} for i, t in ((BANK, "ASSET"), (SALARY, "INCOME"))]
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
        "/api/journal-entries": {"items": entries, "total": len(entries)},
        "/api/accounts": {"items": accounts, "total": len(accounts)},
        "/api/users/me/settings/base-currency": {"base_currency": "SGD"},
        "/api/reports/balance-sheet": sheet,
        "/api/reports/income-statement": {"net_income": net_income, "income": [{}], "expenses": []},
        "/api/reports/cash-flow": {
            "cash_bridge": None,
            "summary": {"beginning_cash": "0.00", "ending_cash": "100.00", "net_cash_flow": "100.00"},
        },
    }

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/reports/account-lineage":
            if request.url.params["account_id"] != TRANSIT:
                return httpx.Response(404, json={"detail": "Account not found"})
            return httpx.Response(200, json={"account_type": "ASSET", "account_name": "Processing"})
        return httpx.Response(200, json=answers[request.url.path])

    return httpx.MockTransport(answer)


def _journey(**markers: pytest.MarkDecorator) -> SimpleNamespace:
    return SimpleNamespace(get_closest_marker=lambda name: markers[name].mark if name in markers else None)


@pytest.mark.parametrize(
    ("api", "broken"),
    [
        (_api([_entry(_line(BANK, "DEBIT"), _line(SALARY, "CREDIT", "90.00"))]), "entry_balance"),
        (_api([_entry(_line(BANK, "DEBIT"), _line(FOREIGN, "CREDIT"))]), "line_ownership"),
        (_api([_entry(_line(TRANSIT, "DEBIT"), _line(SALARY, "CREDIT"))]), "processing_not_cleared"),
        (_api([SOUND], net_income="90.00"), "articulation"),
        (_api([]), "no_posted_entry"),
    ],
)
async def test_each_broken_rule_fails_the_journey(api: httpx.MockTransport, broken: str) -> None:
    with pytest.raises(AssertionError, match=rf"(?m)^{broken}\b"):
        await _books.check_books(_journey(), ["token"], transport=api)


async def test_sound_books_pass_and_a_stale_marker_fails() -> None:
    await _books.check_books(_journey(), ["token"], transport=_api([SOUND]))

    with pytest.raises(AssertionError, match="Declared by known_invariant_gap"):
        gap = pytest.mark.known_invariant_gap("processing_not_cleared: 1.00 SGD is still in transit", reason="r")
        await _books.check_books(_journey(known_invariant_gap=gap), ["token"], transport=_api([SOUND]))
    with pytest.raises(AssertionError, match="the test posted 1 entries"):
        outside = pytest.mark.no_ledger_journey(reason="r")
        await _books.check_books(_journey(no_ledger_journey=outside), ["token"], transport=_api([SOUND]))


async def test_a_journey_outside_the_ledger_cannot_pass_over_books_nobody_read() -> None:
    signed_in = _journey(no_ledger_journey=pytest.mark.no_ledger_journey(reason="r"))
    anonymous = _journey(no_ledger_journey=pytest.mark.no_ledger_journey(reason="r", no_user=True))

    await _books.check_books(signed_in, ["token"], transport=_api([]))
    await _books.check_books(anonymous, [], transport=_api([]))
    with pytest.raises(AssertionError, match="no user's books were read"):
        await _books.check_books(signed_in, [], transport=_api([]))
    with pytest.raises(AssertionError, match="the test used a user"):
        await _books.check_books(anonymous, ["token"], transport=_api([]))
