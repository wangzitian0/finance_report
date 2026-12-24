"""A pile of real files in, the financial report out, beside the report its owner published.

Usage::

    LLM_API_KEY=<key> python -m common.testing.files_to_report [CASE ...]
    python -m common.testing.files_to_report --app https://report-staging.zitian.party

Each case of ``data/files_to_report/`` names a public file by address and SHA-256, the pages that are
one statement each, and the totals of the owner's own report. One user uploads every statement at once,
presses the review page's default button on each one that waits, and reads the balance sheet and the
income statement. The real model answers.

The file and the model's answers are cached on the machine, so a second run downloads nothing and pays
only for the requests that the code changed. Neither is committed. With ``--app`` the files go to a deployed
app, which asks the model itself; Staging gets them every night. The exit code is 1 when a file or a total is
wrong. No merge waits for it.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import tempfile
import time
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import fitz
import httpx
import yaml
from infra2_sdk.llm import LlmReplayServer

from common.testing import household_client as product

CASES = Path(__file__).parent / "data" / "files_to_report"
CACHE = Path.home() / ".cache" / "finance_report" / "files_to_report"
MODEL_URL = "https://api.z.ai/api/coding/paas/v4"
WAIT_SECONDS = 900
CONFLICTS = ("duplicates", "transfer_pairs", "other_statement_matches")


def fetch(
    url: str,
    sha256: str,
    cache: Path = CACHE,
    *,
    transport: httpx.BaseTransport | None = None,
) -> bytes:
    """The pinned file, from the machine if it is there. Another file at the address is refused."""
    path = cache / sha256
    if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == sha256:
        return path.read_bytes()
    with httpx.Client(transport=transport, timeout=60, follow_redirects=True) as client:
        response = client.get(url)
    response.raise_for_status()
    if hashlib.sha256(response.content).hexdigest() != sha256:
        raise ValueError(f"{url} is not the pinned file any more")
    cache.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=cache)
    with os.fdopen(handle, "wb") as sink:
        sink.write(response.content)
    os.replace(temporary, path)
    return response.content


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
    lines: list[tuple[str, str, Decimal]] = field(default_factory=list)
    seconds: float = 0
    model: str = "the app asked it"

    @property
    def is_wrong(self) -> bool:
        return any(state != "in the books" for state in self.files.values()) or any(
            self.totals.get(name) != Decimal(stated)
            for name, stated in self.case["report"].items()
        )


class _User:
    def __init__(self, client: httpx.Client, result: Result) -> None:
        self.client, self.result = client, result

    def get(self, path: str, **params: Any) -> Any:
        return product._ok(self.client.get(path, params=params or None), f"GET {path}")

    def settle(self, statement_id: str) -> dict[str, Any] | None:
        """Wait as the page does. None: still being read when a person would long have given up."""
        deadline = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < deadline:
            statement = self.get(f"/statements/{statement_id}")
            runs = self.get(f"/statements/{statement_id}/runs")["items"]
            if any(run["state"] in ("requested", "running") for run in runs):
                pass
            elif statement["status"] not in ("uploaded", "parsing"):
                return statement
            elif runs and all(
                run["state"] == "failed" for run in runs if run["kind"] == "extract"
            ):
                return None
            time.sleep(1)
        return None

    def approve(self, statement_id: str, card: bool) -> str:
        """The page's own choices, one after another. An empty answer means the statement is approved."""
        base, pressed = f"/statements/{statement_id}", self.result.pressed
        conflicts = self.get(f"{base}/conflicts")
        if not conflicts.get("resolved") and any(
            conflicts.get(kind) for kind in CONFLICTS
        ):
            pressed["flagged rows are different"] += 1
            product._ok(
                self.client.post(f"{base}/conflict-resolutions", json={}),
                "POST conflict-resolutions",
            )
        review, chosen = self.get(f"{base}/review"), None
        if review.get("source_envelope_reviewable") and not review.get(
            "reviewed_envelope"
        ):
            pressed["facts confirmed"] += 1
            chosen = review.get("account_id") or self.account(review, card)
            facts = (
                "source_result_digest",
                "currency",
                "period_start",
                "period_end",
                "opening_balance",
            )
            body = {name: review[name] for name in (*facts, "closing_balance")}
            body |= {
                "account_id": chosen,
                "rationale": "The facts match the statement.",
            }
            confirmed = self.client.post(f"{base}/review-envelopes", json=body)
            if not confirmed.is_success:
                return f"its facts cannot be confirmed: {product._problem(confirmed)}"
            review = self.get(f"{base}/review")
        body = {"create_account_if_missing": not (review.get("account_id") or chosen)}
        if chosen and not review.get("account_id"):
            body["account_id"] = chosen
        if review.get("source_result_digest"):
            body["expected_source_result_digest"] = review["source_result_digest"]
        response = self.client.post(f"{base}/approvals", json=body)
        if (
            response.status_code == 409
            and response.json().get("error_id") == "economic_disposition_required"
        ):
            pressed["Auto-Fill"] += 1
            response = self.client.post(
                f"{base}/approvals", json={**body, "auto_fill_default_categories": True}
            )
        return (
            ""
            if response.is_success
            else f"it cannot be approved: {product._problem(response)}"
        )

    def account(self, review: dict[str, Any], card: bool) -> str:
        bank, number = (
            review.get("institution") or "",
            review.get("account_last4") or "",
        )
        for account in self.get("/accounts", limit=100)["items"]:
            if (
                account["currency"] == review["currency"]
                and bank in account["name"]
                and number in account["name"]
            ):
                return account["id"]
        self.result.pressed["account created by hand"] += 1
        body = {
            "name": f"{bank} {number}",
            "type": "LIABILITY" if card else "ASSET",
            "currency": review["currency"],
        }
        return product._ok(self.client.post("/accounts", json=body), "POST /accounts")[
            "id"
        ]

    def read(self) -> None:
        case, result = self.result.case, self.result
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


