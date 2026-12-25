from __future__ import annotations

import json
import re
import os
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from httpx import AsyncClient
from src.extraction import TransactionDirection
from tests.integration.test_core_journeys_books import model_places_nothing as model_places_nothing
from tests.integration.test_user_case_journeys import _approve, _bank_csv, _get, _upload

pytestmark = [pytest.mark.integration]
READINGS_DIR = Path(__file__).resolve().parents[4] / "tests" / "fixtures" / "readings"

CORPUS_FINGERPRINTS: tuple[str, ...] = (
    "d69fbafcecb481e614651b1178a5fb9d9e3724718ef7bf623502120bcd27db30",
    "cb5dd1f714784190dab3356c17d635a0e09b8f9fca78abb6023218ca29efcbab",
    "05d7858b5baa76e92d75f39b2c7d101d16aac776c608488affc21a14c1f754c1",
    "61dcbca67c96bb5371188772a290d30d868be8c2ed4533352b4c4bb8a44fc046",
    "25e00d6718d89f0fe44dc9acf4333649bbfa467780422ef2c6b9db322d96ea21",
    "a531a974fd0bd144fd4a31f63d94384210f043c94bfc81631b20d3f178c779ed",
    "f480cf4eb7050d96a674f2ff45fe92c1bad7920ff26df9c754469e40db64b219",
    "e3dd21a7fe486770b51b39f51f49738221e4236fcbfb9e2d3b1f0c27030daf37",
    "ccd2975934705a6e8b0d04ea97879fd4d8ca8f1a093216fb2149ddbba6aafc9a",
    "4ec965fd2615a4b285964aab735b385feae08fc754282629b39101ae12083efe",
)
ZERO_TXN_FINGERPRINT = "05d7858b5baa76e92d75f39b2c7d101d16aac776c608488affc21a14c1f754c1"
MULTI_STATEMENT_FINGERPRINTS = CORPUS_FINGERPRINTS[3:6]


@dataclass(frozen=True)
class CorpusCase:
    fingerprint: str
    modality: str
    institution_class: str
    edge_condition: str
    institution: str
    opening_balance: Decimal
    rows: tuple[dict, ...]
    unpostable_rows: int

    @property
    def short_id(self) -> str:
        return self.fingerprint[:8]

    @property
    def net_movement(self) -> Decimal:
        return sum(
            (r["amount"] if r["direction"] == TransactionDirection.IN else -r["amount"] for r in self.rows),
            Decimal("0"),
        )


def load_corpus_case(fingerprint: str) -> CorpusCase:
    reading = json.loads((READINGS_DIR / f"{fingerprint}.json").read_text())
    truth = json.loads((READINGS_DIR / "ground_truth" / f"{fingerprint}.truth.json").read_text())
    payload = json.loads(reading["response"]["stream_text"])
    rows, unpostable = [], 0
    for index, txn in enumerate(payload["transactions"]):
        if txn["amount"] is None or Decimal(str(txn["amount"])) == 0:
            unpostable += 1
            continue
        amount = Decimal(str(txn["amount"]))
        raw_dir = str(txn.get("direction", "IN" if amount >= 0 else "OUT")).upper()
        if raw_dir not in ("IN", "OUT"):
            raise ValueError(f"{fingerprint[:8]}: unknown direction {txn['direction']!r} in reading row {index}")
        rows.append(
            {
                "description": txn["description"] or f"corpus txn {index}",
                "amount": abs(amount),
                "direction": TransactionDirection(raw_dir),
                "date": date.fromisoformat(txn["date"]),
            }
        )
    return CorpusCase(
        fingerprint=fingerprint,
        modality=truth["modality"],
        institution_class=truth["institution_class"],
        edge_condition=truth["edge_condition"],
        institution=payload.get("institution") or truth["institution_class"].title(),
        opening_balance=Decimal(str(payload["opening_balance"])),
        rows=tuple(rows),
        unpostable_rows=unpostable,
    )


