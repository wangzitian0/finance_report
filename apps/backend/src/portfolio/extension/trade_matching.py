"""Portfolio-owned trade & asset matching queries."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.portfolio.orm.portfolio import ManagedPosition


async def known_user_asset_identifiers(
    db: AsyncSession,
    user_id: UUID,
    requested_assets: Collection[str],
) -> set[str]:
    """Return the subset of ``requested_assets`` present in the user's managed positions."""
    if not requested_assets:
        return set()
    rows = await db.scalars(
        select(ManagedPosition.asset_identifier).where(
            ManagedPosition.user_id == user_id,
            ManagedPosition.asset_identifier.in_(requested_assets),
        )
    )
    return set(rows.all())


async def import_payload_brokerage_positions(
    db: AsyncSession,
    *,
    user_id: UUID,
    payload: dict[str, Any],
    filename: str | None,
    source_document_id: str | None,
    import_service: Any,
) -> dict[str, Any]:
    """Import brokerage positions from a raw payload and flush within caller transaction."""
    result = await import_service.import_positions(
        db,
        user_id=user_id,
        payload=payload,
        filename=filename,
        source_document_id=source_document_id,
    )
    await db.flush()
    return dict(result.__dict__)


__all__ = [
    "import_payload_brokerage_positions",
    "known_user_asset_identifiers",
]
