"""A pile of real files in, the financial report out, beside the report its owner published.

Usage::

    LLM_API_KEY=<key> python -m common.testing.files_to_report [CASE ...]
    LLM_API_KEY=<key> python -m common.testing.files_to_report club --budget 0 30000 unlimited
    python -m common.testing.files_to_report --app https://report-staging.zitian.party

Each case of ``data/files_to_report/`` names a public file by address and SHA-256, the pages that are
one statement each, and the totals of the owner's own report. One user uploads every statement at once and
reads the balance sheet and the income statement. Then the user says the account of each file that waits,
and reads them again. The real model answers.

The file and the model's answers are cached on the machine, so a second run downloads nothing and pays
only for the requests that the code changed. Neither is committed. With ``--app`` the files go to a deployed
app, which asks the model itself; Staging gets them every night. The exit code is 1 when a file or a total is
wrong, or money between two own accounts is booked as income and spending. No merge waits for it.

Right totals alone prove little: they follow from the balances that the bank prints. So the page also says how
much of the money has a real category.

A guess is a real category too. Where the owner's books give totals by category, a case lists them as
``by_category``, and the page says how much of that money the income statement has in the owner's category, how
much in another one, and how much is still to confirm. It changes no exit code.

After the first pass the app looks at the pictures in the files, within a token budget. ``--budget`` runs a case once
for each budget and adds the curve: the tokens that the looking cost, and what each budget got right.
"""

from __future__ import annotations

import argparse
import os
import re
import time
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import fitz
import httpx
import yaml
from infra2_sdk.llm import LlmReplayServer
from src.book import CATEGORIES

from common.testing import household_client as product
from common.testing.pinned_file import CACHE, fetch

CASES = Path(__file__).parent / "data" / "files_to_report"
MODEL_URL = "https://api.z.ai/api/coding/paas/v4"
WAIT_SECONDS = 900
NEAR = timedelta(days=3)
#: The lines of a report that say nothing about the money on them.
NO_CATEGORY = re.compile(r"\b(General|Other|Unclassified|To confirm|Unexplained)\b", re.IGNORECASE)


def load(name: str) -> dict[str, Any]:
    """A case, with the address of its pack beside each file. A case of ``cases`` uploads all their files."""
    case = yaml.safe_load((CASES / f"{name}.yaml").read_text(encoding="utf-8"))
    if "cases" in case:
        case["files"] = {
            f"{part}/{file}": spec
            for part in case["cases"]
            for file, spec in load(part)["files"].items()
        }
        return case
    pack = {"url": case["url"], "sha256": case["sha256"]}
    case["files"] = {name: pack | spec for name, spec in case["files"].items()}
    return case


def pages(document: bytes, numbers: Sequence[int]) -> bytes:
    """One statement of the pack, as a file of its own. The same pages give the same bytes."""
    with fitz.open(stream=document, filetype="pdf") as pack, fitz.open() as statement:
        for number in numbers:
            statement.insert_pdf(pack, from_page=number - 1, to_page=number - 1)
        return statement.tobytes(garbage=3, no_new_id=True)


@dataclass
class Result:
    case: dict[str, Any]
    # What became of each file: "in the books", or why not.
    files: dict[str, str] = field(default_factory=dict)
    pressed: Counter[str] = field(default_factory=Counter)
    totals: dict[str, Decimal] = field(default_factory=dict)
    # The same totals before the person pressed anything, and the files that were in the books by then.
    unpressed: dict[str, Decimal] = field(default_factory=dict)
    by_itself: int = 0
    lines: list[tuple[str, str, Decimal]] = field(default_factory=list)
    # Money that seems to have moved between two of the own accounts, and is booked as income and as spending.
    moved: Decimal = Decimal("0")
    seconds: float = 0
    model: str = "the app asked it"
    # The token budget for the pictures, None: the app's own. What the looking cost, and when the first pass was done.
    budget: int | None = None
    tokens: int = 0
    first_seconds: float = 0

    @property
    def is_wrong(self) -> bool:
        return (
            bool(self.moved)
            or any(state != "in the books" for state in self.files.values())
            or any(
                self.totals.get(name) != Decimal(stated)
                for name, stated in self.case["report"].items()
            )
        )

    def with_a_category(self, side: str) -> str:
        """The share of the income or of the spending that says what it was."""
        lines = [(name, amount) for of, name, amount in self.lines if of == side]
        total = sum(abs(amount) for _, amount in lines)
        named = sum(abs(a) for name, a in lines if not NO_CATEGORY.search(name))
        return f"{100 * named / total:.0f} %" if total else "nothing booked"


