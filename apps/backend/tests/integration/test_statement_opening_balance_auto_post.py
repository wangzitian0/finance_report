from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

pytestmark = pytest.mark.integration
from src.identity import set_base_currency
from src.extraction import (
    BankStatementStatus,
    DocumentSource,
    StatementPostingOutcome,
    StatementPostingStatus,
)
from src.reconciliation import ClassificationStatus, RuleType
from src.extraction.extension import statement_posting as statement_posting_module
from src.extraction.extension.service import ExtractionService
from src.extraction.extension.statement_posting import (
    try_auto_approve_high_confidence_statement,
    try_auto_post_statement_opening_balance,
)
from src.reconciliation.orm.classification import ClassificationRule, TransactionClassification
from src.ledger import (
    AccountType,
    JournalEntryStatus,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.reporting import generate_income_statement
from tests._support.statement_fixtures import attach_dispositions as _attach_dispositions
from tests.statement_ingestion import parse_and_load_statement_projection, posting_dependencies


def _drawdown_payload():
    return {
        "institution": "GXS",
        "account_last4": "7174",
        "currency": "SGD",
        "period_start": "2026-06-01",
        "period_end": "2026-06-30",
        "opening_balance": "51730.82",
        "closing_balance": "2953.14",
        "transactions": [
            {
                "date": "2026-06-05",
                "description": "Loan principal payment",
                "amount": "48800.00",
                "direction": "OUT",
                "currency": "SGD",
                "balance_after": "2930.82",
            },
            {
                "date": "2026-06-30",
                "description": "Interest",
                "amount": "22.32",
                "direction": "IN",
                "currency": "SGD",
                "balance_after": "2953.14",
            },
        ],
    }


def _followup_payload():
    return {
        "institution": "GXS",
        "account_last4": "7174",
        "currency": "SGD",
        "period_start": "2026-07-01",
        "period_end": "2026-07-31",
        "opening_balance": "2953.14",
        "closing_balance": "3053.14",
        "transactions": [
            {
                "date": "2026-07-15",
                "description": "Salary credit",
                "amount": "100.00",
                "direction": "IN",
                "currency": "SGD",
                "balance_after": "3053.14",
            }
        ],
    }


def _pdf_for_payload(payload: dict, tag: str) -> bytes:
    import fitz

    lines = [tag, f"Opening Balance {payload['opening_balance']}"]
    lines.extend(
        f"{t['description']} {t['amount']} {t.get('balance_after') or ''}" for t in payload.get("transactions") or []
    )
    lines.append(f"Closing Balance {payload['closing_balance']}")
    doc = fitz.open()
    page = doc.new_page()
    for idx, line in enumerate(lines):
        page.insert_text((72, 72 + 16 * idx), line)
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


async def _parse_and_auto_post(db, test_user, payload: dict, file_hash: str):
    service = ExtractionService()
    service.extract_financial_data = AsyncMock(return_value=payload)
    _, statement, txns = await parse_and_load_statement_projection(
        service,
        db=db,
        source=DocumentSource.resolve(path=Path(f"{file_hash}.pdf"), content=_pdf_for_payload(payload, file_hash)),
        institution=payload["institution"],
        user_id=test_user.id,
    )
    await db.flush()
    assert statement.status == BankStatementStatus.APPROVED
    await _attach_dispositions(db, test_user.id, txns)
    assert (
        await try_auto_approve_high_confidence_statement(
            db, statement.id, test_user.id, dependencies=posting_dependencies()
        )
        >= 1
    )
    return statement


async def _account_balance(db, account_id) -> Decimal:
    lines = (
        (
            await db.execute(
                select(JournalLine)
                .join(JournalEntry)
                .where(
                    JournalLine.account_id == account_id,
                    JournalEntry.status.in_([JournalEntryStatus.POSTED, JournalEntryStatus.RECONCILED]),
                )
            )
        )
        .scalars()
        .all()
    )
    return sum((line.amount if line.direction.value == "DEBIT" else -line.amount for line in lines), Decimal("0"))


async def _opening_equity_count(db, user_id) -> int:
    equity = (
        await db.execute(
            select(Account).where(Account.user_id == user_id, Account.is_system.is_(True), Account.code == "3199")
        )
    ).scalar_one_or_none()
    return (
        0
        if equity is None
        else len((await db.execute(select(JournalLine).where(JournalLine.account_id == equity.id))).scalars().all())
    )


@pytest.mark.uc("UC-04")
@pytest.mark.known_invariant_gap(
    "articulation: cash_flow_bridge_failed (delta -48800.00; unclassified cash -48800.00, discrepancy 0.00)",
    reason="A reviewed intent with no category posts no economic category: the cash flow leaves the movement unclassified",
)
async def test_auto_approve_posts_validated_opening_balance_and_skips_zero(db, test_user):
    stmt = await _parse_and_auto_post(db, test_user, _drawdown_payload(), "open-1")
    inc = await generate_income_statement(
        db, test_user.id, start_date=stmt.period_start, end_date=stmt.period_end, currency="SGD"
    )
    assert stmt.account_id is not None and (
        await _account_balance(db, stmt.account_id),
        await _opening_equity_count(db, test_user.id),
        inc["total_income"],
        inc["total_expenses"],
    ) == (Decimal("2953.14"), 1, Decimal("22.32"), Decimal("0.00"))
    second = await _parse_and_auto_post(db, test_user, _followup_payload(), "open-2")
    assert (
        second.account_id,
        await _opening_equity_count(db, test_user.id),
        await _account_balance(db, stmt.account_id),
    ) == (stmt.account_id, 1, Decimal("3053.14"))


@pytest.mark.known_invariant_gap(
    "articulation: cash_flow_bridge_failed (delta -48800.00; unclassified cash -48800.00, discrepancy 0.00)",
    reason="A reviewed intent with no category posts no economic category: the cash flow leaves the movement unclassified",
)
async def test_zero_opening_balance_posts_no_opening_entry(db, test_user):
    payload = _drawdown_payload()
    payload["opening_balance"], payload["closing_balance"] = "0.00", "-48777.68"
    payload["transactions"][0]["balance_after"], payload["transactions"][1]["balance_after"] = "-48800.00", "-48777.68"
    stmt = await _parse_and_auto_post(db, test_user, payload, "open-3")
    assert (await _opening_equity_count(db, test_user.id), await _account_balance(db, stmt.account_id)) == (
        0,
        Decimal("-48777.68"),
    )


async def test_zero_created_count_still_posts_opening_balance_and_deduplicates_period_start(db, test_user, monkeypatch):
    payload = _drawdown_payload()
    service = ExtractionService()
    service.extract_financial_data = AsyncMock(return_value=payload)
    _, stmt, _ = await parse_and_load_statement_projection(
        service,
        db=db,
        source=DocumentSource.resolve(path=Path("open-4.pdf"), content=_pdf_for_payload(payload, "open-4")),
        institution="GXS",
        user_id=test_user.id,
    )
    await db.flush()
    monkeypatch.setattr(
        statement_posting_module,
        "auto_create_posted_entries_for_statement",
        AsyncMock(return_value=StatementPostingOutcome(status=StatementPostingStatus.POSTED, created_count=0)),
    )
    posted = await try_auto_approve_high_confidence_statement(
        db, stmt.id, test_user.id, dependencies=posting_dependencies()
    )
    assert (posted, await _opening_equity_count(db, test_user.id), await _account_balance(db, stmt.account_id)) == (
        0,
        1,
        Decimal("51730.82"),
    )

    _, dup_stmt, _ = await parse_and_load_statement_projection(
        service,
        db=db,
        source=DocumentSource.resolve(path=Path("open-5b.pdf"), content=_pdf_for_payload(payload, "open-5b")),
        institution="GXS",
        user_id=test_user.id,
        account_id=stmt.account_id,
    )
    await db.flush()
    await try_auto_post_statement_opening_balance(db, dup_stmt, test_user.id, base_currency="SGD")
    assert await _opening_equity_count(db, test_user.id) == 1


@pytest.mark.known_invariant_gap(
    "articulation: cash_flow_bridge_failed (delta -48800.00; unclassified cash -48800.00, discrepancy 0.00)",
    reason="A reviewed intent with no category posts no economic category: the cash flow leaves the movement unclassified",
)
async def test_statement_opening_balance_uses_persisted_usd_base(db, test_user) -> None:
    payload = _drawdown_payload()
    payload["currency"] = "USD"
    for txn in payload["transactions"]:
        txn["currency"] = "USD"
    service = ExtractionService()
    service.extract_financial_data = AsyncMock(return_value=payload)
    _, stmt, txns = await parse_and_load_statement_projection(
        service,
        db=db,
        source=DocumentSource.resolve(
            path=Path("effective-usd-opening.pdf"), content=_pdf_for_payload(payload, "effective-usd-opening")
        ),
        institution="GXS",
        user_id=test_user.id,
    )
    await set_base_currency(db, "USD", user_id=test_user.id)
    await _attach_dispositions(db, test_user.id, txns)
    posted = await try_auto_approve_high_confidence_statement(
        db, stmt.id, test_user.id, dependencies=posting_dependencies()
    )
    await db.commit()
    lines = (
        await db.execute(
            select(JournalLine).join(JournalEntry).where(JournalEntry.memo == "Opening balance (statement import)")
        )
    ).scalars()
    assert posted >= 1 and {line.currency for line in lines} == {"USD"}
