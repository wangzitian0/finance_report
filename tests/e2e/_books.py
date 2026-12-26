"""The books check of the browser journeys: the rules of ``common/testing/journey_books.py``.

The books of each user that a journey used are read through the public API, so
the check runs the same against the CI stack, a local stack and Staging.
``conftest.py`` runs it after every test of the ``ci_browser_smoke`` selection.

One rule of the integration check has no public reading: the service call
``verify_accounting_equation``. The balance sheet rules cover the equation.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
from common.testing import journey_books
from tests.benchmarks.oracles import assert_triple_accounting_articulation

from tests.e2e._journey_helpers import APP_URL, api_url, e2e_tls_verify
from tests.e2e.transport_retry import ReconnectCount, get_with_reconnect

# The name of the system account that holds money in transit; the public account list hides system accounts.
PROCESSING_ACCOUNT_NAME = "Processing"
_PAGE = 100
# A deployed environment answers one request now and then with "slow down" or with a gateway error. The check reads
# only, so it asks again; an answer that stays is judged like any other.
_PASSING_STATUSES = (429, 502, 503, 504)
_ATTEMPTS = 3
_MAX_PAUSE_SECONDS = 60.0  # the default window of the product's rate limit
_sleep = asyncio.sleep


@dataclass(frozen=True)
class Line:
    account_id: str
    direction: str
    amount: Decimal
    currency: str
    fx_rate: Decimal | None


@dataclass(frozen=True)
class Entry:
    id: str
    user_id: str
    memo: str
    status: str
    entry_date: date
    void_reversal_entry_id: str | None
    lines: tuple[Line, ...]


@dataclass(frozen=True)
class Account:
    user_id: str
    type: str


def record_journey_user(node: Any, access_token: str | None) -> None:
    """Note a user that the running journey used. No-op for a test that the books check does not cover."""
    tokens = getattr(node, "_journey_tokens", None)
    if tokens is not None and access_token and access_token not in tokens:
        tokens.append(access_token)


def _retry_pause(response: httpx.Response, attempt: int) -> float:
    """The seconds that ``Retry-After`` asks for, else one more per attempt; never more than ``_MAX_PAUSE_SECONDS``."""
    try:
        asked = float(response.headers.get("Retry-After", ""))
    except ValueError:
        asked = -1.0
    return min(asked if asked >= 0 else float(attempt), _MAX_PAUSE_SECONDS)


class _UserApi:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client
        self._reconnects = ReconnectCount()

    async def get(self, path: str, **params: str | int) -> httpx.Response:
        url = api_url(path, APP_URL)
        for attempt in range(1, _ATTEMPTS):
            response = await get_with_reconnect(self._client, url, self._reconnects, params=params or None)
            if response.status_code not in _PASSING_STATUSES:
                return response
            pause = _retry_pause(response, attempt)
            print(f"books check: GET {path} answered {response.status_code}, asking again in {pause:g}s")
            await _sleep(pause)
        return await get_with_reconnect(self._client, url, self._reconnects, params=params or None)

    async def body(self, path: str, **params: str | int) -> Any:
        response = await self.get(path, **params)
        assert response.status_code == 200, (
            f"books check: GET {path} answered {response.status_code}: {response.text[:300]}"
        )
        return response.json()

    async def every(self, path: str, **filters: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        while True:
            page = await self.body(path, limit=_PAGE, offset=len(items), **filters)
            items += page["items"]
            if len(items) >= page["total"]:
                return items
            assert page["items"], f"books check: {path} reports {page['total']} items but returned {len(items)}"


def _entry(raw: dict[str, Any]) -> Entry:
    return Entry(
        id=raw["id"],
        user_id=raw["user_id"],
        memo=raw["memo"],
        status=raw["status"],
        entry_date=date.fromisoformat(raw["entry_date"]),
        void_reversal_entry_id=raw["void_reversal_entry_id"],
        lines=tuple(
            Line(
                account_id=line["account_id"],
                direction=line["direction"],
                amount=Decimal(str(line["amount"])),
                currency=line["currency"],
                fx_rate=None if line["fx_rate"] is None else Decimal(str(line["fx_rate"])),
            )
            for line in raw["lines"]
        ),
    )


async def _accounts(api: _UserApi, user_id: str, entries: list[Entry]) -> tuple[dict[str, Account], set[str]]:
    """The accounts that the user owns among those the entries use, and which of them is the processing account."""
    accounts = {raw["id"]: Account(raw["user_id"], raw["type"]) for raw in await api.every("/accounts")}
    processing: set[str] = set()
    for account_id in sorted({line.account_id for entry in entries for line in entry.lines} - set(accounts)):
        # Not in the list: a system account of this user, or nobody the user may see.
        response = await api.get("/reports/account-lineage", account_id=account_id)
        if response.status_code == 404:
            continue
        assert response.status_code == 200, f"books check: account lineage answered {response.status_code}"
        lineage = response.json()
        accounts[account_id] = Account(user_id, lineage["account_type"])
        if lineage["account_name"] == PROCESSING_ACCOUNT_NAME:
            processing.add(account_id)
    return accounts, processing


async def _statements(api: _UserApi, entries: list[Entry]) -> dict[str, tuple[int, Any]]:
    start, end = journey_books.statement_period(entries)
    period = {"start_date": start.isoformat(), "end_date": end.isoformat()}
    answers = (
        await api.get("/reports/balance-sheet", as_of_date=end.isoformat()),
        await api.get("/reports/income-statement", **period),
        await api.get("/reports/cash-flow", **period),
    )
    return {
        name: (answer.status_code, _statement_body(name, answer))
        for name, answer in zip(journey_books.STATEMENT_NAMES, answers, strict=True)
    }


def _statement_body(name: str, response: httpx.Response) -> dict[str, Any]:
    """The JSON object of the answer. A gateway's error page is not one: its text then stands for the detail."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        return body
    assert response.status_code != 200, f"books check: the {name} is not a JSON object: {response.text[:300]}"
    return {"detail": response.text[:300]}


