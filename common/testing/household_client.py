"""Run the real backend and put the household's statements into one user's books over HTTP.

The server is ``uvicorn src.main:app`` on a database made for the run, with Postgres and an
S3-compatible store given by ``DATABASE_URL`` and ``S3_ENDPOINT``. Two things are stubbed, and
both come from the truth ledger: the model, and the exchange rates.

Approval follows the statement review page of the web app
(``apps/frontend/src/app/(main)/statements/[id]/page.tsx``), as a user would who knows which
account a statement belongs to: confirm source facts when the page asks for it, confirm flagged
rows as different transactions, choose the account, approve, and press "Auto-Fill" when the page
offers it.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import httpx

from common.testing.household_ledger import Ledger, Statement, render_statement

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "apps" / "backend"

DEFAULT_DATABASE_URL = "postgresql+asyncpg://postgres:postgres@127.0.0.1:55432/finance_report"
STUB_CONFIDENCE = 95
CLASSIFY_PROMPT = "Classify each personal-finance transaction"
NATURE_PROMPT = "Say what each account of one person holds"
_INDEX_LINE = re.compile(r'^\s*\{.*"index"\s*:\s*\d+.*\}\s*$')
WAIT_SECONDS = 90.0


class RunFailed(RuntimeError):
    """The measurement could not be made. It is not a difference from the truth."""


# --- The model, answered from the ledger ------------------------------------------------------


RowKey = tuple[str, str, Decimal, str, str]


def _row_key(day: str, direction: str, amount: Decimal, currency: str, text: str) -> RowKey:
    return day, direction.upper(), amount, currency, text


def _statement_answers(ledger: Ledger, statement: Statement) -> dict[RowKey, str | None]:
    """The answer to each row one statement prints; None for a row the model gives no answer for."""
    currency = ledger.accounts[statement.account].currency
    answers: dict[RowKey, str | None] = {}
    for row, text in ledger.listed(statement):
        direction = "IN" if row.amount > 0 else "OUT"
        key = _row_key(row.day.isoformat(), direction, abs(row.amount), currency, text)
        answers[key] = None if row.unanswered else row.category
    return answers


class ModelStub:
    """An OpenAI-compatible server that names the category the ledger states for each row."""

    def __init__(self, ledger: Ledger) -> None:
        self.statements = {s.id: _statement_answers(ledger, s) for s in ledger.statements}
        self.answers: dict[RowKey, str | None] = {}
        for answers in self.statements.values():
            self.answers.update(answers)
        self.calls: Counter[str] = Counter()
        self.answered: set[RowKey] = set()
        self.unknown_rows: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self._server: ThreadingHTTPServer | None = None

    def begin(self) -> None:
        """Forget what the previous upload order asked."""
        self.answered.clear()
        self.unknown_rows.clear()
        self.errors.clear()

    def check(self, statement_ids: Sequence[str]) -> dict[str, int]:
        """Fail unless every row of these statements that the ledger answers got its answer.

        The product reads a failed or empty model answer as "no suggestion" and goes on, so the
        books would look like a measurement of the product while they measure the stub.
        """
        if self.errors:
            raise RunFailed(f"the model stub failed {len(self.errors)} times: {self.errors[:3]}")
        if self.unknown_rows:
            raise RunFailed(f"the stub did not know the rows the product asked about: {self.unknown_rows[:3]}")
        rows: dict[RowKey, str | None] = {}
        for statement_id in statement_ids:
            rows.update(self.statements[statement_id])
        expected = {key for key, answer in rows.items() if answer is not None}
        silent = sorted(expected - self.answered)
        if not expected or silent:
            raise RunFailed(
                f"the model stub answered {len(expected) - len(silent)} of the {len(expected)} rows "
                f"the ledger answers; without an answer: {silent[:3]}"
            )
        return {
            "rows the ledger answers": len(expected),
            "answered by the stub": len(expected) - len(silent),
            "left without an answer by design": len(rows) - len(expected),
        }

    def reply(self, prompt: str) -> str | None:
        """The answer to one prompt, or None for a prompt that the ledger can not answer."""
        rows = [json.loads(line) for line in prompt.splitlines() if _INDEX_LINE.match(line)]
        if CLASSIFY_PROMPT in prompt:
            self.calls["classify"] += 1
            proposals = []
            for row in rows:
                key = _row_key(
                    row["date"], row["direction"], Decimal(row["amount"]), row["currency"], row["description"]
                )
                if key not in self.answers:
                    self.unknown_rows.append(row)
                elif self.answers[key] is not None:
                    self.answered.add(key)
                    proposals.append(
                        {
                            "index": row["index"],
                            "category": self.answers[key],
                            "confidence": STUB_CONFIDENCE,
                            "reason": "stated by the truth ledger",
                        }
                    )
            return json.dumps(proposals)
        if NATURE_PROMPT in prompt:
            self.calls["account nature"] += 1
            return json.dumps([{"index": row["index"], "nature": None} for row in rows])
        self.calls["unanswered: " + " ".join(prompt.split())[:60]] += 1
        return None

    def start(self) -> str:
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def _send(self, status: int, body: bytes, content_type: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                try:
                    self._answer()
                except Exception as exc:  # noqa: BLE001 - recorded, so that the run fails
                    stub.errors.append(f"{type(exc).__name__}: {exc}")
                    self._send(500, b'{"error": "the stub failed"}', "application/json")

            def _answer(self) -> None:
                request = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                parts = []
                for message in request.get("messages", []):
                    content = message.get("content")
                    if isinstance(content, str):
                        parts.append(content)
                    else:
                        parts += [str(item.get("text") or "") for item in content or [] if isinstance(item, dict)]
                content = stub.reply("\n".join(parts))
                if content is None:
                    self._send(400, b'{"error": "the stub has no answer"}', "application/json")
                    return
                head = {"id": "chatcmpl-stub", "created": 0, "model": str(request.get("model") or "stub")}
                usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
                if not request.get("stream"):
                    message = {"role": "assistant", "content": content}
                    body = {
                        **head,
                        "object": "chat.completion",
                        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                        "usage": usage,
                    }
                    self._send(200, json.dumps(body).encode(), "application/json")
                    return
                chunk = {**head, "object": "chat.completion.chunk"}
                first = {"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}
                last = {"index": 0, "delta": {}, "finish_reason": "stop"}
                frames = [{**chunk, "choices": [first]}, {**chunk, "choices": [last], "usage": usage}]
                stream = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n"
                self._send(200, stream.encode(), "text/event-stream")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


# --- The server -------------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _database_urls(base: str, name: str) -> tuple[str, str, str]:
    """(URL of the run's database for the app, the same for asyncpg, the server's admin URL)."""
    parts = urlsplit(base)
    plain = parts.scheme.split("+")[0]
    return (
        urlunsplit(parts._replace(path=f"/{name}")),
        urlunsplit(parts._replace(scheme=plain, path=f"/{name}")),
        urlunsplit(parts._replace(scheme=plain, path="/postgres")),
    )


async def _execute(url: str, statement: str, rows: Sequence[tuple[Any, ...]] | None = None) -> None:
    connection = await asyncpg.connect(url)
    try:
        if rows is None:
            await connection.execute(statement)
        else:
            await connection.executemany(statement, rows)
    finally:
        await connection.close()


async def _seed_rates(url: str, ledger: Ledger) -> None:
    """The ledger's constant rates, for every day a report may ask about."""
    first, last = ledger.start - timedelta(days=62), max(date.today(), ledger.end) + timedelta(days=1)
    rows = [
        (uuid.uuid4(), code, ledger.base_currency, rate, first + timedelta(days=offset), "household-ledger")
        for code, rate in ledger.rates.items()
        for offset in range((last - first).days + 1)
    ]
    await _execute(
        url,
        "INSERT INTO fx_rates (id, base_currency, quote_currency, rate, rate_date, source, created_at) "
        "VALUES ($1, $2, $3, $4, $5, $6, now())",
        rows,
    )


