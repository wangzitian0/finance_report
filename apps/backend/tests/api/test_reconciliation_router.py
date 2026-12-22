from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import status
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from src.audit import STATEMENT_SOURCE_TYPES, JournalEntrySourceType, TraceRecordType, TraceResult
from src.audit.orm import TraceRecordRow
from src.extraction import BankStatementStatus, DocumentType
from src.reconciliation.orm.classification import TransactionClassification
from src.extraction.orm.layer2 import AtomicTransaction
from src.extraction.orm.statement_summary import StatementSummary
from src.identity.extension.sql import User
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
    ValidationError,
    post_journal_entry,
    submit_manual_journal_entry,
    validate_manual_journal_entry_for_post,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.reconciliation import EntryCreationError, ReconciliationStatus
from src.reconciliation.orm.reconciliation import ReconciliationMatch
from tests.factories import (
    AccountFactory,
    AtomicTransactionFactory,
    JournalEntryFactory,
    ReconciliationMatchFactory,
    StatementSummaryFactory,
    UploadedDocumentFactory,
    UserFactory,
)

pytestmark = pytest.mark.asyncio


async def _make_statement(
    db,
    user: User,
    *,
    institution: str = "Test Bank",
    status: BankStatementStatus = BankStatementStatus.PARSED,
    **kwargs,
) -> StatementSummary:
    doc = await UploadedDocumentFactory.create_async(db, user_id=user.id)
    return await StatementSummaryFactory.create_async(
        db,
        user_id=user.id,
        uploaded_document_id=doc.id,
        file_hash=doc.file_hash,
        institution=institution,
        status=status,
        **kwargs,
    )


def _make_txn(statement: StatementSummary, amount: Decimal = Decimal("100.00"), **kwargs) -> AtomicTransaction:
    return AtomicTransactionFactory.build(
        user_id=statement.user_id,
        source_documents=[
            {"doc_id": str(statement.uploaded_document_id), "doc_type": DocumentType.BANK_STATEMENT.value}
        ],
        txn_date=date(2024, 1, 15),
        amount=amount,
        **kwargs,
    )


async def _seed_matches(db, user: User, statuses: list[ReconciliationStatus]) -> list[ReconciliationMatch]:
    stmt = await _make_statement(db, user)
    txns = [_make_txn(stmt) for _ in statuses]
    db.add_all(txns)
    await db.flush()
    matches = [
        ReconciliationMatchFactory.build(atomic_txn_id=txn.id, status=s, match_score=85, journal_entry_ids=[])
        for txn, s in zip(txns, statuses)
    ]
    db.add_all(matches)
    await db.commit()
    return matches


async def _seed_expense_setup(
    db, user: User, *, expense_name: str = "Expense"
) -> tuple[Account, StatementSummary, AtomicTransaction, Account]:
    bank = await AccountFactory.create_async(db, user_id=user.id, name=f"Mapped Bank {uuid4().hex[:8]}")
    stmt = await _make_statement(db, user, account_id=bank.id)
    expense = await AccountFactory.create_async(
        db, user_id=user.id, name=f"{expense_name} {uuid4().hex[:8]}", type=AccountType.EXPENSE
    )
    txn = _make_txn(stmt)
    db.add(txn)
    await db.commit()
    return bank, stmt, txn, expense


