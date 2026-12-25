"""The rows as they were read."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import DECIMAL, Boolean, Date, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base
from src.platform.orm.base import UserOwnedMixin, UUIDMixin


class SourceRow(Base, UUIDMixin, UserOwnedMixin):
    """One line of one file. A row is added and never changed. The same reading gives the same id."""

    __tablename__ = "source_rows"

    statement_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("statement_summaries.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # The reading that the row is from. A file that is read again has new rows, and the old ones stay.
    result_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("statement_extraction_results.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    on: Mapped[date] = mapped_column("row_date", Date, nullable=False)
    money_in: Mapped[bool] = mapped_column(Boolean, nullable=False)
    amount: Mapped[Decimal] = mapped_column(DECIMAL(18, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    balance_after: Mapped[Decimal | None] = mapped_column(DECIMAL(18, 2), nullable=True)


class RowPicture(Base):
    """What a picture in the file says of one row, kept beside the row: the row itself stays as it was read."""

    __tablename__ = "row_pictures"

    row_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("source_rows.id", ondelete="CASCADE"), primary_key=True
    )
    # Who the picture names on the other side: the payee of money out, the payer of money in.
    party: Mapped[str] = mapped_column(Text, nullable=False)
    memo: Mapped[str] = mapped_column(Text, nullable=False)
    page: Mapped[int] = mapped_column(Integer, nullable=False)