async def read_books(
    access_tokens: list[str], *, transport: httpx.AsyncBaseTransport | None = None
) -> tuple[int, list[str]]:
    """``(posted entries, violations)`` over the books of the users of these tokens."""
    posted = 0
    violations: list[str] = []
    seen: set[str] = set()
    for token in access_tokens:
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            verify=e2e_tls_verify(APP_URL),
            timeout=60.0,
            transport=transport,
        ) as client:
            api = _UserApi(client)
            user_id = (await api.body("/auth/me"))["id"]
            if user_id in seen:
                continue
            seen.add(user_id)
            # The list holds the entries that count; a voided one is only under its status, and has to balance too.
            listed = await api.every("/journal-entries") + await api.every("/journal-entries", status_filter="void")
            entries = [_entry(raw) for raw in listed]
            if not entries:
                continue
            accounts, processing = await _accounts(api, user_id, entries)
            violations += journey_books.ownership_violations(entries, accounts)
            own_posted = [entry for entry in entries if entry.status in journey_books.POSTED]
            if not own_posted:
                continue
            posted += len(own_posted)
            base = (await api.body("/users/me/settings/base-currency"))["base_currency"]
            violations += journey_books.balance_violations(entries, base)
            active = journey_books.active_entries(entries)
            violations += journey_books.processing_violations(active, processing)
            if active:
                violations += journey_books.statement_violations(
                    user_id,
                    await _statements(api, active),
                    active,
                    accounts,
                    base,
                    verdict=journey_books.articulation_failures,
                    oracle=assert_triple_accounting_articulation,
                )
    return posted, violations


def refuse_unexplained_markers(node: Any) -> None:
    opt_out = node.get_closest_marker("no_ledger_journey")
    gap = node.get_closest_marker("known_invariant_gap")
    for marker in (opt_out, gap):
        if marker is not None and not marker.kwargs.get("reason"):
            pytest.fail(f"{marker.name} needs reason=...")
    if opt_out is not None and gap is not None:
        pytest.fail("a journey that posts nothing (no_ledger_journey) has no broken invariant to declare")


async def check_books(
    node: Any, access_tokens: list[str], *, transport: httpx.AsyncBaseTransport | None = None
) -> None:
    """Fail unless the books are what the markers of the test say they are.

    - no marker: the journey posted entries, and they break no invariant.
    - ``no_ledger_journey(reason="...")``: it posted none. A user was read, unless
      the marker says ``no_user=True``; then the journey must have used none.
    - ``known_invariant_gap("violation", ..., reason="...")``: exactly these
      invariants are broken today.
    """
    posted, found = await read_books(access_tokens, transport=transport)
    opt_out = node.get_closest_marker("no_ledger_journey")
    if opt_out is not None:
        if opt_out.kwargs.get("no_user"):
            assert not access_tokens, "no_ledger_journey(no_user=True) is false: the test used a user"
        else:
            assert access_tokens, "no user's books were read; a journey that uses none says no_user=True"
        assert posted == 0, f"no_ledger_journey is false: the test posted {posted} entries"
        return
    violations = journey_books.normalize(found if posted else [journey_books.NO_POSTED_ENTRY])
    gap = node.get_closest_marker("known_invariant_gap")
    expected = sorted(gap.args) if gap is not None else []
    assert violations == expected, (
        "Invariants broken after the journey:\n"
        + "\n".join(violations or ["(none)"])
        + ("" if gap is None else "\nDeclared by known_invariant_gap:\n" + "\n".join(expected))
    )
