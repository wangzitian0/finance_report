from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from io import StringIO
from unittest.mock import AsyncMock
from uuid import UUID

import fitz
import pytest
import pytest_asyncio

pytestmark = pytest.mark.integration
from moto import mock_aws
from pydantic_ai import BinaryContent, ImageUrl
from sqlalchemy import select

from src.audit import JournalEntrySourceType
from src.audit.orm.trace_record import TraceRecordRow
from src.config import settings
from src.extraction import wait_for_parse_tasks
from src.extraction.orm.layer1 import UploadedDocument
from src.reconciliation.extension import transaction_classification
from src.reconciliation.extension.transaction_classification import CategoryProposal
from src.extraction.orm.layer2 import AtomicTransaction, AtomicTransactionSourceDocument
from src.extraction.orm.reviewed_statement_envelope import StatementExtractionResultRecord
from src.extraction.orm.source_row import SourceRow
from src.extraction.orm.statement_summary import StatementSummary
from src.identity import create_access_token
from src.ledger.orm.journal import JournalEntry
from src.runtime import StorageService
from tests._support.statement_fixtures import PdfCheckpoint, generated_bank_pdf, uploaded_pdf  # noqa: F401
from tests.factories import UserFactory


async def test_pdf_checkpoint_source_lineage_and_reports(uploaded_pdf: PdfCheckpoint, client, db):
    statement_id, user_id, content = uploaded_pdf.statement_id, uploaded_pdf.user_id, uploaded_pdf.content
    statement = await db.get(StatementSummary, statement_id)
    assert statement is not None
    document, sha = await db.get(UploadedDocument, statement.uploaded_document_id), hashlib.sha256(content).hexdigest()
    assert (
        document.user_id,
        document.file_hash,
        statement.file_hash,
        StorageService().get_object(document.file_path),
    ) == (user_id, sha, sha, content)
    assert statement.current_extraction_result_id is not None
    result = await db.get(StatementExtractionResultRecord, statement.current_extraction_result_id)
    assert result is not None
    all_records = (
        (
            await db.execute(
                select(StatementExtractionResultRecord).where(
                    StatementExtractionResultRecord.statement_id == statement_id
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(all_records) == 3
    rows = (
        (
            await db.execute(
                select(AtomicTransaction)
                .join(AtomicTransactionSourceDocument)
                .where(AtomicTransactionSourceDocument.uploaded_document_id == document.id)
            )
        )
        .scalars()
        .all()
    )
    lines_of_the_file = set(await db.scalars(select(SourceRow.id).where(SourceRow.statement_id == statement_id)))
    posted = (
        (
            await db.execute(
                select(JournalEntry).where(
                    JournalEntry.user_id == user_id, JournalEntry.source_id.in_(lines_of_the_file)
                )
            )
        )
        .scalars()
        .all()
    )
    assert (
        result.user_id,
        result.source_content_digest,
        result.payload["content_digest"],
        len(result.payload["transactions"]),
    ) == (user_id, sha, result.content_digest, 2)
    assert (
        {r.user_id for r in rows},
        {r.currency for r in rows},
        {(r.description, r.amount, r.direction.value) for r in rows},
    ) == ({user_id}, {"SGD"}, {("Salary", Decimal("500"), "IN"), ("Grocery purchase", Decimal("100"), "OUT")})
    assert (len(lines_of_the_file), sorted(e.source_id for e in posted)) == (2, sorted(lines_of_the_file))
    assert {e.source_type for e in posted} == {JournalEntrySourceType.BOOK}
    assert (
        await client.post("/statements", files={"file": ("renamed.pdf", content, "application/pdf")})
    ).status_code == 409
    assert [
        i.id
        for i in (await db.execute(select(UploadedDocument).where(UploadedDocument.user_id == user_id))).scalars().all()
    ] == [document.id]
    assert (trace := await db.get(TraceRecordRow, result.source_trace_record_id)) is not None and trace.scope_id == str(
        user_id
    )

    lineage = await client.get(
        "/reports/account-lineage",
        params={"account_id": str(statement.account_id), "as_of_date": "2026-01-31", "currency": "SGD"},
    )
    assert lineage.status_code == 200 and Decimal(lineage.json()["total"]) == Decimal("1400")
    reached = set()
    for line in lineage.json()["lines"]:
        assert (
            ev := await client.get(
                "/statements/evidence-lineage",
                params={"entity_type": "journal_line", "entity_id": line["journal_line_id"], "direction": "upstream"},
            )
        ).status_code == 200 and str(statement.uploaded_document_id) in {
            n["entity_id"] for n in ev.json()["nodes"] if n["entity_type"] == "uploaded_document"
        }
        if (journal := await db.get(JournalEntry, UUID(line["journal_entry_id"]))).source_id:
            reached.add(journal.source_id)
    # Both rows, and the statement itself for the balance that it prints before them.
    assert reached == lines_of_the_file | {statement_id}

    other = await UserFactory.create_async(db, email="other-checkpoint@example.invalid")
    await db.commit()
    headers = {"Authorization": "Bearer " + create_access_token(data={"sub": str(other.id)})}
    assert (
        await client.get("/reports/account-lineage", params={"account_id": str(statement.account_id)}, headers=headers)
    ).status_code == 404
    assert (
        f_src := await client.get(
            "/statements/evidence-lineage",
            params={"entity_type": "uploaded_document", "entity_id": str(statement.uploaded_document_id)},
            headers=headers,
        )
    ).status_code == 200 and (f_src.json()["anchor"], f_src.json()["nodes"]) == (None, [])

    query = {"as_of_date": "2026-01-31", "start_date": "2026-01-01", "end_date": "2026-01-31", "currency": "SGD"}
    bal, inc, cash = (
        await client.get("/reports/balance-sheet", params=query),
        await client.get("/reports/income-statement", params=query),
        await client.get("/reports/cash-flow", params=query),
    )
    assert bal.status_code == inc.status_code == cash.status_code == 200
    assert (
        Decimal(bal.json()["total_assets"]),
        Decimal(bal.json()["equation_delta"]),
        Decimal(inc.json()["total_income"]),
        Decimal(inc.json()["total_expenses"]),
        Decimal(inc.json()["net_income"]),
        Decimal(cash.json()["summary"]["beginning_cash"]),
        Decimal(cash.json()["summary"]["net_cash_flow"]),
        Decimal(cash.json()["summary"]["ending_cash"]),
    ) == (
        Decimal("1400"),
        Decimal("0"),
        Decimal("500"),
        Decimal("100"),
        Decimal("400"),
        Decimal("1000"),
        Decimal("400"),
        Decimal("1400"),
    )
    # Bank or card was a heuristic, so the statement's own account waits for its owner before the package is
    # trusted (#3508): the package names it, the account list shows the suggestion, and a confirmation clears it.
    [own] = [a for a in (await client.get("/accounts")).json()["items"] if a["id"] == str(statement.account_id)]
    assert (own["nature"], own["suggested_nature"]) == (None, "cash")
    blockers = (await client.get("/reports/package", params=query)).json()["readiness"]["blockers"]
    assert [(b["code"], b["count"], own["name"] in b["reason"]) for b in blockers] == [
        ("account_nature_unclassified", 1, True)
    ]
    confirmed = await client.put(f"/accounts/{own['id']}", json={"nature": own["suggested_nature"]})
    assert confirmed.status_code == 200, confirmed.text
    frozen = (await client.post("/reports/package/snapshots", json=query)).json()
    cats = {
        line["line_id"]: Decimal(line["amount"])
        for line in (
            *frozen["document"]["sections"]["income_statement"]["income"],
            *frozen["document"]["sections"]["income_statement"]["expenses"],
        )
    }
    assert (
        frozen["status"],
        frozen["document"]["readiness"]["state"],
        cats["income.salary"],
        cats["expenses.groceries"],
        cats["income.dividends_and_interest"],
        cats["expenses.investment_fees"],
    ) == ("trusted", "ready", Decimal("500"), Decimal("100"), 0, 0)
    sid = frozen["id"]
    reopened, exported, csv_export = (
        await client.get(f"/reports/package/snapshots/{sid}"),
        await client.get(f"/reports/package/snapshots/{sid}/exports", params={"format": "json"}),
        await client.get(f"/reports/package/snapshots/{sid}/exports", params={"format": "csv"}),
    )
    assert (
        reopened.status_code == exported.status_code == csv_export.status_code == 200
        and reopened.json()["document"] == exported.json()["document"] == frozen["document"]
    )
    csv_rows = list(csv.DictReader(StringIO(csv_export.text)))
    assert (
        csv_rows
        and frozen["document"]["input_manifest"]
        and all(
            d["decision_id"] in csv_rows[0]["input_decision_references"] for d in frozen["document"]["input_manifest"]
        )
    )
