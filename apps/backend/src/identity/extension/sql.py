"""SQLAlchemy-backed identity persistence (the only role that touches the ORM).

``User`` (the aggregate root) is the ORM table model; ``SqlUserRepository`` is
the async adapter implementing the ``UserRepository`` port against an
``AsyncSession``. The table definition is unchanged from the pre-migration
``src/models/user.py`` — same table name (``users``), columns, and the unique
case-insensitive email index (the aggregate's invariant) — so this is a pure
code move with no schema change.

The repository *port* lives in ``base/repository.py`` (the abstraction the pure
core depends on); this async adapter is the production implementation
(dependency inversion, mechanism B). The session/ORM never leaks above this line.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import Boolean, Index, String, func, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base
from src.platform.orm.base import TimestampMixin, UUIDMixin


class User(Base, UUIDMixin, TimestampMixin):
    """Application user — the identity aggregate root (authentication core).

    Invariant: ``email`` is unique case-insensitively, enforced by the
    ``func.lower(email)`` unique index ``uq_users_email_normalized`` (a duplicate
    in any case is unrepresentable at the DB level).
    """

    __tablename__ = "users"

    email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    __table_args__ = (
        Index(
            "uq_users_email_normalized",
            func.lower(email),
            unique=True,
            postgresql_where=text("is_deleted = false"),
            sqlite_where=text("is_deleted = 0"),
        ),
    )
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    ai_settings: Mapped[dict[str, bool]] = mapped_column(JSONB, nullable=False, default=dict)
    # The user's own base reporting currency. NULL means the operator default (#2539).
    base_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    # The reporting standard that the user chose (reporting owns the vocabulary). NULL means none (#3508).
    reporting_standard: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_deleted: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=text("false"), index=True
    )


class SqlUserRepository:
    """Async identity store backed by an :class:`AsyncSession` (the port adapter)."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def exists(self, user_id: UUID) -> bool:
        """True iff an active user row with ``user_id`` exists."""
        result = await self._db.execute(select(User.id).where(User.id == user_id, User.is_deleted.is_(False)))
        return result.scalar_one_or_none() is not None

    async def get_by_id(self, user_id: UUID) -> User | None:
        """Return the ``User`` matching ``user_id``, or None."""
        result = await self._db.execute(select(User).where(User.id == user_id))
        return result.scalar_one_or_none()

    async def get_by_normalized_email(self, normalized_email: str) -> User | None:
        """The active ``User`` whose normalized (lowercased) email matches, or None."""
        result = await self._db.execute(
            select(User).where(
                func.lower(User.email) == normalized_email,
                User.is_deleted.is_(False),
            )
        )
        return result.scalar_one_or_none()

    async def add(self, user: User) -> None:
        """Stage a new ``User`` for persistence; the caller owns the commit."""
        self._db.add(user)


async def get_user_ai_overrides(db: AsyncSession, user_id: UUID) -> dict[str, bool]:
    """Return the user's persisted ``ai_settings`` overrides while keeping the User row held."""
    user = await db.get(User, user_id)
    if user is not None:
        # The identity map holds rows weakly: without a strong reference every reader reloads the user row.
        db.info.setdefault("held_users", {})[user_id] = user
    return dict(user.ai_settings) if user is not None and isinstance(user.ai_settings, dict) else {}