async def _upload_case(client: AsyncClient, case: CorpusCase) -> str:
    """The rows and balances of the real reading, as the export of the bank. Returns the account that they are in."""
    days = [row["date"] for row in case.rows]
    rows = [
        (row["date"].isoformat(), re.sub(r"[,\s]+", " ", row["description"]), f"{row['amount']:.2f}")
        for row in case.rows
    ]
    listed = [
        (day, text, amount, "") if row["direction"] is TransactionDirection.OUT else (day, text, "", amount)
        for (day, text, amount), row in zip(rows, case.rows, strict=True)
    ]
    balances = (f"{case.opening_balance:.2f}", f"{case.opening_balance + case.net_movement:.2f}")
    content = _bank_csv(min(days).isoformat(), max(days).isoformat(), *balances, listed)
    statement = await _upload(client, f"{case.short_id}.csv", content, case.institution)
    review = await _get(client, f"/statements/{statement}/review")
    assert (len(review["transactions"]), review["balance_validated"]) == (len(case.rows), True)
    if review["status"] != "approved":
        confirmed = await client.post(f"/statements/{statement}/conflict-resolutions", json={})
        assert confirmed.status_code == 200, confirmed.text
        approved = await _approve(client, statement, create_account_if_missing=True)
        assert approved.status_code == 200, approved.text
    return (await _get(client, f"/statements/{statement}/review"))["account_id"]


@pytest.mark.no_ledger_journey(reason="Checks the corpus manifest file")
def test_corpus_manifest_is_diverse():
    assert len(CORPUS_FINGERPRINTS) == len(set(CORPUS_FINGERPRINTS)) == 10
    cases = [load_corpus_case(fp) for fp in CORPUS_FINGERPRINTS]
    assert (
        {c.modality for c in cases} == {"text", "vision"}
        and {"bank", "brokerage"} <= {c.institution_class for c in cases}
        and "duplicate_rows" in {c.edge_condition for c in cases}
    )
    txn_counts = sorted(len(c.rows) for c in cases)
    assert txn_counts[0] == 0 and sum(1 for n in txn_counts if n >= 150) >= 3
    assert (
        all(
            isinstance(r["amount"], Decimal) and r["direction"] in (TransactionDirection.IN, TransactionDirection.OUT)
            for c in cases
            for r in c.rows
        )
        and {c.fingerprint: c.unpostable_rows for c in cases if c.unpostable_rows} == {}
    )


@pytest.mark.parametrize("fingerprint", sorted({*CORPUS_FINGERPRINTS} - {ZERO_TXN_FINGERPRINT}), ids=lambda fp: fp[:8])
async def test_corpus_statement_full_journey(client, model_places_nothing, fingerprint):
    case = load_corpus_case(fingerprint)
    account_id = await _upload_case(client, case)
    assert (report := (await client.get("/reports/balance-sheet")).json())["is_balanced"] is True
    assert {line["account_id"]: Decimal(str(line["amount"])) for line in report["assets"]}[
        account_id
    ] == case.opening_balance + case.net_movement
    p_start, p_end = min(r["date"] for r in case.rows).isoformat(), max(r["date"] for r in case.rows).isoformat()
    income = (await client.get("/reports/income-statement", params={"start_date": p_start, "end_date": p_end})).json()
    assert (
        Decimal(str(income["total_income"])) - Decimal(str(income["total_expenses"])),
        Decimal(str(income["net_income"])),
    ) == (case.net_movement, case.net_movement)
    cf = (await client.get("/reports/cash-flow", params={"start_date": p_start, "end_date": p_end})).json()
    activity = next(
        (i for sec in ("operating", "investing", "financing") for i in cf[sec] if i.get("account_id") == account_id),
        None,
    )
    assert activity is None, (
        f"[{case.short_id}] cash custody account must not appear as a non-cash activity line: {activity}"
    )
    assert (Decimal(str(cf["summary"]["beginning_cash"])), Decimal(str(cf["summary"]["ending_cash"]))) == (
        case.opening_balance,
        case.opening_balance + case.net_movement,
    )


async def test_corpus_multi_statement_acceptance_same_user(client, model_places_nothing):
    cases = [load_corpus_case(fp) for fp in MULTI_STATEMENT_FINGERPRINTS]
    account_ids = [await _upload_case(client, case) for case in cases]
    all_dates, expected_total = (
        [r["date"] for c in cases for r in c.rows],
        sum((c.net_movement for c in cases), Decimal("0")),
    )
    balance = (await client.get("/reports/balance-sheet")).json()
    assert (
        len(set(account_ids)) == 3
        and balance["is_balanced"] is True
        and sum(
            (
                {line["account_id"]: Decimal(str(line["amount"])) for line in balance["assets"]}[aid]
                for aid in account_ids
            ),
            Decimal("0"),
        )
        == sum((c.opening_balance for c in cases), expected_total)
    )
    income = (
        await client.get(
            "/reports/income-statement",
            params={"start_date": min(all_dates).isoformat(), "end_date": max(all_dates).isoformat()},
        )
    ).json()
    assert (
        Decimal(str(income["total_income"])) - Decimal(str(income["total_expenses"])),
        Decimal(str(income["net_income"])),
    ) == (expected_total, expected_total)