def moved_between_own_accounts(
    entries: Sequence[dict[str, Any]], accounts: Sequence[dict[str, Any]]
) -> Decimal:
    """What left one own account as spending and reached another as income: one amount, at most three days apart.

    It is read from the entries, not from the product's idea of a transfer. The accounts of the system are not listed.
    """
    kind = {account["id"]: account["type"].upper() for account in accounts}
    out, back = [], []
    for entry in entries:
        if entry["status"] not in ("posted", "reconciled") or entry.get("is_reversal"):
            continue
        sides: dict[str | None, list[dict[str, Any]]] = {}
        for line in entry["lines"]:
            sides.setdefault(kind.get(line["account_id"]), []).append(line)
        own = [*sides.get("ASSET", []), *sides.get("LIABILITY", [])]
        if len(own) != 1:
            continue
        [line] = own
        leg = (
            date.fromisoformat(entry["entry_date"]),
            line["account_id"],
            (line["currency"], Decimal(str(line["amount"]))),
        )
        came = line["direction"].upper() == "DEBIT"
        if ("INCOME" if came else "EXPENSE") in sides:
            (back if came else out).append(leg)
    moved = Decimal("0")
    for day, account, amount in sorted(out):
        match = next(
            (
                leg
                for leg in sorted(back)
                if leg[2] == amount and leg[1] != account and abs(leg[0] - day) <= NEAR
            ),
            None,
        )
        if match:
            back.remove(match)
            moved += amount[1]
    return moved


