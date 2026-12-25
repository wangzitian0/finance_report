"""The structured payload of a brokerage extraction result, as the parse pipeline reads it."""

from __future__ import annotations

from typing import Any

from src.extraction.base.result import StatementExtractionResult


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
