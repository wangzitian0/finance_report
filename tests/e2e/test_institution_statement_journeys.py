from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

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
    unique_pdf_copy,
    upload_statement,
    wait_for_statement,
)
from tests.e2e.description_fidelity import description_misreads, format_misread_line
from tests.e2e.pdf_fixture_paths import committed_fixture_pdf
from tests.e2e.transport_retry import ReconnectCount, get_with_reconnect

EXPECTED_DIR = (
    Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "pdf" / "generated"
)
PINGAN_KNOWN_DESCRIPTION_MISREADS = 2

CMB_DISPOSITIONS = {
    "工资入账": FixtureDisposition(
        "income", "INCOME", "The CMB fixture declares salary income.", "SALARY"
    ),
    "转账-房租": FixtureDisposition(
        "expense", "EXPENSE", "The CMB fixture declares rent expense.", "RENT"
    ),
    "微信支付-超市": FixtureDisposition(
        "expense", "EXPENSE", "The CMB fixture declares grocery expense.", "GROCERIES"
    ),
    "转账-父母": FixtureDisposition(
        "expense",
        "EXPENSE",
        "The CMB fixture declares family-support expense.",
        "FAMILY_SUPPORT",
    ),
    "报销入账": FixtureDisposition(
        "expense_refund",
        "EXPENSE",
        "The CMB fixture declares an expense reimbursement.",
        "REIMBURSEMENT",
    ),
    "水电费代扣": FixtureDisposition(
        "expense", "EXPENSE", "The CMB fixture declares utility expense.", "UTILITIES"
    ),
    "利息收入": FixtureDisposition(
        "income", "INCOME", "The CMB fixture declares interest income.", "INTEREST"
    ),
    "交易": FixtureDisposition(
        "expense", "EXPENSE", "CMB generic transaction", "SHOPPING"
    ),
}
MARIBANK_DISPOSITIONS = {
    "PayNow to KOPI SHOP PTE LTD": FixtureDisposition(
        "expense", "EXPENSE", "The MariBank fixture declares dining expense.", "DINING"
    ),
    "Interest Credited": FixtureDisposition(
        "income", "INCOME", "The MariBank fixture declares interest income.", "INTEREST"
    ),
    "PayNow to RIDE-HAIL SERVICES": FixtureDisposition(
        "expense",
        "EXPENSE",
        "The MariBank fixture declares transport expense.",
        "TRANSPORT",
    ),
    "Credit Card Repayment": FixtureDisposition(
        "card_repayment",
        "LIABILITY",
        "The MariBank fixture declares a credit-card repayment.",
    ),
    "PayNow from LEE WEI": FixtureDisposition(
        "income",
        "INCOME",
        "The MariBank fixture declares external miscellaneous income.",
        "OTHER_INCOME",
    ),
    "PayNow to ONLINE GROCER": FixtureDisposition(
        "expense",
        "EXPENSE",
        "The MariBank fixture declares grocery expense.",
        "GROCERIES",
    ),
}
PINGAN_DISPOSITIONS = {
    "工资代发": FixtureDisposition(
        "income", "INCOME", "The Pingan fixture declares salary income.", "SALARY"
    ),
    "转账汇款": FixtureDisposition(
        "expense",
        "EXPENSE",
        "The Pingan fixture declares this generated external transfer as family-support expense.",
        "FAMILY_SUPPORT",
    ),
    "快捷支付": FixtureDisposition(
        "expense",
        "EXPENSE",
        "The Pingan fixture declares shopping expense.",
        "SHOPPING",
    ),
    "信用卡还款": FixtureDisposition(
        "card_repayment",
        "LIABILITY",
        "The Pingan fixture declares a credit-card repayment.",
    ),
    "账户结息": FixtureDisposition(
        "income", "INCOME", "The Pingan fixture declares interest income.", "INTEREST"
    ),
    "账户信息": FixtureDisposition(
        "income",
        "INCOME",
        "The Pingan fixture declares interest income. The vision model reads 账户结息 as 账户信息 (#2932).",
        "INTEREST",
    ),
    "基金申购": FixtureDisposition(
        "investment_purchase",
        "ASSET",
        "The Pingan fixture declares an investment purchase.",
    ),
    "基金赎回": FixtureDisposition(
        "investment_sale", "ASSET", "The Pingan fixture declares an investment sale."
    ),
}


def _fixture_envelope(expected: dict, rationale: str) -> FixtureEnvelope:
    src = expected["statement"]
    return FixtureEnvelope(
        currency=src["currency"],
        period_start=date.fromisoformat(src["period_start"]),
        period_end=date.fromisoformat(src["period_end"]),
        opening_balance=Decimal(src["opening_balance"]),
        closing_balance=Decimal(src["closing_balance"]),
        rationale=rationale,
    )


