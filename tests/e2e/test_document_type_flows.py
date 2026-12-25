"""One document of each upload path through the whole flow, on the real model.

The nightly job runs all of them against Staging, as a signal and not a gate
(.github/workflows/sparse-soak.yml, selection ``staging_document_flows``). Preview runs
the photo alone, report-only (selection ``preview_real_model``). ``staging.post`` has no
time left for them. A flow fails when a step of the product fails: the upload, the parse,
the classification, the review and posting, the brokerage import or the reports. It does
not compare what the model read with the fixture. The scheduled audit does that.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from tests.fixtures.provider_review import (
    FixtureDisposition,
    FixtureEnvelope,
    approve_statement_with_fixture_review,
)

from tests.e2e._journey_helpers import (
    api_url,
    e2e_tls_verify,
    get_json,
    import_brokerage_and_holdings,
    register_e2e_user,
    release_ephemeral_e2e_user,
    upload_statement,
    wait_for_no_active_statement_runs,
    wait_for_statement,
)
from tests.e2e.conftest import TestConfig
from tests.e2e.document_type_cases import CSV_STATEMENT, DOCUMENT_CASES, DocumentCase

ROOT = Path(__file__).resolve().parents[2]
# Below the 10 minutes of the nightly step, so a slow parse fails here and names its state.
PARSE_WAIT_MS = 390_000
# The deadline of one classification run. With the parse wait it stays below the step.
CLASSIFY_WAIT_SECONDS = 180.0
# The meaning of a synthetic row is its direction: a real model can word a row
# differently, so no disposition is keyed to a fixture description.
_MEANING_BY_DIRECTION = {
    "IN": FixtureDisposition(
        "income", "INCOME", "Money in on a synthetic statement", "OTHER_INCOME"
    ),
    "OUT": FixtureDisposition(
        "expense", "EXPENSE", "Money out on a synthetic statement", "OTHER_EXPENSE"
    ),
}


@pytest.mark.e2e
@pytest.mark.llm
@pytest.mark.parametrize("case", DOCUMENT_CASES, ids=lambda case: case.case_id)
async def test_document_type_flow(
    case: DocumentCase, record_property: Callable[[str, object], None]
) -> None:
    app_url = TestConfig.APP_URL
    content = (
        CSV_STATEMENT.encode()
        if case.source is None
        else (ROOT / case.source).read_bytes()
    )
    state = await register_e2e_user(
        app_url,
        f"e2e-flow-{case.case_id}",
        disable_auto_accept=True,
        disable_ai_classification=False,
    )
    try:
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {state.access_token}"},
            verify=e2e_tls_verify(app_url),
            timeout=120.0,
        ) as client:
            # Books in the document's currency: posting then needs no FX rate, so the
            # market-data provider cannot turn this flow red.
            base = await client.put(
                api_url("/users/me/settings/base-currency", app_url),
                json={"base_currency": case.currency},
            )
            assert base.status_code == 200, base.text
            statement_id = await upload_statement(
                client,
                filename=case.filename,
                content=content,
                content_type=case.content_type,
                institution=case.institution,
                base_url=app_url,
                label=case.case_id,
            )
            parsed = await wait_for_statement(
                client,
                statement_id,
                timeout_ms=PARSE_WAIT_MS,
                poll_seconds=3,
                target_statuses=("parsed", "approved"),
                require_transactions=True,
                base_url=app_url,
            )
            rows = parsed["transactions"]
            record_property("rows_read", len(rows))
            record_property("rows_in_document", case.rows)
            # The parse creates the classify run in the transaction that sets ``parsed``.
            runs = await wait_for_no_active_statement_runs(
                client,
                statement_id,
                base_url=app_url,
                timeout_seconds=CLASSIFY_WAIT_SECONDS,
            )
            classify_runs = [run for run in runs if run["kind"] == "classify"]

            # A file that proves itself is booked when its run ends. Another one waits for the person.
            read = await get_json(client, f"/statements/{statement_id}", base_url=app_url)
            if read["status"] != "approved":
                approval = await approve_statement_with_fixture_review(
                    client,
                    api_url=lambda path: api_url(path, app_url),
                    statement_id=statement_id,
                    transactions=rows,
                    dispositions={
                        row["description"]: _MEANING_BY_DIRECTION[row["direction"]]
                        for row in rows
                    },
                    envelope=FixtureEnvelope(
                        currency=case.currency,
                        period_start=case.period_start,
                        period_end=case.period_end,
                        opening_balance=case.opening_balance,
                        closing_balance=case.closing_balance,
                        rationale="The synthetic document declares these source facts.",
                    ),
                )
                assert approval["status"] == "approved", approval

            if case.brokerage:
                count, holdings = await import_brokerage_and_holdings(
                    client, statement_id, base_url=app_url
                )
                record_property("positions_read", count)
                assert len(holdings) >= 1, holdings
                assert all(
                    Decimal(str(h["quantity"])) > 0
                    and Decimal(str(h["market_value"])) > 0
                    for h in holdings
                ), holdings
            else:
                portfolio = await get_json(
                    client, "/portfolio/holdings", base_url=app_url
                )
                assert portfolio["items"] == [], portfolio

            balance_sheet = await get_json(
                client,
                "/reports/balance-sheet",
                base_url=app_url,
                as_of_date=case.period_end.isoformat(),
                currency=case.currency,
            )
            assert balance_sheet["is_balanced"] is True, balance_sheet
            income = await get_json(
                client,
                "/reports/income-statement",
                base_url=app_url,
                start_date=case.period_start.isoformat(),
                end_date=case.period_end.isoformat(),
                currency=case.currency,
            )
            # The posted rows reach the report: an approval that posted nothing fails here.
            assert (
                Decimal(str(income["total_income"]))
                + Decimal(str(income["total_expenses"]))
                > 0
            ), income

            # The books and the review above post and report even when the model
            # classified nothing: only the run says so.
            document = f"{case.case_id} ({case.filename}), statement {statement_id}"
            assert classify_runs, f"{document}: no classification run: {runs}"
            failed = [
                f"{run['state']}: {run['error_code']}: {run['error_message']}"
                for run in classify_runs
                if run["state"] != "succeeded"
            ]
            assert not failed, f"{document}: classification failed: {'; '.join(failed)}"
    finally:
        release_ephemeral_e2e_user(state)
