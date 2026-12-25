"""Take the sequences of ``data/household_book/card_cases.yaml``, each with a user of its own.

The household uploads every statement once. These cases take the steps that change what an
card repayment means: a refund of its amount, a statement deleted or rejected. The truth of each measurement is the arithmetic of the case file, never an answer of
the product.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import yaml

from common.testing import household_ledger as truth
from common.testing.household_client import (
    WAIT_SECONDS,
    Books,
    RunFailed,
    UserStep,
    _Household,
    _ok,
    _problem,
)

CASES_PATH = truth.LEDGER_PATH.with_name("card_cases.yaml")

UPLOAD, NAME_CARD, APPROVE, REJECT, DELETE, TURN_OFF, MEASURE = (
    "upload",
    "name_the_card",
    "approve",
    "reject",
    "delete",
    "turn_off",
    "measure",
)
# The AI settings a case may turn off.
SETTINGS = ("enable_ai_classification",)


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    title: str
    ledger: truth.Ledger
    # (what the user does, the statement or event it names; for a measurement, its label)
    steps: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class Measurement:
    label: str
    # The truth of these books: what the statements given so far and the user's words say.
    ledger: truth.Ledger
    books: Books
    steps: tuple[UserStep, ...]


def load_cases(path: Path = CASES_PATH) -> tuple[Case, ...]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    shared = {key: data[key] for key in ("period", "base_currency", "accounts")}
    cases = []
    for item in data["cases"]:
        ledger = truth.parse_ledger({**shared, "events": item["events"], "statements": item["statements"]})
        steps = tuple(next(iter(step.items())) for step in item["steps"])
        _check(item["id"], ledger, steps)
        cases.append(Case(item["id"], item["title"], ledger, steps))
    return tuple(cases)


def _check(case: str, ledger: truth.Ledger, steps: tuple[tuple[str, str], ...]) -> None:
    if any(account.card and account.opening for account in ledger.accounts.values()):
        raise truth.LedgerError(f"{case}: a card of a case opens at nothing")
    statements = {s.id for s in ledger.statements}
    payments = {r.event for r in ledger.rows if r.category == "CARD_REPAYMENT"}
    for kind, target in steps:
        if kind == NAME_CARD and target not in payments:
            raise truth.LedgerError(f"{case}: {target!r} is not a payment to a card")
        if kind in (UPLOAD, APPROVE, REJECT, DELETE) and target not in statements:
            raise truth.LedgerError(f"{case}: {target!r} is not a statement")
        if kind == TURN_OFF and target not in SETTINGS:
            raise truth.LedgerError(f"{case}: {target!r} is not a setting a case turns off")
        if kind not in (UPLOAD, NAME_CARD, APPROVE, REJECT, DELETE, TURN_OFF, MEASURE):
            raise truth.LedgerError(f"{case}: unknown step of the user: {kind}")
    if not steps or steps[-1][0] != MEASURE:
        raise truth.LedgerError(f"{case}: a case ends with a measurement")


def known_ledger(ledger: truth.Ledger, given: Collection[str], named: Collection[str]) -> truth.Ledger:
    """What the books can know: the rows of the statements given, and both sides of a named payment."""
    listed = {row for s in ledger.statements if s.id in given for row, _ in ledger.listed(s)}
    events = {row.event for row in listed}
    rows = tuple(r for r in ledger.rows if r in listed or (r.event in named and r.event in events))
    return replace(ledger, rows=rows)


class _CaseUser:
    """One user taking the steps of one case, with an account made for each of the household's."""

    def __init__(self, client: httpx.Client, case: Case) -> None:
        self.client, self.case, self.ledger = client, case, case.ledger
        self.household = _Household(client, case.ledger, Books(order=[]), by_hand=True)
        for key in case.ledger.accounts:
            account_id = self.household.create_account(key)
            self.household.account_ids[key] = account_id
            self.household.books.held[account_id] = {key}
        # The statements the household has given and not taken back, and the payments it named.
        self.given: set[str] = set()
        self.named: set[str] = set()
        self.done: list[UserStep] = []

    def take(self) -> list[Measurement]:
        found = []
        for kind, target in self.case.steps:
            if kind == MEASURE:
                found.append(self.measure(target))
                continue
            try:
                done, note = getattr(self, f"_{kind}")(target)
            except RunFailed as exc:  # an answer the step can not go on from, such as a 500
                done, note = False, str(exc)
            self.done.append(UserStep(f"{kind} {target}", done, note))
            self._note_accounts()
        return found

    def _note_accounts(self) -> None:
        """Which account of the product holds which statement. It can make one of its own."""
        for statement in self.household.pages("/statements"):
            key = self.household.sources.get(statement["id"])
            if key and statement.get("account_id"):
                self.household.books.held.setdefault(statement["account_id"], set()).add(key)

    def measure(self, label: str) -> Measurement:
        books = Books(order=[], held={account: set(keys) for account, keys in self.household.books.held.items()})
        self.household.books = books
        self.household.read()
        return Measurement(label, known_ledger(self.ledger, self.given, self.named), books, tuple(self.done))

    def _source(self, statement: str) -> truth.Statement:
        return next(s for s in self.ledger.statements if s.id == statement)

    def _answer(self, response: httpx.Response, statement_id: str = "") -> tuple[bool, str]:
        if statement_id:
            self.household.settle(statement_id)
        return response.is_success, "" if response.is_success else _problem(response)

    def _upload(self, statement: str) -> tuple[bool, str]:
        source = self._source(statement)
        self.given.add(statement)
        response = self.household.upload(source)
        if response.status_code != 202:
            return False, _problem(response)
        statement_id = response.json()["id"]
        self.household.sources[statement_id] = source.account
        self.household.uploads[statement] = statement_id
        parsed = self.household.settle(statement_id)
        if parsed["status"] == "rejected":
            return False, f"parse rejected: {parsed.get('validation_error')}"
        return True, ""

    def _name_the_card(self, event: str) -> tuple[bool, str]:
        self.named.add(event)
        legs = [r for r in self.ledger.rows if r.event == event]
        paid = next(r for r in legs if not self.ledger.accounts[r.account].card)
        card = next(r for r in legs if self.ledger.accounts[r.account].card)
        for source in self.ledger.statements:
            statement_id = self.household.uploads.get(source.id)
            if statement_id is None or source.account != paid.account:
                continue
            for row in self.household.get(f"/statements/{statement_id}/review")["transactions"]:
                if row["description"] == paid.text and Decimal(row["amount"]) == abs(paid.amount):
                    body = {
                        "intent": "card_repayment",
                        "counter_account_id": self.household.account_ids[card.account],
                        "rationale": "Statement review",
                    }
                    path = f"/reconciliation/unmatched/{row['id']}/reviewed-dispositions"
                    return self._answer(self.client.post(path, json=body))
        return False, "no uploaded statement holds the row"

    def _turn_off(self, setting: str) -> tuple[bool, str]:
        return self._answer(self.client.patch("/users/me/settings", json={setting: False}))

    def _approve(self, statement: str) -> tuple[bool, str]:
        statement_id = self.household.uploads.get(statement)
        if statement_id is None:
            return False, "the statement was never uploaded"
        self.given.add(statement)
        if self.household.settle(statement_id)["status"] == "approved":
            return True, "approved by itself"
        problem = self.household.approve(self._source(statement), statement_id)
        approved = self.household.settle(statement_id)["status"] == "approved"
        return approved, problem or ("" if approved else "left in review")

    def _reject(self, statement: str) -> tuple[bool, str]:
        statement_id = self.household.uploads.get(statement)
        if statement_id is None:
            return False, "the statement was never uploaded"
        status = self.household.settle(statement_id)["status"]
        if status == "approved":
            # It is in the books already. There the page offers Delete, and the file can be uploaded again.
            deleted, problem = self._delete(statement)
            return self._upload(statement) if deleted else (False, problem)
        if status != "parsed":
            return False, "the page offers Reject only while a statement is in review"
        self.given.discard(statement)
        response = self.client.post(f"/statements/{statement_id}/rejections", json={"notes": "The wrong file."})
        return self._answer(response, statement_id)

    def _delete(self, statement: str) -> tuple[bool, str]:
        statement_id = self.household.uploads.get(statement)
        if statement_id is None:
            return False, "the statement was never uploaded"
        self.given.discard(statement)
        return self._answer(self.client.delete(f"/statements/{statement_id}"))


def take_case(url: str, case: Case) -> list[Measurement]:
    """Register one user and take the steps of ``case`` on the backend at ``url``."""
    with httpx.Client(base_url=url, timeout=WAIT_SECONDS, trust_env=False) as client:
        user: dict[str, Any] = {
            "email": f"card-{uuid.uuid4().hex}@example.com",
            "password": "Password123!",
            "name": "Household",
        }
        client.headers["Authorization"] = (
            f"Bearer {_ok(client.post('/auth/register', json=user), 'register')['access_token']}"
        )
        return _CaseUser(client, case).take()
