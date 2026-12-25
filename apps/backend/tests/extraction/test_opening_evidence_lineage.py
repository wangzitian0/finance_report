from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from src.extraction import DocumentSource
from src.ledger import (
    initialize_opening_positions,
)
from src.request_context import RequestContext
from src.routers.statements import get_evidence_lineage
from tests.extraction._statement_run_helpers import (
    integrity_parse as _parse,
    integrity_payload as _payload,
    integrity_source as _source,
    integrity_store_result as _store_result,
    make_account,
)


async def _lineage(db, user_id, entity_type, entity_id):
    return await get_evidence_lineage(
        RequestContext(db, user_id),
        entity_type=entity_type,
        entity_id=entity_id,
        node_kind=None,
        direction="upstream",
        max_depth=6,
    )


async def test_manual_opening_has_no_fabricated_pdf(db, test_user):
    account = await make_account(db, test_user.id, name="Manual Opening Bank")
    entry = await initialize_opening_positions(
        db,
        test_user.id,
        entry_date=date(2026, 1, 1),
        balances={account.id: Decimal("100")},
        currency="SGD",
        base_currency="SGD",
    )
    response = await _lineage(db, test_user.id, "journal_entry", entry.id)
    document, statement = await _source(db, test_user.id, account=account)
    source = DocumentSource.resolve(
        path=Path(document.file_path), content=b"synthetic", content_hash=document.file_hash
    )
    first = await _parse(_payload(), db=db, user_id=test_user.id, account_id=account.id, source=source)
    await _store_result(db, statement, first)
    second = await _parse(
        _payload(institution="Synthetic corrected header"),
        db=db,
        user_id=test_user.id,
        account_id=account.id,
        source=source,
    )
    assert (
        response.anchor is not None
        and not any(n.entity_type == "uploaded_document" for n in response.nodes)
        and second.result_id != first.result_id
    )
    assert not any(
        n.entity_type == "uploaded_document"
        for n in (await _lineage(db, test_user.id, "journal_entry", entry.id)).nodes
    )