def _server_environment(database_url: str, model_url: str) -> dict[str, str]:
    """Built from nothing, so no real key and no proxy of the caller reaches the server."""
    kept = {name: os.environ[name] for name in ("PATH", "HOME", "LANG", "TMPDIR") if name in os.environ}
    return {
        **kept,
        "PYTHONPATH": os.pathsep.join((str(BACKEND), str(ROOT))),
        "ENVIRONMENT": "testing",
        "DATABASE_URL": database_url,
        "S3_ENDPOINT": os.environ.get("S3_ENDPOINT", "http://127.0.0.1:9000"),
        "S3_ACCESS_KEY": os.environ.get("S3_ACCESS_KEY", "minio"),
        "S3_SECRET_KEY": os.environ.get("S3_SECRET_KEY", "minio_local_secret"),
        "S3_BUCKET": os.environ.get("S3_BUCKET", "statements"),
        "SECRET_KEY": "household-book-secret-key-32-bytes",
        "LLM_PROVIDER": "zai",
        "LLM_API_KEY": "stub-key",
        "LLM_BASE_URL": model_url,
        "MARKET_DATA_LAZY_FETCH_ENABLED": "false",
        "API_RATE_LIMIT_REQUESTS": "1000000",
        "REGISTER_RATE_LIMIT_REQUESTS": "10000",
        "NO_PROXY": "127.0.0.1,localhost",
    }


