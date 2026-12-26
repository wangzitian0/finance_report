"""The valuations that a report package lists as its inputs, read from their own tables."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.pricing.base.contribution import MarketValuationSelection, ResolvedValuationContribution
from src.pricing.base.errors import NoObservationError
from src.pricing.base.observation import ObservationSource
from src.pricing.base.policy import ResolutionPolicy
from src.pricing.base.subject import PriceableSubject
from src.pricing.extension.repository import SqlObservationRepository
from src.pricing.extension.resolve import resolve
from src.pricing.orm.manual_valuation import ManualValuationSnapshot


async def list_manual_valuation_contributions(
    db: AsyncSession, *, user_id: UUID, as_of: date
) -> tuple[ResolvedValuationContribution, ...]:
    """The latest typed value of each thing that ``as_of`` or an earlier date states."""
    rows = await db.scalars(
        select(ManualValuationSnapshot)
        .where(
            ManualValuationSnapshot.user_id == user_id,
            ManualValuationSnapshot.as_of_date <= as_of,
            ManualValuationSnapshot.superseded_by_id.is_(None),
        )
        .order_by(
            ManualValuationSnapshot.component_type,
            ManualValuationSnapshot.source,
            ManualValuationSnapshot.as_of_date.desc(),
            ManualValuationSnapshot.created_at.desc(),
        )
    )
    latest: dict[tuple[str, str], ManualValuationSnapshot] = {}
    for row in rows:
        latest.setdefault((row.component_type.value, row.source), row)
    return tuple(
        ResolvedValuationContribution(
            subject=PriceableSubject.component(row.component_type.value),
            observation_id=row.id,
            value=row.value,
            currency=row.currency,
            source=ObservationSource.MANUAL,
            component_type=row.component_type.value,
            valuation_basis=row.valuation_basis.value if row.valuation_basis else None,
            liquidity_class=row.liquidity_class.value,
        )
        for row in latest.values()
    )


async def selected_market_valuation_contribution(
    db: AsyncSession, *, user_id: UUID, selection: MarketValuationSelection
) -> ResolvedValuationContribution:
    """The price that a schedule showed for a security. It counts only when it is a price of the report date."""
    candidates = await SqlObservationRepository(db).candidates(
        selection.subject, selection.requested_as_of, user_id=user_id
    )
    try:
        price = resolve(selection.subject, selection.requested_as_of, ResolutionPolicy(max_age_days=0), candidates)
    except NoObservationError:
        return ResolvedValuationContribution(subject=selection.subject, reason_code="no_eligible_observation")
    if price.id != selection.observation_id:
        return ResolvedValuationContribution(subject=selection.subject, reason_code="selected_observation_mismatch")
    return ResolvedValuationContribution(
        subject=price.subject, observation_id=price.id, value=price.value, currency=price.currency, source=price.source
    )
