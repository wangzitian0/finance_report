"""Pure package-facing valuation contribution language (#1915)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from src.pricing.base.observation import ObservationSource
from src.pricing.base.subject import PriceableSubject


@dataclass(frozen=True, slots=True)
class ResolvedValuationContribution:
    """One valuation that a report package lists. ``reason_code`` says why it has no price."""

    subject: PriceableSubject
    observation_id: UUID | None = None
    value: Decimal | None = None
    currency: str | None = None
    source: ObservationSource | None = None
    component_type: str | None = None
    valuation_basis: str | None = None
    liquidity_class: str | None = None
    reason_code: str | None = None

    @property
    def input_refs(self) -> tuple[str, ...]:
        if self.observation_id is None:
            return ()
        return (f"pricing_observation:{self.observation_id}",)


@dataclass(frozen=True, slots=True)
class MarketValuationSelection:
    """The exact market observation a report schedule rendered for one security."""

    subject: PriceableSubject
    observation_id: UUID
    requested_as_of: date