@contextmanager
def running_backend(ledger: Ledger, model_url: str) -> Iterator[str]:
    """A migrated database of its own and a backend on it; both are gone afterwards."""
    name = f"household_book_{os.getpid()}"
    app_url, run_url, admin_url = _database_urls(os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL), name)
    asyncio.run(_execute(admin_url, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    asyncio.run(_execute(admin_url, f'CREATE DATABASE "{name}"'))
    env = _server_environment(app_url, model_url)
    server: subprocess.Popen[bytes] | None = None
    with tempfile.TemporaryDirectory() as scratch:
        log = Path(scratch) / "backend.log"
        try:
            migrated = subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                cwd=BACKEND,
                env=env,
                capture_output=True,
                text=True,
            )
            if migrated.returncode:
                raise RunFailed(f"the database migration failed:\n{migrated.stderr[-3000:]}")
            asyncio.run(_seed_rates(run_url, ledger))
            port = _free_port()
            with log.open("wb") as sink:
                server = subprocess.Popen(
                    [sys.executable, "-m", "uvicorn", "src.main:app", "--host", "127.0.0.1", "--port", str(port)],
                    cwd=BACKEND,
                    env=env,
                    stdout=sink,
                    stderr=subprocess.STDOUT,
                )
            url = f"http://127.0.0.1:{port}"
            _wait_until_healthy(url, server, log)
            yield url
        except BaseException:
            if log.exists():
                print(f"--- end of the backend log ---\n{log.read_text(errors='replace')[-6000:]}", file=sys.stderr)
            raise
        finally:
            if server is not None:
                server.terminate()
                try:
                    server.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
            asyncio.run(_execute(admin_url, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


def _wait_until_healthy(url: str, server: subprocess.Popen[bytes], log: Path) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise RunFailed(f"the backend stopped with exit code {server.returncode}")
        try:
            if httpx.get(f"{url}/health", timeout=5, trust_env=False).status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.2)
    raise RunFailed(f"the backend was not healthy after {WAIT_SECONDS:.0f} s")


# --- One user's books ----------------------------------------------------------------------------


@dataclass
class StatementOutcome:
    id: str
    uploaded: bool = False
    parsed: bool = False
    approved: bool = False
    problem: str = ""


@dataclass
class Books:
    """Everything one upload order left behind, as the public API reports it."""

    order: list[str]
    statements: list[StatementOutcome] = field(default_factory=list)
    steps: Counter[str] = field(default_factory=Counter)
    # Account id of the product -> the household accounts whose statements it received.
    held: dict[str, set[str]] = field(default_factory=dict)
    accounts: dict[str, dict[str, Any]] = field(default_factory=dict)
    entries: list[dict[str, Any]] = field(default_factory=list)
    balance_sheets: dict[date, dict[str, Any]] = field(default_factory=dict)
    income_statement: dict[str, Any] = field(default_factory=dict)
    cash_flow: dict[str, Any] = field(default_factory=dict)
    unmatched_rows: int = 0
    pending_matches: int = 0


def _ok(response: httpx.Response, action: str) -> Any:
    if not response.is_success:
        raise RunFailed(f"{action} answered {response.status_code}: {response.text[:500]}")
    return response.json()


def _problem(response: httpx.Response) -> str:
    try:
        detail = response.json().get("detail")
    except ValueError:
        detail = response.text
    return f"{response.status_code}: {str(detail)[:300]}"


class _Household:
    def __init__(self, client: httpx.Client, ledger: Ledger, books: Books, by_hand: bool) -> None:
        self.client, self.ledger, self.books, self.by_hand = client, ledger, books, by_hand
        self.account_ids: dict[str, str] = {}
        # Statement id of the product -> the household account the statement is of.
        self.sources: dict[str, str] = {}

    def get(self, path: str, **params: Any) -> Any:
        return _ok(self.client.get(path, params=params or None), f"GET {path}")

    def settle(self, statement_id: str) -> dict[str, Any]:
        """Wait, as the page does, until nothing is being parsed or classified."""
        deadline = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < deadline:
            statement = self.get(f"/statements/{statement_id}")
            runs = self.get(f"/statements/{statement_id}/runs")["items"]
            busy = any(run["state"] in ("requested", "running") for run in runs)
            if statement["status"] not in ("uploaded", "parsing") and not busy:
                return statement
            time.sleep(0.05)
        raise RunFailed(f"statement {statement_id} was still being processed after {WAIT_SECONDS:.0f} s")

    def create_account(self, key: str) -> str:
        account = self.ledger.accounts[key]
        body = {"name": account.name, "type": "LIABILITY" if account.card else "ASSET", "currency": account.currency}
        self.books.steps["accounts created by hand"] += 1
        return _ok(self.client.post("/accounts", json=body), "POST /accounts")["id"]

    def choose_account(self, key: str) -> str | None:
        """The account the user picks; None leaves the page's default, which creates one."""
        if not self.by_hand:
            return None
        if key in self.account_ids:
            return self.account_ids[key]
        institution = self.ledger.accounts[key].institution
        if sum(a.institution == institution for a in self.ledger.accounts.values()) > 1:
            self.account_ids[key] = self.create_account(key)
            return self.account_ids[key]
        return None

    def preselected_account(self, key: str, currency: str) -> str | None:
        """The account the form for the source facts selects by itself, as the page does."""
        account = self.ledger.accounts[key]
        matches = [a for a in self.pages("/accounts") if a["currency"] == currency]
        expected_type = "LIABILITY" if account.card else "ASSET"
        matches = [a for a in matches if a["type"] == expected_type] or matches
        named = [a for a in matches if account.institution.lower() in a["name"].lower()]
        if named:
            return named[0]["id"]
        return matches[0]["id"] if len(matches) == 1 else None

    def flagged_rows(self, source: Statement, base: str) -> str:
        """Answer the "possible duplicates" dialog. A non-empty answer ends the review.

        The dialog selects nothing by itself. Its one forward button says the rows are different
        transactions. For rows that an approved statement of another account holds, it says to
        reject the statement if that is the same account; the household knows whether it is.
        """
        conflicts = self.get(f"{base}/conflicts")
        kinds = [k for k in ("duplicates", "transfer_pairs", "other_statement_matches") if conflicts.get(k)]
        if not kinds or conflicts.get("resolved"):
            return ""
        for kind in kinds:
            self.books.steps[f"flagged: {kind.replace('_', ' ')}"] += 1
        same_account = any(
            self.sources.get(match["statement_id"]) == source.account
            for match in conflicts.get("other_statement_matches") or []
        )
        if same_account:
            self.books.steps["rejected as the same account"] += 1
            _ok(self.client.post(f"{base}/rejections", json={"notes": "The same account."}), "POST rejections")
            return "rejected: an approved statement of the same account holds its rows"
        self.books.steps["flagged rows confirmed as different"] += 1
        _ok(self.client.post(f"{base}/conflict-resolutions", json={}), "POST conflict-resolutions")
        return ""

    def put(self, source: Statement) -> None:
        outcome = StatementOutcome(source.id)
        self.books.statements.append(outcome)
        institution = self.ledger.accounts[source.account].institution
        uploaded = self.client.post(
            "/statements",
            files={"file": (source.filename, render_statement(self.ledger, source), "text/csv")},
            data={"institution": institution},
        )
        if uploaded.status_code != 202:
            outcome.problem = f"upload {_problem(uploaded)}"
            return
        outcome.uploaded = True
        statement_id = uploaded.json()["id"]
        self.sources[statement_id] = source.account
        statement = self.settle(statement_id)
        if statement["status"] == "rejected":
            outcome.problem = f"parse rejected: {statement.get('validation_error')}"
            return
        outcome.parsed = True
        if statement["status"] != "approved":
            outcome.problem = self.approve(source, statement_id)
            statement = self.settle(statement_id)
        outcome.approved = statement["status"] == "approved"
        if not outcome.approved and not outcome.problem:
            outcome.problem = f"left as {statement['status']}: {statement.get('validation_error')}"
        if outcome.approved and statement.get("account_id"):
            self.books.held.setdefault(statement["account_id"], set()).add(source.account)
            self.account_ids.setdefault(source.account, statement["account_id"])

    def approve(self, source: Statement, statement_id: str) -> str:
        """Approve as the review page does. An empty answer means the request succeeded."""
        base = f"/statements/{statement_id}"
        review = self.get(f"{base}/review")
        if problem := self.flagged_rows(source, base):
            return problem

        chosen = None if review.get("account_id") else self.choose_account(source.account)
        if review.get("source_envelope_reviewable") and not review.get("reviewed_envelope"):
            chosen = (
                chosen
                or review.get("account_id")
                or self.preselected_account(source.account, review["currency"])
                or self.create_account(source.account)
            )
            self.books.steps["source facts confirmed"] += 1
            envelope = {
                "source_result_digest": review["source_result_digest"],
                "account_id": chosen,
                "rationale": "The facts match the statement.",
                **{
                    name: review[name]
                    for name in ("currency", "period_start", "period_end", "opening_balance", "closing_balance")
                },
            }
            confirmed = self.client.post(f"{base}/review-envelopes", json=envelope)
            if not confirmed.is_success:
                return f"confirming source facts {_problem(confirmed)}"
            review = self.get(f"{base}/review")

        unclassified = any(
            (row.get("status") or "pending") == "pending"
            and not any(row.get(k) for k in ("category", "proposed_category", "confidence", "confidence_tier"))
            for row in self.get(base).get("transactions", [])
        )
        body: dict[str, Any] = {
            "create_account_if_missing": not review.get("account_id") and not chosen,
            "auto_fill_default_categories": unclassified,
        }
        if chosen and not review.get("account_id"):
            body["account_id"] = chosen
        if review.get("source_result_digest"):
            body["expected_source_result_digest"] = review["source_result_digest"]
        response = self.client.post(f"{base}/approvals", json=body)
        if response.status_code == 409 and response.json().get("error_id") == "economic_disposition_required":
            body["auto_fill_default_categories"] = True
            response = self.client.post(f"{base}/approvals", json=body)
        if body["auto_fill_default_categories"]:
            self.books.steps["Auto-Fill pressed"] += 1
        return "" if response.is_success else f"approval {_problem(response)}"

    def pages(self, path: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        while True:
            page = self.get(path, limit=100, offset=len(items))
            items += page["items"]
            if len(items) >= page["total"] or not page["items"]:
                return items

    def read(self) -> None:
        books = self.books
        books.accounts = {a["id"]: a for a in self.pages("/accounts")}
        books.entries = self.pages("/journal-entries")
        # The accounts of the system (Processing, the equity accounts) are not in the account list.
        for account_id in {line["account_id"] for entry in books.entries for line in entry["lines"]}:
            if account_id not in books.accounts:
                lineage = self.get("/reports/account-lineage", account_id=account_id)
                books.accounts[account_id] = {
                    "name": lineage["account_name"],
                    "type": lineage["account_type"],
                    "currency": lineage["currency"],
                }
        for day in self.ledger.checkpoints():
            books.balance_sheets[day] = self.get("/reports/balance-sheet", as_of_date=day.isoformat())
        period = {"start_date": self.ledger.start.isoformat(), "end_date": self.ledger.end.isoformat()}
        books.income_statement = self.get("/reports/income-statement", **period)
        books.cash_flow = self.get("/reports/cash-flow", **period)
        books.unmatched_rows = self.get("/reconciliation/unmatched")["total"]
        books.pending_matches = self.get("/reconciliation/pending")["total"]


def keep_books(url: str, ledger: Ledger, order: Sequence[str], user: Mapping[str, str], *, by_hand: bool) -> Books:
    """Register one user, upload and approve every statement in ``order``, then read the books.

    Without ``by_hand`` every choice is the one the page starts with. With it, the user makes an
    account for each account of an institution that holds several, and picks it at each review.
    """
    statements = {s.id: s for s in ledger.statements}
    books = Books(order=list(order))
    with httpx.Client(base_url=url, timeout=WAIT_SECONDS, trust_env=False) as client:
        registered = client.post("/auth/register", json=dict(user))
        token = _ok(registered, "POST /auth/register")["access_token"]
        client.headers["Authorization"] = f"Bearer {token}"
        household = _Household(client, ledger, books, by_hand)
        for statement_id in order:
            household.put(statements[statement_id])
        household.read()
    return books