def local(case: dict[str, Any]) -> Result:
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
        result = run(case, client)
        result.model = (
            f"{model.recorded} answers paid for, {model.served} from the cache"
        )
        return result


def deployed(case: dict[str, Any], app: str) -> Result:
    with httpx.Client(base_url=f"{app.rstrip('/')}/api", timeout=120) as client:
        return run(case, client)


def run(case: dict[str, Any], client: httpx.Client) -> Result:
    result, started = Result(case), time.monotonic()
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
    for name, statement in read.items():
        if statement is None:
            result.files[name] = "never read"
        elif statement["status"] == "rejected":
            result.files[name] = f"rejected: {statement.get('validation_error')}"
        elif statement["status"] == "approved":
            result.files[name] = "in the books"
        else:
            card = bool(case["files"][name].get("card"))
            result.files[name] = user.approve(uploads[name], card) or "in the books"
            user.settle(uploads[name])
    user.read()
    result.seconds = time.monotonic() - started
    return result


def render(result: Result) -> str:
    """The owner's report beside the product's."""
    case, held = (
        result.case,
        sum(state == "in the books" for state in result.files.values()),
    )
    lines = [
        f"### {case['title']}",
        "",
        f"{held} of {len(result.files)} files are in the books, after {result.seconds:.0f} s.",
        *(
            f"- {name}: {state}"
            for name, state in result.files.items()
            if state != "in the books"
        ),
        "",
        "| total | owner's report | product | difference |",
        "|---|---:|---:|---:|",
    ]
    for name, stated in case["report"].items():
        truth, booked = Decimal(stated), result.totals[name]
        lines.append(
            f"| {name.replace('_', ' ')} | {truth:,.2f} | {booked:,.2f} | {booked - truth:,.2f} |"
        )
    lines += [
        "",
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
    args, wrong = parser.parse_args(argv), False
    for name in args.case or known:
        case = load(name)
        try:
            result = deployed(case, args.app) if args.app else local(case)
        except (httpx.HTTPError, ValueError, product.RunFailed) as problem:
            # One pack that is gone, or that the app breaks on, does not hide the others.
            print(f"### {case['title']}\n\nNo report: {problem}\n")
            wrong = True
        else:
            print(render(result))
            wrong |= result.is_wrong
    return int(wrong)


if __name__ == "__main__":
    raise SystemExit(main())
