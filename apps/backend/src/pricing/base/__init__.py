"""``pricing.base`` — the pure core: subject identity, the append-only observation, resolution.

No ORM, no network I/O, no crawler — importing this never touches a database.
The concrete storage adapter and the crawler/manual/FX
domain services (``extension/``, see ``common/pricing/readme.md``)
build against the ``ObservationRepository`` port declared here.
"""

from __future__ import annotations

from src.pricing.base.contribution import ResolvedValuationContribution, resolution_policy_identity
from src.pricing.base.errors import (
    InvalidObservationError,
    InvalidSubjectError,
    NoObservationError,
    PricingError,
)
from src.pricing.base.observation import (
    Authority,
    MarketDataOverrideFact,
    ObservationSource,
    PriceObservation,
    PriceSource,
    StockPriceFact,
    pricing_valuation_lineage_id,
)
from src.pricing.base.policy import ResolutionPolicy
from src.pricing.base.repository import ObservationRepository
from src.pricing.base.subject import PriceableSubject, SubjectKind

__all__ = [
    "Authority",
    "InvalidObservationError",
    "InvalidSubjectError",
    "MarketDataOverrideFact",
    "NoObservationError",
    "ObservationRepository",
    "ObservationSource",
    "PriceObservation",
    "PriceSource",
    "PriceableSubject",
    "PricingError",
    "ResolutionPolicy",
    "ResolvedValuationContribution",
    "StockPriceFact",
    "SubjectKind",
    "pricing_valuation_lineage_id",
    "resolution_policy_identity",
]
