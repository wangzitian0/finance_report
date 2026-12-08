"""Cross-tenant IDOR matrix across all parameterized OpenAPI routes and body-ID mutation vectors."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.advisor.orm.chat import ChatMessage, ChatMessageRole, ChatSession, ChatSessionStatus
from src.extraction import BankStatementStatus, EconomicIntent, TransactionDirection
from src.extraction.orm.statement_summary import StatementSummary
from src.extraction.orm.reviewed_statement_envelope import ReviewedStatementEnvelope
from src.identity import create_access_token
from src.identity.extension.sql import User
from src.ledger import (
    AccountType,
    JournalEntryStatus,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry
from src.main import app
from src.portfolio import CostBasisMethod
from src.portfolio.orm.portfolio import DividendIncome, ManagedPosition
from src.pricing.orm.manual_valuation import ManualValuationSnapshot
from src.pricing.orm.market_data_override import MarketDataOverride
from src.reconciliation import CheckStatus, CheckType, ReconciliationStatus
from src.reconciliation.orm.consistency_check import ConsistencyCheck
from src.reconciliation.orm.reconciliation import ReconciliationMatch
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

EXEMPT_PARAMETERIZED_OPERATIONS: frozenset[tuple[str, str]] = frozenset()


def _parameterized_openapi_operations() -> set[tuple[str, str]]:
    schema = app.openapi()
    return {
        (method.upper(), path)
        for path, item in schema["paths"].items()
        if "{" in path
        for method in item
        if method in {"get", "post", "put", "patch", "delete"}
    }


@asynccontextmanager
async def _client_for_user(user_id: UUID, test_database_url: str) -> AsyncIterator[AsyncClient]:
    prev_db_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = test_database_url
    token = create_access_token(data={"sub": str(user_id)})
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport,
            base_url="http://test",
            headers={"Authorization": f"Bearer {token}"},
        ) as ac:
            yield ac
    finally:
        if prev_db_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_db_url


@asynccontextmanager
async def _attacker_client(db: AsyncSession, test_database_url: str) -> AsyncIterator[tuple[AsyncClient, User]]:
    attacker = await UserFactory.create_async(db)
    await db.commit()
    async with _client_for_user(attacker.id, test_database_url) as ac:
        yield ac, attacker


async def _attack(
    tested_ops: set[tuple[str, str]],
    attacker: AsyncClient,
    method: str,
    template: str,
    path: str,
    **kwargs,
):
    tested_ops.add((method.upper(), template))
    return await attacker.request(method, path, **kwargs)


async def _verify_accounts_and_journal(
    tested_ops: set[tuple[str, str]],
    client: AsyncClient,
    attacker: AsyncClient,
    db: AsyncSession,
    victim_id: UUID,
) -> UUID:
    victim_bank = await AccountFactory.create_async(
        db, user_id=victim_id, name="Victim Bank", type=AccountType.ASSET, currency="SGD"
    )
    victim_income = await AccountFactory.create_async(
        db, user_id=victim_id, name="Victim Income", type=AccountType.INCOME, currency="SGD"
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
    assert (
        await _attack(
            tested_ops,
            attacker,
            "PUT",
            "/accounts/{account_id}",
            f"/accounts/{victim_bank_id}",
            json={"name": "Hijacked"},
        )
    ).status_code == 404
    assert (
        await _attack(tested_ops, attacker, "DELETE", "/accounts/{account_id}", f"/accounts/{victim_bank_id}")
    ).status_code == 404
    assert (
        await _attack(tested_ops, attacker, "GET", "/journal-entries/{entry_id}", f"/journal-entries/{draft_id}")
    ).status_code == 404
    assert (
        await _attack(
            tested_ops,
            attacker,
            "POST",
            "/journal-entries/{entry_id}/postings",
            f"/journal-entries/{draft_id}/postings",
        )
    ).status_code == 404
    assert (
        await _attack(tested_ops, attacker, "DELETE", "/journal-entries/{entry_id}", f"/journal-entries/{draft_id}")
    ).status_code == 404
    void_resp = await _attack(
        tested_ops,
        attacker,
        "POST",
        "/journal-entries/{entry_id}/voidings",
        f"/journal-entries/{posted_id}/voidings",
        json={"reason": "cross-tenant"},
    )
    assert void_resp.status_code == 400

    db.expire_all()
    bank_row = await db.get(Account, victim_bank_id)
    draft_row = await db.get(JournalEntry, UUID(draft_id))
    posted_row = await db.get(JournalEntry, UUID(posted_id))
    assert bank_row is not None and bank_row.name == "Victim Bank"
    assert draft_row is not None and draft_row.status == JournalEntryStatus.DRAFT
    assert posted_row is not None and posted_row.status == JournalEntryStatus.POSTED
    return victim_bank_id


async def _verify_statements(
    tested_ops: set[tuple[str, str]],
    attacker: AsyncClient,
    db: AsyncSession,
    victim_id: UUID,
    victim_bank_id: UUID,
) -> None:
    doc = await UploadedDocumentFactory.create_async(db, user_id=victim_id)
    stmt = await StatementSummaryFactory.create_async(
        db,
        user_id=victim_id,
        uploaded_document_id=doc.id,
        file_hash=doc.file_hash,
        institution="Victim Bank",
        status=BankStatementStatus.PARSED,
    )
    await db.commit()
    stmt_id = stmt.id

    envelope_payload = {
        "source_result_digest": "a" * 64,
        "account_id": str(victim_bank_id),
        "currency": "SGD",
        "period_start": "2026-01-01",
        "period_end": "2026-01-31",
        "opening_balance": "0.00",
        "closing_balance": "100.00",
        "rationale": "Cross-tenant hijack attempt",
    }
    for method, template, path, payload in (
        ("GET", "/statements/{statement_id}", f"/statements/{stmt_id}", None),
        ("GET", "/statements/{statement_id}/document", f"/statements/{stmt_id}/document", None),
        ("GET", "/statements/{statement_id}/runs", f"/statements/{stmt_id}/runs", None),
        ("POST", "/statements/{statement_id}/runs", f"/statements/{stmt_id}/runs", {"kind": "extract"}),
        ("GET", "/statements/{statement_id}/review", f"/statements/{stmt_id}/review", None),
        ("POST", "/statements/{statement_id}/approvals", f"/statements/{stmt_id}/approvals", {}),
        ("POST", "/statements/{statement_id}/rejections", f"/statements/{stmt_id}/rejections", {"notes": "hijack"}),
        ("DELETE", "/statements/{statement_id}", f"/statements/{stmt_id}", None),
        ("GET", "/statements/{statement_id}/conflicts", f"/statements/{stmt_id}/conflicts", None),
        (
            "POST",
            "/statements/{statement_id}/conflict-resolutions",
            f"/statements/{stmt_id}/conflict-resolutions",
            {"note": "hijack"},
        ),
        (
            "POST",
            "/statements/{statement_id}/review-envelopes",
            f"/statements/{stmt_id}/review-envelopes",
            envelope_payload,
        ),
    ):
        resp = await _attack(tested_ops, attacker, method, template, path, json=payload)
        assert resp.status_code == 404, f"{method} {path} returned {resp.status_code}: {resp.text}"

    db.expire_all()
    stmt_row = await db.get(StatementSummary, stmt_id)
    assert stmt_row is not None and stmt_row.status == BankStatementStatus.PARSED
    assert stmt_row.stage1_conflicts_resolved_at is None
    env_count = await db.scalar(select(func.count(ReviewedStatementEnvelope.id)))
    assert env_count == 0


async def _verify_chat_reconciliation_snapshots_and_workflow(
    tested_ops: set[tuple[str, str]],
    client: AsyncClient,
    attacker: AsyncClient,
    db: AsyncSession,
    victim_id: UUID,
    victim_expense_id: UUID,
) -> UUID:
    session = ChatSession(user_id=victim_id, title="Private Chat", status=ChatSessionStatus.ACTIVE)
    db.add(session)
    await db.flush()
    db.add(ChatMessage(session_id=session.id, role=ChatMessageRole.USER, content="Secret question"))

    bank = await AccountFactory.create_async(db, user_id=victim_id, name="Victim Custody", currency="SGD")
    txn = await AtomicTransactionFactory.create_async(
        db, user_id=victim_id, description="Victim Txn", amount=Decimal("25.00"), direction=TransactionDirection.OUT
    )
    match = await ReconciliationMatchFactory.create_async(
        db, atomic_txn_id=txn.id, journal_entry_ids=[], status=ReconciliationStatus.PENDING_REVIEW, match_score=85
    )
    check = ConsistencyCheck(
        user_id=victim_id,
        check_type=CheckType.ANOMALY,
        status=CheckStatus.PENDING,
        related_txn_ids=[str(txn.id)],
        details={"reason": "victim anomaly"},
        severity="high",
    )
    db.add(check)
    event = WorkflowEvent(
        user_id=victim_id,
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
    session_id, bank_id, txn_id, match_id, check_id, event_id = (
        session.id,
        bank.id,
        txn.id,
        match.id,
        check.id,
        event.id,
    )

    snap_resp = await client.post("/reports/package/snapshots", json={"framework_id": "personal_us_gaap_like"})
    assert snap_resp.status_code == 200, snap_resp.text
    snapshot_id = snap_resp.json()["id"]

    assert (await attacker.get("/chat/history", params={"session_id": str(session_id)})).status_code == 404
    history_all = await attacker.get("/chat/history")
    assert history_all.status_code == 200 and history_all.json()["sessions"] == []
    assert (
        await _attack(tested_ops, attacker, "DELETE", "/chat/sessions/{session_id}", f"/chat/sessions/{session_id}")
    ).status_code == 404

    assert (
        await _attack(
            tested_ops,
            attacker,
            "PATCH",
            "/reconciliation/matches/{match_id}",
            f"/reconciliation/matches/{match_id}",
            json={"action": "accept"},
        )
    ).status_code == 404
    batch = await attacker.post("/reconciliation/matches", json={"action": "accept", "match_ids": [str(match_id)]})
    assert batch.status_code == 200 and batch.json()["approved_count"] == 0
    assert (
        await _attack(
            tested_ops,
            attacker,
            "GET",
            "/reconciliation/transactions/{txn_id}/anomalies",
            f"/reconciliation/transactions/{txn_id}/anomalies",
        )
    ).status_code == 404
    assert (
        await _attack(
            tested_ops,
            attacker,
            "POST",
            "/reconciliation/consistency-checks/{check_id}/resolutions",
            f"/reconciliation/consistency-checks/{check_id}/resolutions",
            json={"action": "approve", "note": "hijack"},
        )
    ).status_code == 404
    assert (
        await _attack(
            tested_ops,
            attacker,
            "POST",
            "/reconciliation/unmatched/{txn_id}/reviewed-dispositions",
            f"/reconciliation/unmatched/{txn_id}/reviewed-dispositions",
            json={
                "intent": EconomicIntent.EXPENSE.value,
                "counter_account_id": str(victim_expense_id),
                "rationale": "cross-tenant disposition",
            },
        )
    ).status_code == 404
    adj = await attacker.post(
        "/reconciliation/adjustments",
        json={"account_id": str(bank_id), "bank_balance": "500.03", "book_balance": "500.00"},
    )
    assert adj.status_code == 404

    snaps_list = await attacker.get("/reports/package/snapshots")
    assert snaps_list.status_code == 200 and snaps_list.json() == []
    assert (
        await _attack(
            tested_ops,
            attacker,
            "GET",
            "/reports/package/snapshots/{snapshot_id}",
            f"/reports/package/snapshots/{snapshot_id}",
        )
    ).status_code == 404
    assert (
        await _attack(
            tested_ops,
            attacker,
            "GET",
            "/reports/package/snapshots/{snapshot_id}/exports",
            f"/reports/package/snapshots/{snapshot_id}/exports",
            params={"format": "json"},
        )
    ).status_code == 404

    events_list = await attacker.get("/workflow/events")
    assert events_list.status_code == 200
    assert str(event_id) not in {item["id"] for item in events_list.json()["items"]}
    assert (
        await _attack(
            tested_ops,
            attacker,
            "PATCH",
            "/workflow/events/{event_id}",
            f"/workflow/events/{event_id}",
            json={"status": "read"},
        )
    ).status_code == 404

    db.expire_all()
    chat_row = (await db.execute(select(ChatSession).where(ChatSession.id == session_id))).scalar_one()
    match_row = (await db.execute(select(ReconciliationMatch).where(ReconciliationMatch.id == match_id))).scalar_one()
    check_row = (await db.execute(select(ConsistencyCheck).where(ConsistencyCheck.id == check_id))).scalar_one()
    event_row = (await db.execute(select(WorkflowEvent).where(WorkflowEvent.id == event_id))).scalar_one()
    assert chat_row.status == ChatSessionStatus.ACTIVE
    assert match_row.status == ReconciliationStatus.PENDING_REVIEW
    assert check_row.status == CheckStatus.PENDING
    assert check_row.resolved_at is None
    assert event_row.status == WorkflowEventStatus.UNREAD
    return session_id


async def _verify_portfolio_routes(
    tested_ops: set[tuple[str, str]],
    client: AsyncClient,
    attacker: AsyncClient,
    db: AsyncSession,
    victim_id: UUID,
) -> None:
    buy_resp = await client.post(
        "/portfolio/trades",
        json={
            "side": "BUY",
            "transaction_date": "2026-01-10",
            "asset_identifier": "AAPL",
            "quantity": "10",
            "unit_price": "100.00",
            "currency": "SGD",
            "fees": "0.00",
            "cost_basis_method": "FIFO",
        },
    )
    sell_resp = await client.post(
        "/portfolio/trades",
        json={
            "side": "SELL",
            "transaction_date": "2026-02-15",
            "asset_identifier": "AAPL",
            "quantity": "4",
            "unit_price": "120.00",
            "currency": "SGD",
            "fees": "0.00",
            "cost_basis_method": "FIFO",
        },
    )
    div_resp = await client.post(
        "/portfolio/AAPL/dividends",
        json={
            "payment_date": "2026-03-01",
            "amount": "25.00",
            "currency": "SGD",
            "dividend_type": "ordinary",
        },
    )
    assert (buy_resp.status_code, sell_resp.status_code, div_resp.status_code) == (201, 201, 201)

    patch_resp = await _attack(
        tested_ops,
        attacker,
        "PATCH",
        "/portfolio/{ticker}",
        "/portfolio/AAPL",
        json={"cost_basis_method": CostBasisMethod.LIFO.value},
    )
    assert patch_resp.status_code == 404

    get_div_resp = await _attack(
        tested_ops, attacker, "GET", "/portfolio/{ticker}/dividends", "/portfolio/AAPL/dividends"
    )
    assert get_div_resp.status_code == 200 and get_div_resp.json() == []

    post_div_resp = await _attack(
        tested_ops,
        attacker,
        "POST",
        "/portfolio/{ticker}/dividends",
        "/portfolio/AAPL/dividends",
        json={"payment_date": "2026-03-02", "amount": "5.00", "currency": "SGD"},
    )
    assert post_div_resp.status_code == 404

    realized_resp = await _attack(
        tested_ops, attacker, "GET", "/portfolio/{ticker}/realized", "/portfolio/AAPL/realized"
    )
    assert realized_resp.status_code == 200 and realized_resp.json() == []

    db.expire_all()
    pos = (
        await db.execute(
            select(ManagedPosition).where(
                ManagedPosition.user_id == victim_id, ManagedPosition.asset_identifier == "AAPL"
            )
        )
    ).scalar_one()
    div_count = await db.scalar(select(func.count(DividendIncome.id)).where(DividendIncome.user_id == victim_id))
    assert pos.cost_basis_method == CostBasisMethod.FIFO
    assert div_count == 1


async def test_openapi_parameterized_idor_matrix_covers_all_routes(
    client: AsyncClient, db: AsyncSession, test_user: User, test_database_url: str
) -> None:
    """Every parameterized OpenAPI route must deny cross-tenant read/write and keep DB state intact."""
    victim_id = test_user.id
    victim_expense = await AccountFactory.create_async(
        db, user_id=victim_id, name="Victim Expense", type=AccountType.EXPENSE, currency="SGD"
    )
    victim_expense_id = victim_expense.id
    await db.commit()

    tested_ops: set[tuple[str, str]] = set()
    async with _attacker_client(db, test_database_url) as (attacker, _attacker_user):
        victim_bank_id = await _verify_accounts_and_journal(tested_ops, client, attacker, db, victim_id)
        await _verify_statements(tested_ops, attacker, db, victim_id, victim_bank_id)
        await _verify_chat_reconciliation_snapshots_and_workflow(
            tested_ops, client, attacker, db, victim_id, victim_expense_id
        )
        await _verify_portfolio_routes(tested_ops, client, attacker, db, victim_id)

    openapi_param_ops = _parameterized_openapi_operations()
    missing = openapi_param_ops - EXEMPT_PARAMETERIZED_OPERATIONS - tested_ops
    assert not missing, f"Untested parameterized OpenAPI operations in IDOR matrix: {sorted(missing)}"
    assert len(openapi_param_ops) >= 29


async def test_foreign_body_id_mutations_denied_across_users(
    client: AsyncClient, db: AsyncSession, test_user: User, test_database_url: str
) -> None:
    """Body-referenced foreign session, account, valuation target, disposition counter-account, and asset IDs must fail."""
    victim_bank = await AccountFactory.create_async(
        db, user_id=test_user.id, name="Victim Body Bank", type=AccountType.ASSET, currency="SGD"
    )
    victim_expense = await AccountFactory.create_async(
        db, user_id=test_user.id, name="Victim Body Expense", type=AccountType.EXPENSE, currency="SGD"
    )
    victim_session = ChatSession(user_id=test_user.id, title="Victim Body Chat", status=ChatSessionStatus.ACTIVE)
    db.add(victim_session)
    await db.flush()
    db.add(ChatMessage(session_id=victim_session.id, role=ChatMessageRole.USER, content="Victim prompt"))
    victim_session_id = victim_session.id
    await db.commit()

    trade_resp = await client.post(
        "/portfolio/trades",
        json={
            "side": "BUY",
            "transaction_date": "2026-01-10",
            "asset_identifier": "AAPL",
            "quantity": "5",
            "unit_price": "100.00",
            "currency": "SGD",
            "fees": "0.00",
            "cost_basis_method": "FIFO",
        },
    )
    assert trade_resp.status_code == 201

    async with _attacker_client(db, test_database_url) as (attacker, attacker_user):
        attacker_expense = await AccountFactory.create_async(
            db, user_id=attacker_user.id, name="Attacker Expense", type=AccountType.EXPENSE, currency="SGD"
        )
        attacker_txn = await AtomicTransactionFactory.create_async(
            db,
            user_id=attacker_user.id,
            description="Attacker Txn",
            amount=Decimal("40.00"),
            direction=TransactionDirection.OUT,
        )
        await db.commit()

        # 1. POST /chat with foreign session_id in JSON body
        chat_resp = await attacker.post(
            "/chat",
            json={"message": "Hijack session", "session_id": str(victim_session.id)},
        )
        assert chat_resp.status_code == 404

        # 2. POST /journal-entries with foreign account_id in lines
        je_resp = await attacker.post(
            "/journal-entries",
            json={
                "entry_date": "2026-01-15",
                "memo": "Foreign line",
                "rationale": "Hijack account",
                "lines": [
                    {"account_id": str(victim_bank.id), "direction": "DEBIT", "amount": "50.00", "currency": "SGD"},
                    {
                        "account_id": str(attacker_expense.id),
                        "direction": "CREDIT",
                        "amount": "50.00",
                        "currency": "SGD",
                    },
                ],
            },
        )
        assert je_resp.status_code in {400, 404}

        # 3. POST /pricing/manual-valuations with foreign target_account_id (both non-zero delta and zero-delta update)
        non_zero_val_resp = await attacker.post(
            "/pricing/manual-valuations",
            json={
                "component_type": "property_value",
                "as_of_date": datetime.now(UTC).date().isoformat(),
                "value": "50000.00",
                "currency": "SGD",
                "source": "Attacker non-zero delta",
                "target_account_id": str(victim_bank.id),
            },
        )
        assert non_zero_val_resp.status_code == 400, non_zero_val_resp.text

        baseline_snap = await attacker.post(
            "/pricing/manual-valuations",
            json={
                "component_type": "property_value",
                "as_of_date": datetime.now(UTC).date().isoformat(),
                "value": "50000.00",
                "currency": "SGD",
                "source": "Attacker zero-delta base",
            },
        )
        assert baseline_snap.status_code == 201, baseline_snap.text
        baseline_id = UUID(baseline_snap.json()["id"])
        zero_delta_val_resp = await attacker.post(
            "/pricing/manual-valuations",
            json={
                "component_type": "property_value",
                "as_of_date": datetime.now(UTC).date().isoformat(),
                "value": "50000.00",
                "currency": "SGD",
                "source": "Attacker zero-delta base",
                "target_account_id": str(victim_bank.id),
            },
        )
        assert zero_delta_val_resp.status_code == 400, zero_delta_val_resp.text

        # 4. POST /pricing/price-overrides referencing an asset only the victim owns
        ovr_resp = await attacker.post(
            "/pricing/price-overrides",
            json={
                "updates": [
                    {
                        "asset_identifier": "AAPL",
                        "price_date": "2026-02-01",
                        "price": "199.99",
                        "currency": "SGD",
                    }
                ]
            },
        )
        assert ovr_resp.status_code == 200
        ovr_body = ovr_resp.json()
        assert ovr_body["results"][0]["success"] is False
        assert "not found for user" in ovr_body["results"][0]["message"].lower()

        # 5. Foreign counter_account_id on attacker's own unmatched transaction disposition
        disp_resp = await attacker.post(
            f"/reconciliation/unmatched/{attacker_txn.id}/reviewed-dispositions",
            json={
                "intent": EconomicIntent.EXPENSE.value,
                "counter_account_id": str(victim_expense.id),
                "rationale": "Foreign counter account",
            },
        )
        assert disp_resp.status_code in {400, 404}

    db.expire_all()
    msg_count = await db.scalar(select(func.count(ChatMessage.id)).where(ChatMessage.session_id == victim_session_id))
    assert msg_count == 1
    assert (
        await db.scalar(select(func.count(ManualValuationSnapshot.id)).where(ManualValuationSnapshot.id != baseline_id))
        == 0
    )
    assert await db.scalar(select(func.count(MarketDataOverride.id))) == 0
    assert await db.scalar(select(func.count(JournalEntry.id)).where(JournalEntry.memo == "Foreign line")) == 0
