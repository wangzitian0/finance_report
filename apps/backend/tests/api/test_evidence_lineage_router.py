from datetime import date
from decimal import Decimal
from uuid import uuid4
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from src.audit import JournalEntrySourceType
from src.extraction import DocumentStatus, DocumentType, TransactionDirection
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.data.relational_lineage import (
    failure_status,
    should_resolve_entity_lineage,
)
from src.extraction.extension.deduplication import DeduplicationService
from src.extraction.orm.layer2 import AtomicTransaction, AtomicTransactionSourceDocument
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
