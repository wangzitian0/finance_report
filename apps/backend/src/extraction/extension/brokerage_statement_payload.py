"""Brokerage-statement import payload assembly.

Pure domain helpers that build or recover the import payload consumed by
``BrokeragePositionImportService`` from a parsed brokerage statement, its
transactions, and persisted OCR extraction metadata, plus the not-ready-reason
message. Extracted from the statements router so the router stays a thin HTTP
layer; behavior unchanged.
"""

from __future__ import annotations

from typing import Any, cast

from src.extraction.base.result import StatementExtractionResult
from src.extraction.base.source_vocabulary import BankStatementStatus
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.layer2 import AtomicTransaction
from src.extraction.orm.statement_summary import StatementSummary


def reject_json_floats(value: object, path: str) -> None:
    """Reject JSON floats anywhere in an import payload (money wire policy).

    ``bool``/``int`` stay allowed (exact); a float anywhere in the brokerage
    payload would launder IEEE-754 precision into position quantities or
    market values via the importer's ``str(value)`` coercion (#1864 S1,
    AC-portfolio.brokerage-import.10). Iterative (explicit stack) so a deeply
    nested payload cannot trigger ``RecursionError``.
    """
    stack: list[tuple[object, str]] = [(value, path)]
    while stack:
        current, at = stack.pop()
        if isinstance(current, float):
            raise ValueError(f"{at}: JSON floats are not allowed; encode amounts as decimal strings")
        if isinstance(current, dict):
            stack.extend((item, f"{at}.{key}") for key, item in current.items())
        elif isinstance(current, list):
            stack.extend((item, f"{at}[{index}]") for index, item in enumerate(current))


def brokerage_payload_from_statement(
    statement: StatementSummary,
    transactions: list[AtomicTransaction],
) -> dict:
    """Build an import payload from a parsed brokerage statement."""
    events = []
    for txn in transactions:
        direction = txn.direction.value if hasattr(txn.direction, "value") else txn.direction
        signed_amount = txn.amount if direction == "IN" else -txn.amount
        events.append(
            {
                "date": txn.txn_date.isoformat(),
                "description": txn.description,
                "amount": str(signed_amount),
                "currency": txn.currency or statement.currency,
                "raw_text": txn.description,
            }
        )

    return {
        "institution": statement.institution,
        "statement": {
            "institution": statement.institution,
            "period_end": statement.period_end.isoformat() if statement.period_end else None,
            "currency": statement.currency,
        },
        "transactions": events,
        "events": events,
    }


def brokerage_payload_from_extraction_result(result: StatementExtractionResult) -> dict[str, Any]:
    """Build a structured brokerage import payload directly from a domain extraction result."""
    events = [
        {
            "date": item.transaction_date.isoformat(),
            "description": item.description,
            "amount": str(item.amount if item.direction == "IN" else -item.amount),
            "direction": item.direction,
            "currency": item.currency,
            "raw_text": item.description,
        }
        for item in result.transactions
    ]
    return {
        "source_type": result.source_type.value,
        "evidence_type": result.evidence_type.value,
        "institution": result.institution,
        "statement": {
            "institution": result.institution,
            "period_start": result.period_start.isoformat() if result.period_start is not None else None,
            "period_end": result.period_end.isoformat() if result.period_end is not None else None,
            "currency": result.statement_currency or (result.balances[0].currency if result.balances else None),
        },
        "balances": [
            {"currency": item.currency, "opening": str(item.opening), "closing": str(item.closing)}
            for item in result.balances
        ],
        "positions": [
            {
                "symbol": item.symbol,
                "quantity": str(item.quantity),
                "market_value": str(item.market_value),
                "currency": item.currency,
                "asset_type": item.asset_type,
                "sector": item.sector,
                "geography": item.geography,
                **({"cost_basis": str(item.cost_basis)} if item.cost_basis is not None else {}),
                **({"unit_cost": str(item.unit_cost)} if item.unit_cost is not None else {}),
            }
            for item in result.positions
        ],
        "transactions": events,
        "events": events,
    }


def _extract_brokerage_payload_from_metadata(metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return the structured extraction payload stored in Layer 1 metadata."""
    if not isinstance(metadata, dict):
        return None
    payload = metadata.get("statement_extraction_result")
    if not isinstance(payload, dict):
        return None
    return brokerage_payload_from_extraction_result(StatementExtractionResult.from_payload(payload))


def _enrich_brokerage_payload_from_statement(
    payload: dict[str, Any],
    statement: StatementSummary,
    transactions: list[AtomicTransaction] | None = None,
) -> dict[str, Any]:
    """Backfill statement metadata into a recovered extraction payload."""
    enriched = dict(payload)
    enriched.setdefault("institution", statement.institution)
    existing_statement_payload = enriched.get("statement")
    statement_payload = (
        dict(cast(dict[str, Any], existing_statement_payload)) if isinstance(existing_statement_payload, dict) else {}
    )
    statement_payload.setdefault("institution", statement.institution)
    statement_payload.setdefault("period_end", statement.period_end.isoformat() if statement.period_end else None)
    statement_payload.setdefault("currency", statement.currency)
    enriched["statement"] = statement_payload
    if transactions and not enriched.get("positions") and not (enriched.get("transactions") or enriched.get("events")):
        fallback_payload = brokerage_payload_from_statement(statement, transactions)
        enriched["transactions"] = fallback_payload["transactions"]
        enriched["events"] = fallback_payload["events"]
    return enriched


def brokerage_payload_from_persisted_extraction(
    *,
    statement: StatementSummary,
    uploaded_document: UploadedDocument | None = None,
    transactions: list[AtomicTransaction] | None = None,
    extraction_result: StatementExtractionResult | None = None,
) -> dict | None:
    """Load the persisted OCR extraction payload for statement-scoped imports."""
    _ = uploaded_document
    payload: dict | None = None
    if extraction_result is not None:
        payload = brokerage_payload_from_extraction_result(extraction_result)
    if payload is None:
        payload = _extract_brokerage_payload_from_metadata(statement.extraction_metadata)
    if payload is None:
        return None
    return _enrich_brokerage_payload_from_statement(payload, statement, transactions)


def brokerage_import_not_ready_reason(statement: StatementSummary, transaction_count: int) -> str:
    """Explain why a brokerage statement cannot be imported yet."""
    _ = transaction_count
    status_value = statement.status.value if hasattr(statement.status, "value") else str(statement.status)
    validation_error = statement.validation_error

    if status_value == BankStatementStatus.REJECTED.value:
        return f"Provider parsing failed before brokerage import: {validation_error or 'statement rejected'}"
    if status_value in {BankStatementStatus.UPLOADED.value, BankStatementStatus.PARSING.value}:
        return "Provider parsing has not completed; statement must be parsed before brokerage import"

    return f"Statement must be parsed before importing brokerage positions; current status={status_value}"


_brokerage_payload_from_statement = brokerage_payload_from_statement
_brokerage_payload_from_persisted_extraction = brokerage_payload_from_persisted_extraction
_brokerage_import_not_ready_reason = brokerage_import_not_ready_reason
