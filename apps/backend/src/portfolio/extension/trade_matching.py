"""Portfolio-owned trade & asset matching queries."""

from __future__ import annotations

from collections.abc import Collection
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


__all__ = [
    "known_user_asset_identifiers",
]
