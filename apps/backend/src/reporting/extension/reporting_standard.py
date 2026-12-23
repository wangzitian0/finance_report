"""The one reporting standard of a user (#3508).

The package, the cash-flow statement, its drill-down and readiness all read it. A caller that names a standard,
such as an explicit ``framework_id`` of the package API, wins over the setting.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.identity import get_user_reporting_standard
from src.reporting.base.types import DEFAULT_REPORTING_STANDARD, PersonalReportingFrameworkId


async def get_effective_reporting_standard(db: AsyncSession, *, user_id: UUID) -> PersonalReportingFrameworkId:
    """Return the standard that the user chose, else the default."""
    stored = await get_user_reporting_standard(db, user_id=user_id)
    return PersonalReportingFrameworkId(stored) if stored else DEFAULT_REPORTING_STANDARD


__all__ = ["get_effective_reporting_standard"]
