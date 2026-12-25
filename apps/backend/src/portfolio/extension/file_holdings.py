"""Make the holdings of a user follow from the approved broker files."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import text_digest
from src.extraction import (
    AssetType,
    BankStatementStatus,
    BrokerFile,
    broker_of,
    list_broker_files,
    replace_file_positions,
)
from src.portfolio.base.listed_holdings import HoldingsList, ListedHolding, held_by_date
from src.portfolio.extension.positions import PositionService, cleanup_positions_after_snapshot_release

_DECIDED = (BankStatementStatus.APPROVED, BankStatementStatus.REJECTED, BankStatementStatus.RETIRED)


def _listed(file: BrokerFile) -> HoldingsList:
    return HoldingsList(
        broker=broker_of(file.institution),
        account=file.account_id,
        on=file.on,
        uploaded_at=file.uploaded_at,
        document_id=max(file.ids),
        holdings=tuple(
            ListedHolding(
                asset=item["symbol"],
                quantity=Decimal(item["quantity"]),
                market_value=Decimal(item["market_value"]),
                currency=item["currency"],
                asset_type=item.get("asset_type"),
                sector=item.get("sector"),
                geography=item.get("geography"),
                cost_basis=Decimal(item["cost_basis"]) if item.get("cost_basis") else None,
                unit_cost=Decimal(item["unit_cost"]) if item.get("unit_cost") else None,
            )
            for item in file.positions
        ),
    )


async def rebuild_holdings(
    db: AsyncSession, user_id: UUID, settle: Callable[[AsyncSession, UUID], Awaitable[None]]
) -> dict[str, UUID]:
    """Snapshots and positions of the user, from all approved broker files. The caller commits.

    ``settle`` says which own account each file is of. Banks and brokers take the same answer. Returns the
    securities account of each broker.
    """
    if not await list_broker_files(db, user_id):
        return {}
    await settle(db, user_id)
    files = await list_broker_files(db, user_id)
    lists = [
        _listed(f) for f in files if f.status is BankStatementStatus.APPROVED and f.account_id and f.on and f.positions
    ]
    wanted = {
        text_digest("|".join([str(user_id), of.on.isoformat(), of.holding.asset, of.broker])): {
            "snapshot_date": of.on,
            "asset_identifier": of.holding.asset,
            "broker": of.broker,
            "quantity": of.holding.quantity,
            "market_value": of.holding.market_value,
            "cost_basis": of.holding.cost_basis,
            "unit_cost": of.holding.unit_cost,
            "currency": of.holding.currency,
            "asset_type": AssetType(of.holding.asset_type) if of.holding.asset_type else None,
            "sector": of.holding.sector,
            "geography": of.holding.geography,
            "source_documents": {
                "documents": [
                    {"doc_id": doc_id, "doc_type": "brokerage_statement", "broker": of.broker}
                    for doc_id in of.document_ids
                ]
            },
        }
        for of in held_by_date(lists)
    }
    # A file that waits for a person keeps what the old import button made of it.
    waiting = {value for f in files if f.status not in _DECIDED for value in f.ids}
    gone = await replace_file_positions(db, user_id, wanted, keep=waiting)
    reconciled = await PositionService().reconcile_positions(db, user_id)
    if gone:
        await cleanup_positions_after_snapshot_release(db, user_id=user_id, affected_assets=gone)
        await db.flush()
    return reconciled.broker_account_ids