class TestReconciliationEndpoints:
    @pytest.mark.parametrize(
        ("url", "statuses", "expected_len"),
        [
            ("/reconciliation/matches", [ReconciliationStatus.PENDING_REVIEW, ReconciliationStatus.AUTO_ACCEPTED], 2),
            (
                "/reconciliation/matches?status=pending_review",
                [ReconciliationStatus.PENDING_REVIEW, ReconciliationStatus.AUTO_ACCEPTED],
                1,
            ),
            ("/reconciliation/pending", [ReconciliationStatus.PENDING_REVIEW, ReconciliationStatus.PENDING_REVIEW], 2),
        ],
    )
    async def test_list_matches_and_pending(
        self, client: AsyncClient, db, test_user: User, url, statuses, expected_len
    ):
        await _seed_matches(db, test_user, statuses)
        data = (resp := await client.get(url)).json()
        assert (
            resp.status_code == status.HTTP_200_OK
            and {"items", "total"} <= data.keys()
            and len(data["items"]) == expected_len
        )

    @pytest.mark.uc("UC-21")
    async def test_submit_reviewed_disposition_from_unmatched_success(self, client: AsyncClient, db, test_user: User):
        _, _, transaction, expense = await _seed_expense_setup(db, test_user, expense_name="Expense - Dining")
        response = await client.post(
            f"/reconciliation/unmatched/{transaction.id}/reviewed-dispositions",
            json={
                "intent": "expense",
                "counter_account_id": str(expense.id),
                "category": "DINING",
                "rationale": "Reviewed against the merchant and receipt.",
            },
        )
        assert (
            response.status_code == status.HTTP_200_OK
            and {"id", "entry_date", "memo", "status", "total_amount"} <= response.json().keys()
        )
        entries = (
            (
                await db.execute(
                    select(JournalEntry).where(
                        JournalEntry.user_id == test_user.id,
                        JournalEntry.source_type.in_(STATEMENT_SOURCE_TYPES),
                        JournalEntry.source_id == transaction.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        traces = (
            (
                await db.execute(
                    select(TraceRecordRow)
                    .where(
                        TraceRecordRow.scope_id == str(test_user.id), TraceRecordRow.target_id == str(transaction.id)
                    )
                    .order_by(TraceRecordRow.occurred_at, TraceRecordRow.id)
                )
            )
            .scalars()
            .all()
        )
        manual = next(row for row in traces if row.assertion_kind == "economic_intent")
        decisions = [row for row in traces if row.record_type is TraceRecordType.DECISION]
        assert (
            len(entries) == 1
            and len(traces) == 4
            and len(decisions) == 2
            and all(row.result is TraceResult.AUTHORITATIVE for row in decisions)
        )
        assert (
            manual.record_type,
            manual.authority_package,
            manual.authority_tier,
            manual.provenance,
            manual.execution_stage,
            manual.score,
        ) == (TraceRecordType.OBSERVATION, "reconciliation", "CODE-ONLY", "manual", "manual.adjudication", None)
        assert (
            await db.execute(
                select(TransactionClassification).where(TransactionClassification.atomic_txn_id == transaction.id)
            )
        ).scalars().all() == []

    async def test_reviewed_disposition_idempotent_and_conflicts(self, client: AsyncClient, db, test_user: User):
        _, _, transaction, expense = await _seed_expense_setup(db, test_user, expense_name="Expense - Transport")
        income = await AccountFactory.create_async(
            db, user_id=test_user.id, name=f"Income - Invalid {uuid4().hex[:8]}", type=AccountType.INCOME
        )
        await db.commit()
        payload = {
            "intent": "expense",
            "counter_account_id": str(expense.id),
            "category": "TRANSPORT",
            "rationale": "Reviewed transit charge.",
        }
        first = await client.post(f"/reconciliation/unmatched/{transaction.id}/reviewed-dispositions", json=payload)
        second = await client.post(f"/reconciliation/unmatched/{transaction.id}/reviewed-dispositions", json=payload)
        assert first.status_code == 200 and second.status_code == 200 and second.json()["id"] == first.json()["id"]
        assert (
            conflict := await client.post(
                f"/reconciliation/unmatched/{transaction.id}/reviewed-dispositions",
                json={**payload, "rationale": "A different evidence review must not rewrite the posted decision."},
            )
        ).status_code == 400 and "incompatible" in conflict.json()["detail"].lower()
        assert (
            await client.post(
                f"/reconciliation/unmatched/{transaction.id}/reviewed-dispositions",
                json={**payload, "counter_account_id": str(income.id)},
            )
        ).status_code == 400
        assert (
            len(
                (await db.execute(select(TraceRecordRow).where(TraceRecordRow.target_id == str(transaction.id))))
                .scalars()
                .all()
            )
            == 4
        )

    async def test_reviewed_disposition_rejects_unmatched_bypasses(self, client: AsyncClient, db, test_user: User):
        _, statement, transfer_txn, expense = await _seed_expense_setup(
            db, test_user, expense_name="Expense - Matched Target"
        )
        asset = await AccountFactory.create_async(
            db, user_id=test_user.id, name=f"Asset - Transfer Target {uuid4().hex[:8]}"
        )
        matched_txn = _make_txn(statement)
        db.add(matched_txn)
        await db.flush()
        db.add(ReconciliationMatchFactory.build(atomic_txn_id=matched_txn.id, journal_entry_ids=[]))
        await db.commit()

        assert (
            t := await client.post(
                f"/reconciliation/unmatched/{transfer_txn.id}/reviewed-dispositions",
                json={"intent": "transfer", "counter_account_id": str(asset.id), "rationale": "Needs matched pair."},
            )
        ).status_code == 400 and "transfer_unmatched" in t.json()["detail"]
        assert (
            m := await client.post(
                f"/reconciliation/unmatched/{matched_txn.id}/reviewed-dispositions",
                json={
                    "intent": "expense",
                    "counter_account_id": str(expense.id),
                    "category": "DINING",
                    "rationale": "Already matched.",
                },
            )
        ).status_code == 400 and "already has a reconciliation match" in m.json()["detail"]
        for txn_id in (transfer_txn.id, matched_txn.id):
            assert (
                await db.execute(select(JournalEntry).where(JournalEntry.source_id == txn_id))
            ).scalars().all() == []

    @pytest.mark.parametrize("valid_entry", [True, False])
    async def test_list_matches_entry_summaries(self, client: AsyncClient, db, test_user: User, valid_entry: bool):
        entry_ids = (
            [str((await JournalEntryFactory.create_balanced_async(db, test_user.id))[0].id)]
            if valid_entry
            else [str(uuid4())]
        )
        txn = _make_txn(await _make_statement(db, test_user))
        db.add(txn)
        await db.flush()
        db.add(ReconciliationMatchFactory.build(atomic_txn_id=txn.id, journal_entry_ids=entry_ids))
        await db.commit()

        resp = await client.get("/reconciliation/matches")
        entries = resp.json()["items"][0]["entries"]
        assert resp.status_code == status.HTTP_200_OK and (
            (
                len(entries) > 0
                and {"id", "memo", "entry_date", "total_amount"} <= entries[0].keys()
                and entries[0]["memo"]
                and entries[0]["entry_date"]
                and Decimal(str(entries[0]["total_amount"])) > 0
            )
            if valid_entry
            else entries == []
        )


async def _create_test_bank_account(db, user: User, currency: str = "SGD") -> Account:
    return await AccountFactory.create_async(
        db, user_id=user.id, name=f"Bank Account {uuid4().hex[:8]}", type=AccountType.ASSET, currency=currency
    )


class TestReconciliationAdjustmentApi:
    @pytest.mark.uc("UC-31")
    @pytest.mark.parametrize(
        ("bank_balance", "expected_diff", "is_gain", "bank_dir", "rounding_dir"),
        [
            ("500.03", "0.03", True, Direction.DEBIT, Direction.CREDIT),
            ("499.97", "-0.03", False, Direction.CREDIT, Direction.DEBIT),
        ],
    )
    async def test_adjustment_gain_and_loss_success(
        self, client: AsyncClient, db, test_user: User, bank_balance, expected_diff, is_gain, bank_dir, rounding_dir
    ):
        bank = await _create_test_bank_account(db, test_user, currency="SGD")
        await db.commit()
        resp = await client.post(
            "/reconciliation/adjustments",
            json={"account_id": str(bank.id), "bank_balance": bank_balance, "book_balance": "500.00"},
        )
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert (data["account_id"], data["difference"], data["is_gain"]) == (str(bank.id), expected_diff, is_gain)
        entry = (
            await db.execute(
                select(JournalEntry)
                .options(selectinload(JournalEntry.lines).selectinload(JournalLine.account))
                .where(JournalEntry.id == UUID(data["journal_entry_id"]))
            )
        ).scalar_one()
        assert entry.status == JournalEntryStatus.POSTED and len(entry.lines) == 2
        lines = {line.account_id: line for line in entry.lines}
        rounding = next(line for line in entry.lines if line.account_id != bank.id)
        assert (lines[bank.id].direction, lines[bank.id].amount) == (bank_dir, Decimal("0.03"))
        assert (rounding.account.name, rounding.account.currency, rounding.direction, rounding.amount) == (
            "BankRoundingDifference",
            "SGD",
            rounding_dir,
            Decimal("0.03"),
        )
        assert rounding.account.type in (AccountType.INCOME, AccountType.EXPENSE)

    @pytest.mark.uc("UC-31")
    @pytest.mark.parametrize(
        ("missing_acc", "currency", "bank_balance", "expected_status", "detail_part"),
        [
            (False, "SGD", "501.00", status.HTTP_400_BAD_REQUEST, "exceeds immaterial threshold"),
            (True, "SGD", "500.03", status.HTTP_404_NOT_FOUND, None),
            (False, "USD", "500.03", status.HTTP_400_BAD_REQUEST, "fx_rate is required"),
        ],
    )
    async def test_adjustment_error_cases(
        self,
        client: AsyncClient,
        db,
        test_user: User,
        missing_acc,
        currency,
        bank_balance,
        expected_status,
        detail_part,
    ):
        if missing_acc:
            acc_id = uuid4()
        else:
            acc_id = (await _create_test_bank_account(db, test_user, currency=currency)).id
            await db.commit()
        resp = await client.post(
            "/reconciliation/adjustments",
            json={"account_id": str(acc_id), "bank_balance": bank_balance, "book_balance": "500.00"},
        )
        assert resp.status_code == expected_status
        if detail_part:
            assert detail_part in resp.json()["detail"]

    async def test_adjustment_non_base_currency_with_fx_rate(self, client: AsyncClient, db, test_user: User):
        bank = await _create_test_bank_account(db, test_user, currency="USD")
        await db.commit()
        resp = await client.post(
            "/reconciliation/adjustments",
            json={"account_id": str(bank.id), "bank_balance": "500.03", "book_balance": "500.00", "fx_rate": "1.35"},
        )
        assert resp.status_code == status.HTTP_200_OK
        entry = (
            await db.execute(
                select(JournalEntry)
                .options(selectinload(JournalEntry.lines))
                .where(JournalEntry.id == UUID(resp.json()["journal_entry_id"]))
            )
        ).scalar_one()
        assert all(line.fx_rate == Decimal("1.35") for line in entry.lines)
