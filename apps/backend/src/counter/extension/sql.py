"""The ``counter_tally`` table model.

No code reads or writes the table. Keep the model until a migration drops the
table: the schema contract compares ``Base.metadata`` with the database.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import String
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base


class CounterTally(Base):
    """One per-(user, key) tally row. Unique on (user_id, key)."""

    __tablename__ = "counter_tally"

    user_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, nullable=False)
    # ``index=True`` declares the single-column index the migration creates
    # (default name ``ix_counter_tally_key``).
    key: Mapped[str] = mapped_column(String(255), primary_key=True, nullable=False, index=True)
    count: Mapped[int] = mapped_column(nullable=False, server_default="0")
