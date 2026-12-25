"""What the book keeps: which rows are one event, and what each payer is."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import Boolean, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base
from src.platform.orm.base import TimestampMixin, UserOwnedMixin, UUIDMixin


class Resolution(Base, UserOwnedMixin):
    """The event that a row is of. It is worked out from all rows, so it is replaced and never repaired."""

    __tablename__ = "resolutions"

    row_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("source_rows.id", ondelete="CASCADE"), primary_key=True
    )
    event_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    # The event on another own account that is the other side of this transfer.
    other_event_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)


class Judgement(Base, UUIDMixin, UserOwnedMixin, TimestampMixin):
    """What a payer is, or what one event is. The word of a person stays; the word of the model gives way to it."""

    __tablename__ = "judgements"
    __table_args__ = (UniqueConstraint("user_id", "subject", name="uq_judgements_user_subject"),)

    # "in PAYER", "out PAYER" or "event <id>".
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    by_person: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
