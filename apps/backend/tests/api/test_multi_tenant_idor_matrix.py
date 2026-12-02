"""Cross-tenant IDOR matrix across core user-owned API resources."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.advisor.orm.chat import ChatMessage, ChatMessageRole, ChatSession, ChatSessionStatus
from src.extraction import BankStatementStatus, StatementSummary, TransactionDirection
from src.identity import User, create_access_token
from src.ledger import Account, AccountType, JournalEntry, JournalEntryStatus
from src.main import app
from src.reconciliation import ReconciliationMatch, ReconciliationStatus
from src.workflow.base.types import WorkflowEventFamily, WorkflowEventSeverity, WorkflowEventStatus
from src.workflow.orm.models import WorkflowEvent
from tests.factories import (
    AccountFactory,
    AtomicTransactionFactory,
    ReconciliationMatchFactory,
    StatementSummaryFactory,
    UploadedDocumentFactory,
    UserFactory,
)


@asynccontextmanager
async def _attacker_client(db: AsyncSession, test_database_url: str) -> AsyncIterator[AsyncClient]:
    os.environ["DATABASE_URL"] = test_database_url
    attacker = await UserFactory.create_async(db)
    await db.commit()
    token = create_access_token(data={"sub": str(attacker.id)})
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    ) as ac:
        yield ac


async def test_accounts_and_journal_entries_cross_tenant_idor_denied(
    client: AsyncClient, db: AsyncSession, test_user: User, test_database_url: str
) -> None:
    victim_bank = await AccountFactory.create_async(
        db, user_id=test_user.id, name="Victim Bank", type=AccountType.ASSET, currency="SGD"
    )
    victim_income = await AccountFactory.create_async(
        db, user_id=test_user.id, name="Victim Income", type=AccountType.INCOME, currency="SGD"
    )
    await db.commit()

    def _entry_payload(memo: str) -> dict:
        return {
            "entry_date": date(2026, 1, 15).isoformat(),
            "memo": memo,
            "rationale": f"Victim attested {memo}",
            "lines": [
                {"account_id": str(victim_bank.id), "direction": "DEBIT", "amount": "100.00", "currency": "SGD"},
                {"account_id": str(victim_income.id), "direction": "CREDIT", "amount": "100.00", "currency": "SGD"},
            ],
        }

    draft_resp = await client.post("/journal-entries", json=_entry_payload("Victim Draft"))
    posted_resp = await client.post("/journal-entries", json=_entry_payload("Victim Posted"))
    assert draft_resp.status_code == 201 and posted_resp.status_code == 201
    draft_id = draft_resp.json()["id"]
    posted_id = posted_resp.json()["id"]
    assert (await client.post(f"/journal-entries/{posted_id}/postings")).status_code == 200

    victim_bank_id = victim_bank.id

    async with _attacker_client(db, test_database_url) as attacker:
        assert (await attacker.put(f"/accounts/{victim_bank_id}", json={"name": "Hijacked"})).status_code == 404
        assert (await attacker.delete(f"/accounts/{victim_bank_id}")).status_code == 404
        assert (await attacker.get(f"/journal-entries/{draft_id}")).status_code == 404
        assert (await attacker.post(f"/journal-entries/{draft_id}/postings")).status_code == 404
        assert (await attacker.delete(f"/journal-entries/{draft_id}")).status_code == 404
        void_resp = await attacker.post(f"/journal-entries/{posted_id}/voidings", json={"reason": "cross-tenant"})
        assert void_resp.status_code == 400

    db.expire_all()
    bank_row = await db.get(Account, victim_bank_id)
    draft_row = await db.get(JournalEntry, UUID(draft_id))
    posted_row = await db.get(JournalEntry, UUID(posted_id))
    assert bank_row is not None and bank_row.name == "Victim Bank"
    assert draft_row is not None and draft_row.status == JournalEntryStatus.DRAFT
    assert posted_row is not None and posted_row.status == JournalEntryStatus.POSTED


async def test_statements_cross_tenant_idor_denied(db: AsyncSession, test_user: User, test_database_url: str) -> None:
    doc = await UploadedDocumentFactory.create_async(db, user_id=test_user.id)
    stmt = await StatementSummaryFactory.create_async(
        db,
        user_id=test_user.id,
        uploaded_document_id=doc.id,
        file_hash=doc.file_hash,
        institution="Victim Bank",
        status=BankStatementStatus.PARSED,
    )
    await db.commit()
    stmt_id = stmt.id

    async with _attacker_client(db, test_database_url) as attacker:
        for method, path, payload in (
            ("GET", f"/statements/{stmt_id}", None),
            ("GET", f"/statements/{stmt_id}/document", None),
            ("GET", f"/statements/{stmt_id}/runs", None),
            ("POST", f"/statements/{stmt_id}/runs", {"kind": "extract"}),
            ("GET", f"/statements/{stmt_id}/review", None),
            ("POST", f"/statements/{stmt_id}/approvals", {}),
            ("POST", f"/statements/{stmt_id}/rejections", {"notes": "hijack"}),
            ("DELETE", f"/statements/{stmt_id}", None),
        ):
            resp = await attacker.request(method, path, json=payload)
            assert resp.status_code == 404, f"{method} {path} returned {resp.status_code}: {resp.text}"

    db.expire_all()
    stmt_row = await db.get(StatementSummary, stmt_id)
    assert stmt_row is not None and stmt_row.status == BankStatementStatus.PARSED


async def test_chat_reconciliation_snapshots_and_workflow_cross_tenant_idor_denied(
    client: AsyncClient, db: AsyncSession, test_user: User, test_database_url: str
) -> None:
    session = ChatSession(user_id=test_user.id, title="Private Chat", status=ChatSessionStatus.ACTIVE)
    db.add(session)
    await db.flush()
    db.add(ChatMessage(session_id=session.id, role=ChatMessageRole.USER, content="Secret question"))

    bank = await AccountFactory.create_async(db, user_id=test_user.id, name="Victim Custody", currency="SGD")
    txn = await AtomicTransactionFactory.create_async(
        db, user_id=test_user.id, description="Victim Txn", amount=Decimal("25.00"), direction=TransactionDirection.OUT
    )
    match = await ReconciliationMatchFactory.create_async(
        db, atomic_txn_id=txn.id, journal_entry_ids=[], status=ReconciliationStatus.PENDING_REVIEW, match_score=85
    )

    event = WorkflowEvent(
        user_id=test_user.id,
        family=WorkflowEventFamily.REVIEW_REQUIRED,
        severity=WorkflowEventSeverity.ACTION_REQUIRED,
        status=WorkflowEventStatus.UNREAD,
        title="Victim review required",
        summary="Victim summary",
        source_type="statement",
        source_id=uuid4(),
        action_href="/statements",
        dedupe_key=f"victim-{uuid4().hex}",
    )
    db.add(event)
    await db.commit()
    session_id, bank_id, txn_id, match_id, event_id = session.id, bank.id, txn.id, match.id, event.id

    snap_resp = await client.post("/reports/package/snapshots", json={"framework_id": "personal_us_gaap_like"})
    assert snap_resp.status_code == 200, snap_resp.text
    snapshot_id = snap_resp.json()["id"]

    async with _attacker_client(db, test_database_url) as attacker:
        assert (await attacker.get("/chat/history", params={"session_id": str(session_id)})).status_code == 404
        history_all = await attacker.get("/chat/history")
        assert history_all.status_code == 200 and history_all.json()["sessions"] == []
        assert (await attacker.delete(f"/chat/sessions/{session_id}")).status_code == 404

        assert (
            await attacker.patch(f"/reconciliation/matches/{match_id}", json={"action": "accept"})
        ).status_code == 404
        batch = await attacker.post("/reconciliation/matches", json={"action": "accept", "match_ids": [str(match_id)]})
        assert batch.status_code == 200 and batch.json()["approved_count"] == 0
        assert (await attacker.get(f"/reconciliation/transactions/{txn_id}/anomalies")).status_code == 404
        adj = await attacker.post(
            "/reconciliation/adjustments",
            json={"account_id": str(bank_id), "bank_balance": "500.03", "book_balance": "500.00"},
        )
        assert adj.status_code == 404

        snaps_list = await attacker.get("/reports/package/snapshots")
        assert snaps_list.status_code == 200 and snaps_list.json() == []
        assert (await attacker.get(f"/reports/package/snapshots/{snapshot_id}")).status_code == 404
        assert (
            await attacker.get(f"/reports/package/snapshots/{snapshot_id}/exports", params={"format": "json"})
        ).status_code == 404

        events_list = await attacker.get("/workflow/events")
        assert events_list.status_code == 200
        assert str(event_id) not in {item["id"] for item in events_list.json()["items"]}
        assert (await attacker.patch(f"/workflow/events/{event_id}", json={"status": "read"})).status_code == 404

    db.expire_all()
    chat_row = (await db.execute(select(ChatSession).where(ChatSession.id == session_id))).scalar_one()
    match_row = (await db.execute(select(ReconciliationMatch).where(ReconciliationMatch.id == match_id))).scalar_one()
    event_row = (await db.execute(select(WorkflowEvent).where(WorkflowEvent.id == event_id))).scalar_one()
    assert chat_row.status == ChatSessionStatus.ACTIVE
    assert match_row.status == ReconciliationStatus.PENDING_REVIEW
    assert event_row.status == WorkflowEventStatus.UNREAD
