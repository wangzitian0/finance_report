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
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import httpx

from common.testing import household_pdf
from common.testing.household_coverage import Measure
from common.testing.household_ledger import (
    CORRECT_CATEGORY,
    PDF,
    REPLACE_STATEMENT,
    UPLOAD_AGAIN,
    VOID_ENTRY,
    Action,
    Ledger,
    Row,
    Statement,
    render_statement,
)

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "apps" / "backend"

DEFAULT_DATABASE_URL = "postgresql+asyncpg://postgres:postgres@127.0.0.1:55432/finance_report"
WAIT_SECONDS = 90.0
# What a new user's reports are in; a book in another currency sets its own.
DEFAULT_BASE_CURRENCY = "SGD"


class RunFailed(RuntimeError):
    """The measurement could not be made. It is not a difference from the truth."""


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


_STARTING = threading.Lock()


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
def running_backend(ledger: Ledger, model_url: str, measure: Measure | None = None) -> Iterator[str]:
    """A migrated database of its own and a backend on it; both are gone afterwards.

    With ``measure`` the backend runs under coverage, and what it executed is saved when it stops.
    """
    name = f"household_book_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    app_url, run_url, admin_url = _database_urls(os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL), name)
    env = _server_environment(app_url, model_url)
    server: subprocess.Popen[bytes] | None = None
    with tempfile.TemporaryDirectory() as scratch:
        log = Path(scratch) / "backend.log"
        try:
            # One backend at a time until it answers: two could otherwise pick the same free port,
            # and one book would then talk to the other's backend.
            with _STARTING:
                asyncio.run(_execute(admin_url, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
                asyncio.run(_execute(admin_url, f'CREATE DATABASE "{name}"'))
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
                    python = measure.command(sys.executable) if measure else [sys.executable]
                    server = subprocess.Popen(
                        [*python, "-m", "uvicorn", "src.main:app", "--host", "127.0.0.1", "--port", str(port)],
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


@dataclass(frozen=True)
class UserStep:
    """One thing the user did after the statements were in, and whether the product let them."""

    step: str
    done: bool
    note: str = ""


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
    # The books after the user's steps, and the steps.
    after: Books | None = None
    user_steps_taken: list[UserStep] = field(default_factory=list)


def statement_file(ledger: Ledger, statement: Statement) -> tuple[str, bytes, str]:
    """The file the household uploads for one statement: its name, bytes and media type."""
    if statement.format == PDF:
        content = household_pdf.render(household_pdf.document(ledger, statement))
        return statement.filename, content, "application/pdf"
    return statement.filename, render_statement(ledger, statement), "text/csv"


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


def _carries_account_number(name: str, number: str) -> bool:
    """`carriesAccountNumber` of the review page."""
    wanted = number.upper()
    words = re.split(r"[^0-9A-Z]+", re.sub(r"(\d)[- ](?=\d)", r"\1", name.upper()))
    return any(w.endswith(wanted) and re.fullmatch(r"[X\d]*", w[: -len(wanted)]) for w in words)


class _Household:
    def __init__(self, client: httpx.Client, ledger: Ledger, books: Books, by_hand: bool) -> None:
        self.client, self.ledger, self.books, self.by_hand = client, ledger, books, by_hand
        self.account_ids: dict[str, str] = {}
        # Statement id of the product -> the household account the statement is of.
        self.sources: dict[str, str] = {}
        # Statement id of the ledger -> the product's id of its latest upload.
        self.uploads: dict[str, str] = {}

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

    def preselected_account(self, key: str, currency: str, number: str | None) -> str | None:
        """The account the form for the source facts selects by itself, as the page does."""
        account = self.ledger.accounts[key]
        matches = [a for a in self.pages("/accounts") if a["currency"] == currency]
        expected_type = "LIABILITY" if account.card else "ASSET"
        matches = [a for a in matches if a["type"] == expected_type] or matches
        named = [a for a in matches if account.institution.lower() in a["name"].lower()]
        if number:  # only an account that shows the number that the statement states
            named = [a for a in named if _carries_account_number(a["name"], number)]
            return named[0]["id"] if named else None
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

    def upload(self, source: Statement, account_id: str = "") -> httpx.Response:
        """Upload one statement, for the account the user picks on the form, or for none."""
        data = {"institution": self.ledger.accounts[source.account].institution}
        if account_id:
            data["account_id"] = account_id
        return self.client.post("/statements", files={"file": statement_file(self.ledger, source)}, data=data)

    def put(self, source: Statement) -> StatementOutcome:
        """Upload one statement and review it until it is approved or the product refuses."""
        return self.take(source, self.upload(source))

    def take(self, source: Statement, uploaded: httpx.Response) -> StatementOutcome:
        outcome = StatementOutcome(source.id)
        if uploaded.status_code != 202:
            outcome.problem = f"upload {_problem(uploaded)}"
            return outcome
        outcome.uploaded = True
        statement_id = uploaded.json()["id"]
        self.sources[statement_id] = source.account
        self.uploads[source.id] = statement_id
        statement = self.settle(statement_id)
        if statement["status"] == "rejected":
            outcome.problem = f"parse rejected: {statement.get('validation_error')}"
            return outcome
        outcome.parsed = True
        if self.ledger.accounts[source.account].brokerage:
            return self.import_holdings(source, statement_id, outcome)
        if statement["status"] != "approved":
            outcome.problem = self.approve(source, statement_id)
            statement = self.settle(statement_id)
        outcome.approved = statement["status"] == "approved"
        if not outcome.approved and not outcome.problem:
            outcome.problem = f"left as {statement['status']}: {statement.get('validation_error')}"
        if outcome.approved and statement.get("account_id"):
            self.books.held.setdefault(statement["account_id"], set()).add(source.account)
            self.account_ids.setdefault(source.account, statement["account_id"])
        return outcome

    def import_holdings(self, source: Statement, statement_id: str, outcome: StatementOutcome) -> StatementOutcome:
        """A broker's statement is not approved: the page's "Import positions" button books it."""
        imported = self.client.post("/portfolio/brokerage-imports", json={"statement_id": statement_id})
        if not imported.is_success:
            outcome.problem = f"import of positions {_problem(imported)}"
            return outcome
        outcome.approved = True
        account_id = imported.json()["account_id"]
        self.books.held.setdefault(account_id, set()).add(source.account)
        self.account_ids.setdefault(source.account, account_id)
        return outcome

    # --- What the user does once every statement is in ----------------------------------------

    def act(self, action: Action) -> UserStep:
        name = f"{action.kind} {action.statement or action.event}"
        steps = {
            UPLOAD_AGAIN: self.upload_again,
            REPLACE_STATEMENT: self.replace_statement,
            VOID_ENTRY: self.void_entry,
            CORRECT_CATEGORY: self.correct_category,
        }
        done, note = steps[action.kind](action)
        return UserStep(name, done, note)

    def _statement(self, statement_id: str) -> Statement:
        return next(s for s in self.ledger.statements if s.id == statement_id)

    def upload_again(self, action: Action) -> tuple[bool, str]:
        source = self._statement(action.statement)
        uploaded = self.upload(source)
        if uploaded.status_code == 409:
            return True, "refused: 409"
        outcome = self.take(source, uploaded)
        return outcome.uploaded, f"accepted as a new upload; {outcome.problem or 'approved'}"

    def replace_statement(self, action: Action) -> tuple[bool, str]:
        source = self._statement(action.statement)
        statement_id = self.uploads.get(source.id)
        if statement_id is None:
            return False, "the statement was never uploaded"
        deleted = self.client.delete(f"/statements/{statement_id}")
        if not deleted.is_success:
            return False, f"delete {_problem(deleted)}"
        outcome = self.put(source)
        return outcome.approved, outcome.problem

    def _rows(self, event: str) -> tuple[Row, set[str]]:
        """The row of an income or expense, and every description a statement prints for it."""
        row = next(r for r in self.ledger.rows if r.event == event)
        texts = {s.reworded.get(event, row.text) for s in self.ledger.statements if s.account == row.account}
        return row, texts

    def void_entry(self, action: Action) -> tuple[bool, str]:
        row, texts = self._rows(action.event)
        found = [
            entry
            for entry in self.pages("/journal-entries")
            if entry["status"] in ("posted", "reconciled")
            and entry["memo"] in texts
            and entry["entry_date"] == row.day.isoformat()
            and any(Decimal(line["amount"]) == abs(row.amount) for line in entry["lines"])
        ]
        if not found:
            return False, "no entry books the row"
        voided = self.client.post(f"/journal-entries/{found[0]['id']}/voidings", json={"reason": "Not ours."})
        if not voided.is_success:
            return False, f"void {_problem(voided)}"
        return True, "" if len(found) == 1 else f"{len(found)} entries book the row; one voided"

    def correct_category(self, action: Action) -> tuple[bool, str]:
        row, texts = self._rows(action.event)
        for source in self.ledger.statements:
            statement_id = self.uploads.get(source.id)
            if statement_id is None or source.account != row.account:
                continue
            for txn in self.get(f"/statements/{statement_id}").get("transactions", []):
                if (
                    txn["txn_date"] == row.day.isoformat()
                    and txn["description"] in texts
                    and Decimal(txn["amount"]) == abs(row.amount)
                ):
                    body = {"transaction_id": txn["id"], "corrected_category": action.category}
                    corrected = self.client.post("/statements/corrections", json=body)
                    if not corrected.is_success:
                        return False, f"correction {_problem(corrected)}"
                    return True, ""
        return False, "no uploaded statement holds the row"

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
                or self.preselected_account(source.account, review["currency"], review.get("account_last4"))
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


def keep_books(
    url: str,
    ledger: Ledger,
    order: Sequence[str],
    user: Mapping[str, str],
    *,
    by_hand: bool,
    actions: bool = False,
) -> Books:
    """Register one user, upload and approve every statement in ``order``, then read the books.

    Without ``by_hand`` every choice is the one the page starts with. With it, the user makes an
    account for each account of an institution that holds several, and picks it at each review.
    With ``actions`` the user then takes the ledger's steps, and the books are read again into
    ``Books.after``.
    """
    statements = {s.id: s for s in ledger.statements}
    books = Books(order=list(order))
    with httpx.Client(base_url=url, timeout=WAIT_SECONDS, trust_env=False) as client:
        registered = client.post("/auth/register", json=dict(user))
        token = _ok(registered, "POST /auth/register")["access_token"]
        client.headers["Authorization"] = f"Bearer {token}"
        if ledger.base_currency != DEFAULT_BASE_CURRENCY:
            setting = client.put("/users/me/settings/base-currency", json={"base_currency": ledger.base_currency})
            _ok(setting, "PUT /users/me/settings/base-currency")
        household = _Household(client, ledger, books, by_hand)
        for statement_id in order:
            books.statements.append(household.put(statements[statement_id]))
        household.read()
        if actions:
            after = Books(order=books.order, statements=books.statements, steps=Counter(books.steps))
            after.held = {account: set(held) for account, held in books.held.items()}
            household.books = after
            after.user_steps_taken = [household.act(action) for action in ledger.actions]
            household.read()
            books.after = after
    return books
