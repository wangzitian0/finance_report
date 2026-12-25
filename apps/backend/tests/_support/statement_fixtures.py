"""Shared statement ingestion and checkpoint fixtures extracted from integration tests (#3322)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import fitz
import pytest_asyncio
from moto import mock_aws
from pydantic_ai import BinaryContent, ImageUrl

from src.audit import SqlTraceRecordRepository, TraceEmitter
from src.audit.money import Money
from src.config import settings
from src.database import create_session_maker_from_db
from src.extraction import (
    BankStatementStatus,
    ParseJob,
    ReviewedStatementEnvelopeCommand,
    TransactionDirection,
    confirm_reviewed_statement_envelope,
    extraction_trace_policy_registry,
    wait_for_parse_tasks,
)
from src.extraction.orm.statement_summary import StatementSummary
from src.reconciliation import ClassificationStatus, RuleType
from src.reconciliation.extension import transaction_classification
from src.extraction.extension.statement_posting import auto_create_posted_entries_for_statement
from src.extraction.extension.statement_validation import (
    approve_statement_with_transactions,
    resolve_statement_transactions,
)
from src.reconciliation.extension.transaction_classification import CategoryProposal
from src.extraction.orm.layer2 import AtomicTransaction
from src.reconciliation.orm.classification import ClassificationRule, TransactionClassification
from src.extraction.orm.reviewed_statement_envelope import StatementExtractionResultRecord
from src.ledger import (
    AccountType,
    Entry,
    post_entry,
)
from src.ledger.orm.account import Account
from src.runtime import StorageService
from tests._support.fake_llm import install_fake_model
from tests._support.trusted_year import TRUSTED_YEAR_SCENARIO
from tests.factories import AccountFactory
from tests.statement_ingestion import execute_statement_ingestion, posting_dependencies, run_for


async def attach_reviewed_corpus_semantics(db, user_id, transactions: list[AtomicTransaction]) -> None:
    if not transactions:
        return
    currency, base_date, suffix = transactions[0].currency, min(t.txn_date for t in transactions), uuid4()
    rules = {}
    for direction, acc_type, cat in (
        (TransactionDirection.IN, AccountType.INCOME, "CORPUS_REVIEWED_INCOME"),
        (TransactionDirection.OUT, AccountType.EXPENSE, "CORPUS_REVIEWED_EXPENSE"),
    ):
        acc = await AccountFactory.create_async(
            db, user_id=user_id, name=f"{acc_type.value.title()} - Corpus Reviewed", type=acc_type, currency=currency
        )
        rules[direction] = ClassificationRule(
            user_id=user_id,
            created_by=user_id,
            version_number=1,
            effective_date=base_date,
            is_active=False,
            rule_name=f"corpus-{direction.value}-{suffix}",
            rule_type=RuleType.ML_MODEL,
            rule_config={},
            tag_mappings={"category": cat, "rationale": "corpus reviewer confirmation"},
            default_account_id=acc.id,
        )
    db.add_all(rules.values())
    await db.flush()
    db.add_all(
        [
            TransactionClassification(
                atomic_txn_id=t.id,
                rule_version_id=rules[t.direction].id,
                account_id=rules[t.direction].default_account_id,
                tags={
                    "category": "CORPUS_REVIEWED_INCOME"
                    if t.direction is TransactionDirection.IN
                    else "CORPUS_REVIEWED_EXPENSE",
                    "rationale": "corpus reviewer confirmation",
                    "accepted_by_user": True,
                },
                confidence_score=100,
                status=ClassificationStatus.APPLIED,
            )
            for t in transactions
        ]
    )
    await db.commit()


async def attach_dispositions(db, user_id, transactions) -> None:
    from sqlalchemy import select

    specs = {
        "Loan principal payment": ("Liability - Loan Principal", AccountType.LIABILITY, "loan_principal", None),
        "Interest": ("Income - Interest", AccountType.INCOME, None, "INTEREST"),
        "Salary credit": ("Income - Salary", AccountType.INCOME, None, "SALARY"),
    }
    for txn in transactions:
        name, acc_type, intent, cat = specs[txn.description]
        counter = (
            await db.execute(select(Account).where(Account.user_id == user_id, Account.name == name))
        ).scalar_one_or_none()
        if counter is None:
            counter = Account(
                user_id=user_id,
                name=name,
                code={AccountType.LIABILITY: "2101", AccountType.INCOME: "4102" if cat == "INTEREST" else "4101"}[
                    acc_type
                ],
                type=acc_type,
                currency=txn.currency,
            )
            db.add(counter)
            await db.flush()
        tags = {k: v for k, v in (("intent", intent), ("category", cat)) if v is not None}
        rule = ClassificationRule(
            user_id=user_id,
            version_number=1,
            effective_date=txn.txn_date,
            rule_name=f"Reviewed {txn.id}",
            rule_type=RuleType.ML_MODEL,
            rule_config={},
            tag_mappings=tags,
            default_account_id=counter.id,
            is_active=False,
            created_by=user_id,
        )
        db.add(rule)
        await db.flush()
        db.add(
            TransactionClassification(
                atomic_txn_id=txn.id,
                rule_version_id=rule.id,
                account_id=counter.id,
                tags={**tags, "accepted_by_user": True},
                confidence_score=100,
                status=ClassificationStatus.APPLIED,
            )
        )
    await db.flush()


def _bank_csv() -> bytes:
    return (
        b"Statement Currency,Date,Description,Debit Amount,Credit Amount\n"
        b"SGD,2026-06-05,Salary credit,,5000.00\n"
        b"SGD,2026-06-10,Rent debit,1000.00,\n"
        b"SGD,2026-06-15,Buy security,1000.00,\n"
    )


async def _async_set(val):
    return val


async def ingest_reviewed_bank_statement(db, *, user_id, bank: Account, securities_id) -> None:
    content = _bank_csv()
    digest = hashlib.sha256(content).hexdigest()
    statement = StatementSummary(
        user_id=user_id, file_hash=digest, institution="DBS", status=BankStatementStatus.UPLOADED
    )
    db.add(statement)
    await db.flush()
    statement_id = statement.id
    await db.commit()
    await execute_statement_ingestion(
        ParseJob(
            statement_id=statement_id,
            run_id=await run_for(db, statement_id),
            filename="trusted-year-v0.csv",
            institution="DBS",
            user_id=user_id,
            account_id=bank.id,
            file_hash=digest,
            storage_key="trusted-year/v0.csv",
        ),
        content=content,
        session_maker=create_session_maker_from_db(db),
    )
    db.expire_all()
    statement = await db.get(StatementSummary, statement_id)
    transactions = await resolve_statement_transactions(db, statement)
    inv_txn = next(t for t in transactions if t.description == "Buy security")
    await post_entry(
        db,
        user_id=user_id,
        entry_date=inv_txn.txn_date,
        memo="TrustedYearScenario v0 investment purchase",
        source_id=inv_txn.id,
        operation="trusted-year-investment-purchase",
        entry=Entry.transfer(
            debit=securities_id,
            credit=bank.id,
            money=Money(inv_txn.amount, inv_txn.currency),
            event_type="investment_buy",
            tags={"asset_identifier": TRUSTED_YEAR_SCENARIO.position.symbol},
        ),
        base_currency="SGD",
    )
    source_record = await db.get(StatementExtractionResultRecord, statement.current_extraction_result_id)
    (
        statement.account_id,
        statement.currency,
        statement.period_start,
        statement.period_end,
        statement.opening_balance,
        statement.closing_balance,
    ) = (
        bank.id,
        "SGD",
        min(t.txn_date for t in transactions),
        max(t.txn_date for t in transactions),
        TRUSTED_YEAR_SCENARIO.opening_cash,
        TRUSTED_YEAR_SCENARIO.expected.ending_cash,
    )
    await db.flush()
    await confirm_reviewed_statement_envelope(
        db,
        user_id=user_id,
        statement_id=statement.id,
        command=ReviewedStatementEnvelopeCommand(
            source_result_digest=source_record.content_digest,
            account_id=bank.id,
            currency="SGD",
            period_start=statement.period_start,
            period_end=statement.period_end,
            opening_balance=statement.opening_balance,
            closing_balance=statement.closing_balance,
            rationale="TrustedYearScenario v0 reviewed source envelope.",
        ),
        trace_emitter=TraceEmitter(SqlTraceRecordRepository(db, extraction_trace_policy_registry())),
    )
    approved, approved_txns = await approve_statement_with_transactions(db, statement.id, user_id)
    outcome = await auto_create_posted_entries_for_statement(
        db,
        approved,
        user_id,
        dependencies=replace(
            posting_dependencies(), transfer_exclusions=lambda _db, ids: _async_set({inv_txn.id} & set(ids))
        ),
        transactions=approved_txns,
    )
    assert (outcome.review_reasons, outcome.created_count) == ((), 2)


async def stream_body(response) -> str:
    return "".join([c.decode() if isinstance(c, bytes) else c async for c in response.body_iterator])


def pdf_with_text(text: str) -> bytes:
    """Render a minimal single-page synthetic PDF containing ``text``."""
    with fitz.open() as doc:
        doc.new_page().insert_text((72, 72), text, fontsize=11)
        return doc.tobytes()


def generated_bank_pdf() -> bytes:
    statement_text = "\n".join(
        [
            "GENERATED CHECKPOINT BANK",
            "Account: ****1234",
            "Currency: SGD",
            "Statement period: 2026-01-01 to 2026-01-31",
            "Opening balance: SGD 1000.00",
            "",
            "Date              Description           Credit    Debit    Balance",
            "2026-01-05    Salary                     500.00                1500.00",
            "2026-01-10    Grocery purchase                      100.00    1400.00",
            "",
            "Closing balance: SGD 1400.00",
            "GENERATED TEST DATA",
        ]
    )
    with fitz.open() as doc:
        doc.new_page().insert_text((50, 60), statement_text, fontsize=11)
        return doc.tobytes()


@dataclass(frozen=True)
class PdfCheckpoint:
    statement_id: UUID
    user_id: UUID
    account_id: UUID
    content: bytes


@pytest_asyncio.fixture
async def uploaded_pdf(client, db, test_user, monkeypatch):
    user_id = test_user.id
    for attr, val in (
        ("s3_endpoint", None),
        ("s3_access_key", "testing"),
        ("s3_secret_key", "testing"),
        ("s3_bucket", "generated-pdf-checkpoint"),
        ("ai_api_key", "controlled-provider"),
        ("ai_provider", "zai"),
        ("enable_ai_classification", True),
        ("statement_disposition_mode", "enforce"),
    ):
        monkeypatch.setattr(settings, attr, val)
    reading = json.dumps(
        {
            "institution": "Generated Checkpoint Bank",
            "account_last4": "1234",
            "currency": "SGD",
            "period_start": "2026-01-01",
            "period_end": "2026-01-31",
            "opening_balance": "1000.00",
            "closing_balance": "1400.00",
            "transactions": [
                {
                    "date": "2026-01-05",
                    "description": "Salary",
                    "amount": "500.00",
                    "direction": "IN",
                    "currency": "SGD",
                    "balance_after": "1500.00",
                },
                {
                    "date": "2026-01-10",
                    "description": "Grocery purchase",
                    "amount": "100.00",
                    "direction": "OUT",
                    "currency": "SGD",
                    "balance_after": "1400.00",
                },
            ],
        }
    )
    payers = {"Salary": "SALARY", "Grocery purchase": "GROCERIES"}

    def reply(content):
        """The reading of the file, and then what each payer of its rows is."""
        if not isinstance(content, str) or '{"index"' not in content:
            return reading
        asked = [json.loads(line) for line in content.splitlines() if line.startswith('{"index"')]
        return json.dumps([{"index": row["index"], "category": payers[row["text"]]} for row in asked])

    sent = install_fake_model(monkeypatch, reply)
    monkeypatch.setattr(
        transaction_classification,
        "propose_categories",
        AsyncMock(
            side_effect=lambda txns, _p: [
                CategoryProposal(
                    category={"Salary": "SALARY", "Grocery purchase": "GROCERIES"}[t.description],
                    confidence=99,
                    reason="Generated proposal",
                )
                for t in txns
            ]
        ),
    )
    content = generated_bank_pdf()
    StorageService._checked_buckets.clear()
    try:
        with mock_aws():
            assert (
                response := await client.post(
                    "/statements", files={"file": ("generated-checkpoint.pdf", content, "application/pdf")}
                )
            ).status_code == 202
            statement_id = UUID(response.json()["id"])
            await wait_for_parse_tasks()
            db.expire_all()
            statement = await db.get(StatementSummary, statement_id)
            assert (
                statement is not None
                and statement.status.value == "approved"
                and statement.account_id is not None
                and statement.validation_error is None
            )
            parts = [part for content in sent for part in (content if isinstance(content, list) else [content])]
            assert any(isinstance(part, (ImageUrl, BinaryContent)) for part in parts)
            assert len(sent) >= 2
            yield PdfCheckpoint(statement_id, user_id, statement.account_id, content)
    finally:
        StorageService._checked_buckets.clear()
