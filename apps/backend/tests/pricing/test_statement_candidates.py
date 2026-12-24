"""The statement source of ``resolve()`` returns a user's own rows only."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from src.pricing import (
    Authority,
    ObservationSource,
    PriceableSubject,
    ResolutionPolicy,
    SqlObservationRepository,
    resolve,
)
from src.pricing.orm.statement_observation import StatementPriceObservation

pytestmark = pytest.mark.asyncio


async def test_statement_candidates_are_resolvable_and_scoped_to_their_user(db, test_user):
    db.add(
        StatementPriceObservation(
            user_id=test_user.id,
            subject_kind="security",
            subject_key="AAPL",
            value=Decimal("185.50"),
            currency="USD",
            as_of=date(2026, 6, 1),
            observed_at=datetime.now(UTC),
            source_observation_id=uuid4(),
        )
    )
    await db.commit()

    subject = PriceableSubject.security("AAPL")
    repo = SqlObservationRepository(db)
    candidates = await repo.candidates(subject, date(2026, 6, 30), user_id=test_user.id)
    resolved = resolve(subject, date(2026, 6, 30), ResolutionPolicy(), candidates)

    assert (
        (resolved.source, resolved.authority, resolved.value, resolved.currency),
        await repo.candidates(subject, date(2026, 6, 30), user_id=uuid4()),
        await repo.candidates(subject, date(2026, 6, 30), user_id=None),
    ) == ((ObservationSource.STATEMENT, Authority.STATEMENT, Decimal("185.50"), "USD"), [], [])
