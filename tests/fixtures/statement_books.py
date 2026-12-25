"""Wait for a file to be in the books, and say its account when it waits for that, as a person does."""

from __future__ import annotations

from asyncio import sleep
from collections.abc import Awaitable, Callable, Mapping
from time import monotonic
from time import sleep as blocking_sleep
from typing import Any, Protocol

# A classify run ends within 180 s (CLASSIFICATION_PHASE_DEADLINE_SECONDS in transaction_classification.py of the
# backend). The limit adds a margin. ``common/`` does not import ``apps/backend``.
RUN_POLL_SECONDS = 1.0
RUN_WAIT_SECONDS = 240.0
ACTIVE_RUN_STATES = frozenset({"requested", "running"})


class _Response(Protocol):
    status_code: int
    text: str

    def json(self) -> dict[str, Any]: ...


# An async function that sends one GET request. A journey passes one that reconnects (#2911).
Getter = Callable[[str], Awaitable[_Response]]


class _Client(Protocol):
    def get(self, path: str) -> Awaitable[_Response]: ...

    def post(
        self, path: str, json: dict[str, Any] | None = None
    ) -> Awaitable[_Response]: ...

    def patch(
        self, path: str, json: dict[str, Any] | None = None
    ) -> Awaitable[_Response]: ...


async def _send_get(client: _Client, get: Getter | None, url: str) -> _Response:
    """Send one GET request through ``get`` when the caller passes it, and through ``client.get`` otherwise."""
    return await (client.get(url) if get is None else get(url))


def _require_success(response: _Response, *, action: str) -> dict[str, Any]:
    if not 200 <= response.status_code < 300:
        raise AssertionError(
            f"{action} failed with HTTP {response.status_code}: {response.text}"
        )
    return response.json()


def has_active_run(runs: Mapping[str, Any]) -> bool:
    """True when ``GET /statements/{id}/runs`` lists a run that is requested or running."""
    return any(run.get("state") in ACTIVE_RUN_STATES for run in runs.get("items", ()))


async def wait_for_statement_runs(
    client: _Client, get: Getter | None, runs_url: str
) -> None:
    """Poll the runs list until no run is active (#2994).

    Setting the account answers 409 with ``active_run_id`` while a run is active, for example the classify run
    that follows each extraction. At the limit this returns and does not raise: the caller then gets the honest
    answer of the server.
    """
    deadline = monotonic() + RUN_WAIT_SECONDS
    while True:
        runs = _require_success(
            await _send_get(client, get, runs_url), action="statement runs lookup"
        )
        if not has_active_run(runs) or monotonic() >= deadline:
            return
        await sleep(RUN_POLL_SECONDS)


def wait_for_statement_runs_sync(client: Any, runs_url: str) -> None:
    """The blocking twin of ``wait_for_statement_runs`` for the scripts that use a synchronous client."""
    deadline = monotonic() + RUN_WAIT_SECONDS
    last_log = monotonic()
    while True:
        response = client.get(runs_url)
        _require_success(response, action="statement runs lookup")
        if not has_active_run(response.json()) or monotonic() >= deadline:
            return
        if monotonic() - last_log >= 20.0:
            print(f"[statement-books] waiting on {runs_url}...", flush=True)
            last_log = monotonic()
        blocking_sleep(RUN_POLL_SECONDS)


async def put_statement_in_books(
    client: _Client,
    *,
    api_url: Callable[[str], str],
    statement_id: str,
    get: Getter | None = None,
) -> dict[str, Any]:
    """Wait for the runs, and give a file that still waits an account of its own."""
    await wait_for_statement_runs(
        client, get, api_url(f"/statements/{statement_id}/runs")
    )
    path = api_url(f"/statements/{statement_id}")
    statement = _require_success(
        await _send_get(client, get, path), action="statement lookup"
    )
    if statement["status"] == "parsed":
        currency = statement.get("currency") or "SGD"
        account = _require_success(
            await client.post(
                api_url("/accounts"),
                json={
                    "name": f"E2E source {currency}",
                    "type": "ASSET",
                    "currency": currency,
                },
            ),
            action="account creation",
        )
        statement = _require_success(
            await client.patch(path, json={"account_id": account["id"]}),
            action="setting the account of the file",
        )
    if statement["status"] != "approved":
        raise AssertionError(
            f"the file is not in the books: status={statement['status']} {statement.get('validation_error')!r}"
        )
    return statement