async def _run_institution_journey(
    headers: dict[str, str],
    *,
    pdf_path: Path,
    institution: str,
    min_transactions: int,
    dispositions: dict[str, FixtureDisposition],
    record_property: Callable[[str, object], None] | None = None,
    reconnects: ReconnectCount | None = None,
    envelope: FixtureEnvelope | None = None,
    expected_events: list[dict] | None = None,
    known_description_misreads: int = 0,
) -> dict:
    active_reconnects = reconnects or ReconnectCount()
    async with httpx.AsyncClient(
        headers=headers, verify=e2e_tls_verify(), timeout=120.0
    ) as client:
        pdf_copy = unique_pdf_copy(pdf_path)
        statement_id = await upload_statement(
            client,
            filename=pdf_copy.name,
            content=pdf_copy.read_bytes(),
            content_type="application/pdf",
            institution=institution,
            label=institution,
        )
        parsed = await wait_for_statement(
            client,
            statement_id,
            poll_seconds=5,
            gate_name="institution journey",
            reconnects=active_reconnects,
        )
        transactions = parsed.get("transactions") or []
        assert len(transactions) >= min_transactions, (
            f"{institution}: expected >= {min_transactions}, got {len(transactions)}"
        )
        if expected_events is not None:
            misreads = description_misreads(transactions, expected_events)
            print(
                format_misread_line(
                    misreads, known_description_misreads, len(transactions)
                )
            )
            if record_property:
                record_property("description_misreads", len(misreads))
            assert len(misreads) <= known_description_misreads, format_misread_line(
                misreads, known_description_misreads, len(transactions)
            )
        if parsed.get("status") == "approved":
            props = {
                "required_economic_review_decisions": 0,
                "required_statement_approvals": 0,
                "statement_approval_api_attempts": 0,
            }
        else:

            async def _reconnecting_get(url: str) -> httpx.Response:
                return await get_with_reconnect(client, url, active_reconnects)

            approval = await approve_statement_with_fixture_review(
                client,
                api_url=api_url,
                statement_id=statement_id,
                transactions=transactions,
                dispositions=dispositions,
                envelope=envelope,
                get=_reconnecting_get,
            )
            assert approval.get("status") == "approved"
            reviewed = approval.get("reviewed_dispositions", 0)
            props = {
                "required_economic_review_decisions": reviewed,
                "required_statement_approvals": 1,
                "statement_approval_api_attempts": 2 if reviewed else 1,
            }
        if record_property:
            for k, v in props.items():
                record_property(k, v)
        assert (
            await get_json(
                client, "/reports/balance-sheet", reconnects=active_reconnects
            )
        ).get("is_balanced") is True
        return parsed


async def _run_reported_journey(
    headers: dict[str, str],
    record_property: Callable[[str, object], None],
    label: str,
    **kwargs: Any,
) -> dict:
    reconnects = ReconnectCount()
    try:
        return await _run_institution_journey(
            headers, record_property=record_property, reconnects=reconnects, **kwargs
        )
    finally:
        record_property("get_reconnects", reconnects.value)
        print(f"{label} journey: GET reconnects = {reconnects.value}")


@pytest.mark.e2e
@pytest.mark.tier3
@pytest.mark.critical
@pytest.mark.llm
async def test_cmb_statement_journey(
    auth_headers_unique: dict[str, str], record_property
) -> None:
    expected = json.loads(
        (EXPECTED_DIR / "cmb_statement_fixture_expected.json").read_text()
    )
    await _run_reported_journey(
        auth_headers_unique,
        record_property,
        "CMB",
        pdf_path=committed_fixture_pdf("cmb_statement_fixture.pdf"),
        institution="CMB E2E Institution Journey",
        min_transactions=len(expected["events"]),
        dispositions=CMB_DISPOSITIONS,
        envelope=_fixture_envelope(
            expected, "The CMB fixture JSON declares these source facts."
        ),
    )


@pytest.mark.e2e
@pytest.mark.tier3
@pytest.mark.critical
@pytest.mark.llm
async def test_maribank_statement_journey(
    auth_headers_unique: dict[str, str], record_property
) -> None:
    expected = json.loads(
        (EXPECTED_DIR / "maribank_statement_fixture_expected.json").read_text()
    )
    await _run_reported_journey(
        auth_headers_unique,
        record_property,
        "MariBank",
        pdf_path=committed_fixture_pdf("maribank_statement_fixture.pdf"),
        institution="MariBank E2E Institution Journey",
        min_transactions=len(expected["events"]),
        dispositions=MARIBANK_DISPOSITIONS,
        envelope=_fixture_envelope(
            expected, "The MariBank fixture JSON declares these source facts."
        ),
    )


@pytest.mark.e2e
@pytest.mark.tier3
@pytest.mark.critical
@pytest.mark.llm
async def test_pingan_statement_journey(
    auth_headers_unique: dict[str, str], record_property
) -> None:
    expected = json.loads(
        (EXPECTED_DIR / "pingan_statement_fixture_expected.json").read_text()
    )
    await _run_reported_journey(
        auth_headers_unique,
        record_property,
        "Pingan",
        pdf_path=committed_fixture_pdf("pingan_statement_fixture.pdf"),
        institution="Pingan E2E Institution Journey",
        min_transactions=len(expected["events"]),
        dispositions=PINGAN_DISPOSITIONS,
        envelope=_fixture_envelope(
            expected, "The Pingan fixture JSON declares these source facts."
        ),
        expected_events=expected["events"],
        known_description_misreads=PINGAN_KNOWN_DESCRIPTION_MISREADS,
    )
