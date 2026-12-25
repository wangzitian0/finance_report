from datetime import date
from decimal import Decimal
from uuid import uuid4

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.extraction import BankStatementStatus, DocumentStatus, DocumentType, TransactionDirection
from src.extraction.data.relational_lineage import (
    failure_status,
    should_resolve_entity_lineage,
)
from src.extraction.extension.deduplication import DeduplicationService
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.layer2 import AtomicTransaction, AtomicTransactionSourceDocument
from src.extraction.orm.statement_summary import StatementSummary
from src.identity.extension.sql import User
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.schemas.evidence import (
    EvidenceLineageBlocker,
    LedgerLineProperties,
    MaterializationEdgeProperties,
    build_edge_properties,
    build_node_properties,
)
from tests.factories import UserFactory


async def test_lineage_api_resolves_owned_anchor_and_both_directions(
    client: AsyncClient, db: AsyncSession, test_user: User
):
    bank = Account(user_id=test_user.id, name="Lineage Bank", type=AccountType.ASSET, currency="SGD")
    income = Account(user_id=test_user.id, name="Lineage Income", type=AccountType.INCOME, currency="SGD")
    db.add_all([bank, income])
    await db.flush()
    document = UploadedDocument(
        user_id=test_user.id,
        file_path="s3://lineage/may.csv",
        file_hash=f"lineage-may-{uuid4().hex}",
        original_filename="may.csv",
        document_type=DocumentType.BANK_STATEMENT,
        status=DocumentStatus.COMPLETED,
    )
    db.add(document)
    await db.flush()
    txn_date = date(2026, 5, 1)
    amount = Decimal("150.00")
    atomic = AtomicTransaction(
        user_id=test_user.id,
        txn_date=txn_date,
        amount=amount,
        direction=TransactionDirection.IN,
        description="Lineage Salary",
        reference="LIN-1",
        currency="SGD",
        dedup_hash=DeduplicationService.calculate_transaction_hash(
            test_user.id, txn_date, amount, TransactionDirection.IN, "Lineage Salary", "LIN-1"
        ),
        source_documents=[{"doc_id": str(document.id), "doc_type": DocumentType.BANK_STATEMENT.value}],
    )
    db.add(atomic)
    await db.flush()
    db.add(
        AtomicTransactionSourceDocument(
            atomic_txn_id=atomic.id,
            uploaded_document_id=document.id,
            doc_type=DocumentType.BANK_STATEMENT.value,
            ordinal=0,
        )
    )
    entry = JournalEntry(
        user_id=test_user.id,
        entry_date=txn_date,
        memo="Lineage Posted Salary",
        source_type=JournalEntrySourceType.AUTO_PARSED,
        source_id=atomic.id,
        status=JournalEntryStatus.POSTED,
    )
    db.add(entry)
    await db.flush()
    line = JournalLine(
        journal_entry_id=entry.id, account_id=income.id, direction=Direction.CREDIT, amount=amount, currency="SGD"
    )
    db.add_all(
        [
            JournalLine(
                journal_entry_id=entry.id, account_id=bank.id, direction=Direction.DEBIT, amount=amount, currency="SGD"
            ),
            line,
        ]
    )
    await db.flush()
    source_id, atomic_id, entry_id, line_id = document.id, atomic.id, entry.id, line.id
    await db.commit()
    response = await client.get(
        "/statements/evidence-lineage",
        params={
            "entity_type": "journal_line",
            "entity_id": str(line_id),
            "node_kind": "ledger_line",
            "direction": "both",
            "max_depth": "5",
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["anchor"]["entity_type"] == "journal_line"
    assert payload["anchor"]["node_kind"] == "ledger_line"
    assert payload["max_depth"] == 5
    assert payload["blockers"] == []
    node_keys = {(node["node_kind"], node["entity_type"], node["entity_id"]) for node in payload["nodes"]}
    assert ("source_document", "uploaded_document", str(source_id)) in node_keys
    assert ("atomic_fact", "atomic_transaction", str(atomic_id)) in node_keys
    assert ("ledger_entry", "journal_entry", str(entry_id)) in node_keys
    assert ("ledger_line", "journal_line", str(line_id)) in node_keys
    edge_keys = {(edge["relation"], edge["direction"], edge["depth"]) for edge in payload["edges"]}
    assert ("deduped_into", "upstream", 3) in edge_keys
    assert ("posted_as", "upstream", 2) in edge_keys
    assert ("contains", "upstream", 1) in edge_keys
    source_response = await client.get(
        "/statements/evidence-lineage",
        params={
            "entity_type": "uploaded_document",
            "entity_id": str(source_id),
            "node_kind": "source_document",
            "direction": "downstream",
            "max_depth": "5",
        },
    )
    assert source_response.status_code == 200
    source_payload = source_response.json()
    source_downstream_nodes = {
        (node["node_kind"], node["entity_type"], node["entity_id"]) for node in source_payload["nodes"]
    }
    assert ("ledger_line", "journal_line", str(line_id)) in source_downstream_nodes
    assert ("contains", "downstream", 3) in {
        (edge["relation"], edge["direction"], edge["depth"]) for edge in source_payload["edges"]
    }


async def test_source_document_names_the_statement_of_the_account_and_never_a_retired_one(
    client: AsyncClient, db: AsyncSession, test_user: User
):
    """One file, two accounts, a statement each: the link leads to the statement of the line's account."""
    accounts = [
        Account(user_id=test_user.id, name=f"Combined {currency}", type=AccountType.ASSET, currency=currency)
        for currency in ("SGD", "USD")
    ]
    income = Account(user_id=test_user.id, name="Combined Income", type=AccountType.INCOME, currency="USD")
    db.add_all([*accounts, income])
    document = UploadedDocument(
        user_id=test_user.id,
        file_path="s3://lineage/combined.pdf",
        file_hash=uuid4().hex,
        original_filename="combined.pdf",
        document_type=DocumentType.BANK_STATEMENT,
        status=DocumentStatus.COMPLETED,
    )
    db.add(document)
    await db.flush()
    statements = [
        StatementSummary(
            user_id=test_user.id,
            uploaded_document_id=document.id,
            file_hash=document.file_hash,
            sub_account_key=account.currency,
            account_id=account.id,
            status=BankStatementStatus.PARSED,
        )
        for account in accounts
    ]
    db.add_all(statements)
    atomic = AtomicTransaction(
        user_id=test_user.id,
        txn_date=date(2026, 5, 1),
        amount=Decimal("80.00"),
        direction=TransactionDirection.IN,
        description="Combined dividend",
        currency="USD",
        dedup_hash=uuid4().hex,
        source_documents=[{"doc_id": str(document.id), "doc_type": DocumentType.BANK_STATEMENT.value}],
    )
    db.add(atomic)
    await db.flush()
    entry = JournalEntry(
        user_id=test_user.id,
        entry_date=date(2026, 5, 1),
        memo="Combined dividend",
        source_type=JournalEntrySourceType.AUTO_PARSED,
        source_id=atomic.id,
        status=JournalEntryStatus.POSTED,
    )
    db.add(entry)
    await db.flush()
    lines = [
        JournalLine(
            journal_entry_id=entry.id,
            account_id=account.id,
            direction=direction,
            amount=Decimal("80.00"),
            currency="USD",
            fx_rate=Decimal("1.35"),
        )
        for account, direction in ((accounts[1], Direction.DEBIT), (income, Direction.CREDIT))
    ]
    db.add_all(lines)
    await db.commit()
    of_sgd, of_usd = str(statements[0].id), str(statements[1].id)
    url = f"/statements/evidence-lineage?entity_type=journal_line&entity_id={lines[0].id}&direction=upstream"

    async def named() -> str | None:
        response = await client.get(url)
        assert response.status_code == 200, response.text
        [source] = [node for node in response.json()["nodes"] if node["node_kind"] == "source_document"]
        return source["properties"].get("statement_id")

    assert await named() == of_usd
    statements[1].status = BankStatementStatus.RETIRED
    await db.commit()
    assert await named() == of_sgd
    statements[0].status = BankStatementStatus.RETIRED
    await db.commit()
    assert await named() is None


async def test_lineage_api_returns_blocker_for_missing_or_cross_user_anchor(
    client: AsyncClient, db: AsyncSession, test_user: User
):
    other_user_id = (await UserFactory.create_async(db)).id
    other_doc = UploadedDocument(
        user_id=other_user_id,
        file_path="s3://lineage/other.csv",
        file_hash=f"lineage-other-{uuid4().hex}",
        original_filename="other.csv",
        document_type=DocumentType.BANK_STATEMENT,
        status=DocumentStatus.COMPLETED,
    )
    db.add(other_doc)
    await db.flush()
    other_entity_id = other_doc.id
    await db.commit()
    response = await client.get(
        "/statements/evidence-lineage",
        params={"entity_type": "uploaded_document", "entity_id": str(other_entity_id), "direction": "downstream"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["anchor"] is None
    assert payload["nodes"] == []
    assert payload["edges"] == []
    assert payload["blockers"] == [
        {"code": "graph_node_missing", "message": "No owned Evidence Graph node exists for this entity identity."}
    ]


async def test_lineage_api_lazily_materializes_historical_journal_line(
    client: AsyncClient, db: AsyncSession, test_user: User
):
    bank = Account(user_id=test_user.id, name="Lazy API Bank", type=AccountType.ASSET, currency="SGD")
    income = Account(user_id=test_user.id, name="Lazy API Income", type=AccountType.INCOME, currency="SGD")
    db.add_all([bank, income])
    await db.flush()
    document = UploadedDocument(
        user_id=test_user.id,
        file_path="s3://lazy/api.csv",
        file_hash=f"lazy-api-{uuid4().hex}",
        original_filename="lazy-api.csv",
        document_type=DocumentType.BANK_STATEMENT,
        status=DocumentStatus.COMPLETED,
    )
    db.add(document)
    await db.flush()
    txn_date = date(2026, 5, 2)
    amount = Decimal("77.00")
    description = "Lazy API income"
    reference = "API-1"
    atomic_id = uuid4()
    atomic = AtomicTransaction(
        id=atomic_id,
        user_id=test_user.id,
        txn_date=txn_date,
        amount=amount,
        direction=TransactionDirection.IN,
        description=description,
        reference=reference,
        currency="SGD",
        dedup_hash=DeduplicationService.calculate_transaction_hash(
            test_user.id, txn_date, amount, TransactionDirection.IN, description, reference
        ),
        source_documents=[{"doc_id": str(document.id), "doc_type": DocumentType.BANK_STATEMENT.value}],
    )
    entry = JournalEntry(
        user_id=test_user.id,
        entry_date=txn_date,
        memo="Lazy API posted income",
        source_type=JournalEntrySourceType.USER_CONFIRMED,
        source_id=atomic_id,
        status=JournalEntryStatus.POSTED,
    )
    db.add_all([atomic, entry])
    await db.flush()
    debit_line = JournalLine(
        journal_entry_id=entry.id, account_id=bank.id, direction=Direction.DEBIT, amount=amount, currency="SGD"
    )
    line = JournalLine(
        journal_entry_id=entry.id, account_id=income.id, direction=Direction.CREDIT, amount=amount, currency="SGD"
    )
    db.add_all([debit_line, line])
    await db.commit()
    first = await client.get(
        "/statements/evidence-lineage",
        params={
            "entity_type": "journal_line",
            "entity_id": str(line.id),
            "node_kind": "ledger_line",
            "direction": "upstream",
            "max_depth": "5",
        },
    )
    assert first.status_code == 200
    payload = first.json()
    assert payload["blockers"] == []
    node_keys = {(node["node_kind"], node["entity_type"], node["entity_id"]) for node in payload["nodes"]}
    assert ("source_document", "uploaded_document", str(document.id)) in node_keys
    assert ("atomic_fact", "atomic_transaction", str(atomic.id)) in node_keys
    assert ("ledger_entry", "journal_entry", str(entry.id)) in node_keys
    assert ("ledger_line", "journal_line", str(line.id)) in node_keys
    assert {edge["relation"] for edge in payload["edges"]} >= {"deduped_into", "posted_as", "contains"}
    second = await client.get(
        "/statements/evidence-lineage",
        params={
            "entity_type": "journal_line",
            "entity_id": str(line.id),
            "node_kind": "ledger_line",
            "direction": "upstream",
            "max_depth": "5",
        },
    )
    assert second.status_code == 200
    assert {(n["node_kind"], n["entity_type"], n["entity_id"]) for n in second.json()["nodes"]} == node_keys


def test_lazy_materialization_requires_supported_entity_type_and_matching_node_kind() -> None:
    assert should_resolve_entity_lineage(entity_type="journal_line", node_kind="ledger_line") is True
    assert should_resolve_entity_lineage(entity_type="journal_line", node_kind=None) is True
    assert should_resolve_entity_lineage(entity_type="future_table", node_kind="ledger_line") is False
    assert should_resolve_entity_lineage(entity_type="journal_line", node_kind="source_document") is False


def test_node_properties_are_typed_and_round_trip() -> None:
    raw = {
        "journal_entry_id": str(uuid4()),
        "account_id": str(uuid4()),
        "direction": "DEBIT",
        "amount": "123.45",
        "currency": "SGD",
    }
    typed = build_node_properties("ledger_line", raw)
    assert isinstance(typed, LedgerLineProperties)
    assert typed.amount == "123.45"
    assert isinstance(typed.amount, str)
    assert typed.model_dump() == raw
    _m1_legacy_row = {"original_filename": "may.csv", "legacy_key": "kept"}
    _m1_partial = build_node_properties("source_document", _m1_legacy_row)
    assert _m1_partial.model_dump() == _m1_legacy_row
    assert _m1_partial.model_dump(exclude_unset=True) == _m1_legacy_row
    assert "document_type" not in _m1_partial.model_dump()
    assert "file_hash" not in _m1_partial.model_dump()
    assert build_node_properties("future_kind", {"anything": "ok"}).model_dump() == {"anything": "ok"}
    _m2_typed = build_edge_properties({"adapter": "lazy_materialization", "dedup_hash": "abc"})
    assert isinstance(_m2_typed, MaterializationEdgeProperties)
    assert _m2_typed.adapter == "lazy_materialization"
    assert _m2_typed.dedup_hash == "abc"


def test_failure_status_distinguishes_genuine_failure_from_empty() -> None:
    assert failure_status([]) is None
    assert failure_status([EvidenceLineageBlocker(code="graph_node_missing", message="x")]) is None
    assert failure_status([EvidenceLineageBlocker(code="entity_missing", message="x")]) is None
    assert failure_status([EvidenceLineageBlocker(code="cross_user_lineage_blocked", message="x")]) == 409
    assert failure_status([EvidenceLineageBlocker(code="unsupported_provenance", message="x")]) == 422
    assert failure_status([EvidenceLineageBlocker(code="materialization_write_cap_reached", message="x")]) == 503
    assert (
        failure_status(
            [
                EvidenceLineageBlocker(code="cross_user_lineage_blocked", message="x"),
                EvidenceLineageBlocker(code="materialization_write_cap_reached", message="y"),
            ]
        )
        == 503
    )


async def test_lineage_api_returns_non_200_on_materialization_failure(
    client: AsyncClient, db: AsyncSession, test_user: User
):
    other_user = await UserFactory.create_async(db)
    bank = Account(user_id=other_user.id, name="Other Bank", type=AccountType.ASSET, currency="SGD")
    income = Account(user_id=other_user.id, name="Other Income", type=AccountType.INCOME, currency="SGD")
    db.add_all([bank, income])
    await db.flush()
    entry = JournalEntry(
        user_id=other_user.id,
        entry_date=date(2026, 5, 3),
        memo="Cross-user entry",
        source_type=JournalEntrySourceType.MANUAL,
        status=JournalEntryStatus.POSTED,
    )
    db.add(entry)
    await db.flush()
    line = JournalLine(
        journal_entry_id=entry.id,
        account_id=bank.id,
        direction=Direction.DEBIT,
        amount=Decimal("10.00"),
        currency="SGD",
    )
    other_line = JournalLine(
        journal_entry_id=entry.id,
        account_id=income.id,
        direction=Direction.CREDIT,
        amount=Decimal("10.00"),
        currency="SGD",
    )
    db.add_all([line, other_line])
    await db.commit()
    response = await client.get(
        "/statements/evidence-lineage",
        params={
            "entity_type": "journal_line",
            "entity_id": str(line.id),
            "node_kind": "ledger_line",
            "direction": "upstream",
        },
    )
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["error"] == "evidence_materialization_failed"
    assert any((blocker["code"] == "cross_user_lineage_blocked" for blocker in detail["blockers"]))


async def test_lineage_api_keeps_200_for_empty_graph(client: AsyncClient, db: AsyncSession, test_user: User):
    response = await client.get(
        "/statements/evidence-lineage",
        params={"entity_type": "uploaded_document", "entity_id": str(uuid4()), "direction": "downstream"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["anchor"] is None
    assert payload["blockers"] == [
        {"code": "graph_node_missing", "message": "No owned Evidence Graph node exists for this entity identity."}
    ]