class _User:
    def __init__(self, client: httpx.Client, result: Result) -> None:
        self.client, self.result = client, result

    def get(self, path: str, **params: Any) -> Any:
        return product._ok(self.client.get(path, params=params or None), f"GET {path}")

    def pages(self, path: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        while True:
            page = self.get(path, limit=100, offset=len(found))
            found += page["items"]
            if not page["items"] or len(found) >= page["total"]:
                return found

    def wait_for_looks(self, statements: Sequence[str]) -> None:
        """Wait until no look at the pictures goes on, and count what the looks cost."""
        deadline, quiet = time.monotonic() + WAIT_SECONDS, 0
        # Twice, because one run ends a moment before the next one is asked for.
        while time.monotonic() < deadline and quiet < 2:
            runs = [run for of in statements for run in self.get(f"/statements/{of}/runs")["items"]]
            busy = any(run["state"] in ("requested", "running") for run in runs)
            quiet = 0 if busy else quiet + 1
            time.sleep(1)
        self.result.tokens = sum(run.get("tokens") or 0 for run in runs)

    def settle(self, statement_id: str) -> dict[str, Any] | None:
        """Wait as the page does. None: still being read when a person would long have given up."""
        deadline = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < deadline:
            # The runs first: a run that ends between the two reads must not leave an old status.
            runs = self.get(f"/statements/{statement_id}/runs")["items"]
            statement = self.get(f"/statements/{statement_id}")
            # A look at the pictures comes after the reports are there, and is waited for on its own.
            if any(run["state"] in ("requested", "running") and run["kind"] != "look" for run in runs):
                pass
            elif statement["status"] not in ("uploaded", "parsing"):
                return statement
            elif runs and all(
                run["state"] == "failed" for run in runs if run["kind"] == "extract"
            ):
                return None
            time.sleep(1)
        return None

    def say_account(self, statement_id: str, card: bool) -> str:
        """The one thing a person does with a file that waits. An empty answer means it is in the books."""
        account = self.account(self.get(f"/statements/{statement_id}"), card)
        response = self.client.patch(f"/statements/{statement_id}", json={"account_id": account})
        if not response.is_success:
            return f"its account is not taken: {product._problem(response)}"
        statement = self.settle(statement_id)
        if statement is None or statement["status"] != "approved":
            return f"not in the books: {statement and statement.get('validation_error')}"
        return ""

    def account(self, statement: dict[str, Any], card: bool) -> str:
        bank, number = (
            statement.get("institution") or "",
            statement.get("account_last4") or "",
        )
        for account in self.get("/accounts", limit=100)["items"]:
            if (
                account["currency"] == statement["currency"]
                and bank in account["name"]
                and number in account["name"]
            ):
                return account["id"]
        self.result.pressed["account created by hand"] += 1
        body = {
            "name": f"{bank} {number}",
            "type": "LIABILITY" if card else "ASSET",
            "currency": statement["currency"],
        }
        return product._ok(self.client.post("/accounts", json=body), "POST /accounts")[
            "id"
        ]

    def read(self) -> None:
        case, result = self.result.case, self.result
        result.lines = []
        sheet = self.get("/reports/balance-sheet", as_of_date=str(case["end"]))
        income = self.get(
            "/reports/income-statement",
            start_date=str(case["start"]),
            end_date=str(case["end"]),
        )
        for report, names in (
            (sheet, ("assets", "liabilities")),
            (income, ("income", "expenses")),
        ):
            for name in names:
                result.totals[name] = Decimal(str(report[f"total_{name}"]))
                result.lines += [
                    (name, line["name"], Decimal(str(line["amount"])))
                    for line in report[name]
                ]
        result.totals["net_worth"] = (
            result.totals["assets"] - result.totals["liabilities"]
        )


def local(case: dict[str, Any], budget: int | None = None) -> Result:
    """Run on the working tree's own backend, with a database that is gone afterwards."""
    answers = CACHE / "answers"
    answers.mkdir(parents=True, exist_ok=True)
    book = SimpleNamespace(
        start=case["start"], end=date.today(), rates={}, base_currency=case["currency"]
    )
    key = os.environ.get("LLM_API_KEY", "")
    with (
        LlmReplayServer(answers, upstream_url=MODEL_URL, upstream_api_key=key) as model,
        product.running_backend(book, model.base_url) as url,
        httpx.Client(base_url=url, timeout=WAIT_SECONDS, trust_env=False) as client,
    ):
        result = run(case, client, budget)
        result.model = f"{model.recorded} answers paid for, {model.served} from the cache"
        return result


def deployed(case: dict[str, Any], app: str, budget: int | None = None) -> Result:
    with httpx.Client(base_url=f"{app.rstrip('/')}/api", timeout=120) as client:
        return run(case, client, budget)


def run(case: dict[str, Any], client: httpx.Client, budget: int | None = None) -> Result:
    result, started = Result(case, budget=budget), time.monotonic()
    person = {
        "email": f"e2e-files-{uuid.uuid4().hex[:8]}@test.example.com",
        "password": uuid.uuid4().hex,
        "name": "U",
    }
    token = product._ok(
        client.post("/auth/register", json=person), "POST /auth/register"
    )["access_token"]
    client.headers["Authorization"] = f"Bearer {token}"
    setting = client.put(
        "/users/me/settings/base-currency",
        json={"base_currency": case["currency"]},
    )
    product._ok(setting, "PUT /users/me/settings/base-currency")
    if budget is not None:
        setting = client.patch("/users/me/settings", json={"look_budget_tokens": budget})
        product._ok(setting, "PATCH /users/me/settings")
    user, uploads = _User(client, result), {}
    for name, spec in case["files"].items():
        content = pages(fetch(spec["url"], spec["sha256"]), spec["pages"])
        response = client.post(
            "/statements",
            files={
                "file": (f"{name.replace('/', '-')}.pdf", content, "application/pdf")
            },
        )
        uploads[name] = product._ok(response, f"uploading {name}")["id"]
    read = {name: user.settle(statement_id) for name, statement_id in uploads.items()}
    result.first_seconds = time.monotonic() - started
    user.wait_for_looks(list(uploads.values()))
    user.read()
    result.unpressed = dict(result.totals)
    result.by_itself = sum(
        statement is not None and statement["status"] == "approved"
        for statement in read.values()
    )
    for name, statement in read.items():
        if statement is None:
            result.files[name] = "never read"
        elif statement["status"] == "rejected":
            result.files[name] = f"rejected: {statement.get('validation_error')}"
        elif statement["status"] == "approved":
            result.files[name] = "in the books"
        else:
            card = bool(case["files"][name].get("card"))
            result.files[name] = user.say_account(uploads[name], card) or "in the books"
    user.wait_for_looks(list(uploads.values()))
    user.read()
    result.moved = moved_between_own_accounts(
        user.pages("/journal-entries"), user.pages("/accounts")
    )
    result.seconds = time.monotonic() - started
    return result


def owners_shares(
    case: dict[str, Any], lines: Sequence[tuple[str, str, Decimal]]
) -> dict[str, tuple[Decimal, Decimal, Decimal]]:
    """For each side, ``(the owner's money, how much is in the same category, how much in another one)``.

    Two errors that cancel in one category are not seen, nor a wrong one where the owner's money is not there yet.
    """
    shares = {}
    for side, groups in case.get("by_category", {}).items():
        held: Counter[str] = Counter()
        for of, name, amount in lines:
            # "Other" is a category too: money given away has no other one.
            if of == side and "to confirm" not in name.lower():
                held[name] += amount
        real, matched, owned = sum(held.values()), Decimal("0"), Decimal("0")
        # The narrowest first, so that a wide line does not take what only a narrow one can.
        for stated, categories in sorted(groups, key=lambda group: len(group[1])):
            left = Decimal(stated)
            for name in (CATEGORIES[category].account for category in categories):
                take = min(left, held[name])
                held[name] -= take
                left -= take
            owned += Decimal(stated)
            matched += Decimal(stated) - left
        # Money that the owner does not name may be in any category: only what is surely right counts.
        unnamed = Decimal(case["report"][side]) - owned
        shares[side] = (owned, max(Decimal("0"), matched - unnamed), real - matched)
    return shares


def in_the_owners_category(
    case: dict[str, Any], lines: Sequence[tuple[str, str, Decimal]]
) -> list[str]:
    """How much of the owner's money the income statement has in the owner's category."""
    if "by_category" not in case:
        return ["The owner's books give no totals by category."]
    table = [
        "| category | owner's | the same | another | to confirm |",
        "|---|---:|---:|---:|---:|",
    ]
    for side, (owned, same, another) in owners_shares(case, lines).items():
        cells = " | ".join(
            f"{value:,.2f} ({100 * value / owned:.0f} %)"
            for value in (same, another, owned - same - another)
        )
        table.append(f"| {side} | {owned:,.2f} | {cells} |")
    return table


def curve(results: Sequence[Result]) -> str:
    """What each token budget for the pictures cost and got. The shares are of the spending."""
    lines = [
        "| budget | tokens used | right | another | to confirm | difference | own transfers | with a category |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for result in results:
        difference = sum(abs(result.totals[name] - Decimal(stated)) for name, stated in result.case["report"].items())
        owned, same, another = owners_shares(result.case, result.lines).get("expenses", (0, 0, 0))
        shares = [f"{100 * of / owned:.0f} %" if owned else "-" for of in (same, another, owned - same - another)]
        budget = "default" if result.budget is None else f"{result.budget:,}"
        lines.append(
            f"| {budget} | {result.tokens:,} | {' | '.join(shares)} | {difference:,.2f} | {result.moved:,.2f} "
            f"| {result.with_a_category('expenses')} |"
        )
    return "\n".join(lines) + "\n"


def render(result: Result) -> str:
    """The owner's report beside the product's."""
    case, held = (
        result.case,
        sum(state == "in the books" for state in result.files.values()),
    )
    lines = [
        f"### {case['title']}",
        "",
        f"{held} of {len(result.files)} files are in the books, after {result.seconds:.0f} s. "
        f"{result.by_itself} got there before the person pressed anything.",
        *(
            f"- {name}: {state}"
            for name, state in result.files.items()
            if state != "in the books"
        ),
        "",
        "| total | owner's report | product | difference | difference before any press |",
        "|---|---:|---:|---:|---:|",
    ]
    for name, stated in case["report"].items():
        truth, booked = Decimal(stated), result.totals[name]
        lines.append(
            f"| {name.replace('_', ' ')} | {truth:,.2f} | {booked:,.2f} | {booked - truth:,.2f} "
            f"| {result.unpressed[name] - truth:,.2f} |"
        )
    lines += [
        "",
        f"Own transfers booked as income and spending: {result.moved:,.2f}.",
        f"With a real category: {result.with_a_category('income')} of the income, "
        f"{result.with_a_category('expenses')} of the spending.",
        "",
        *in_the_owners_category(case, result.lines),
        "",
        f"The pictures cost {result.tokens:,} tokens. The reports were there after {result.first_seconds:.0f} s.",
        "Pressed: "
        + (
            ", ".join(f"{n} x {what}" for what, n in result.pressed.items())
            or "nothing"
        ),
        "",
    ]
    lines += [f"- {side}: {name} {amount:,.2f}" for side, name, amount in result.lines]
    lines += ["", f"Model: {result.model}."]
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    known = sorted(path.stem for path in CASES.glob("*.yaml"))
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "case", nargs="*", choices=[*known, []], help="default: every case"
    )
    parser.add_argument("--app", help="address of a deployed app; default: a local one")
    parser.add_argument(
        "--budget",
        nargs="+",
        default=["default"],
        help="token budgets for the pictures: numbers, 'default', 'unlimited'; several give a curve",
    )
    args, wrong = parser.parse_args(argv), False
    named = {"default": None, "unlimited": 10**9}
    budgets = [named[of] if of in named else int(of) for of in args.budget]
    for name in args.case or known:
        case = load(name)
        try:
            results = [
                deployed(case, args.app, **of) if args.app else local(case, **of)
                for of in ({} if budget is None else {"budget": budget} for budget in budgets)
            ]
        except (httpx.HTTPError, ValueError, product.RunFailed) as problem:
            # One pack that is gone, or that the app breaks on, does not hide the others.
            print(f"### {case['title']}\n\nNo report: {problem}\n")
            wrong = True
        else:
            print(render(results[-1]))
            if len(results) > 1:
                print(curve(results))
            wrong |= any(result.is_wrong for result in results)
    return int(wrong)


if __name__ == "__main__":
    raise SystemExit(main())
