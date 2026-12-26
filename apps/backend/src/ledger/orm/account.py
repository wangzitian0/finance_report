"""Account model for double-entry bookkeeping."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import Boolean, CheckConstraint, Enum, ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.database import Base
from src.ledger.base.nature import ACCOUNT_TYPE_BY_NATURE, AccountNature
from src.ledger.base.vocabulary import AccountType
from src.platform.orm.base import TimestampMixin, UserOwnedMixin, UUIDMixin

if TYPE_CHECKING:
    from src.ledger.orm.journal import JournalLine

_NATURE_ENUM = Enum(AccountNature, name="account_nature_enum", values_callable=lambda obj: [e.value for e in obj])


def _nature_fits_type(column: str) -> CheckConstraint:
    """The database refuses a nature of another account type. ``NULL`` means that nobody has classified the account."""
    by_type = " OR ".join(
        f"(type = '{account_type.name}' AND {column} IN ("
        + ", ".join(f"'{nature.value}'" for nature, owner in ACCOUNT_TYPE_BY_NATURE.items() if owner is account_type)
        + "))"
        for account_type in AccountType
    )
    return CheckConstraint(f"{column} IS NULL OR {by_type}", name=f"ck_accounts_{column}_matches_type")


class Account(Base, UUIDMixin, UserOwnedMixin, TimestampMixin):
    """
    Account represents a ledger account in the chart of accounts.

    Follows the accounting equation:
    Assets = Liabilities + Equity + (Income - Expenses)
    """

    __tablename__ = "accounts"
    __table_args__ = (_nature_fits_type("nature"), _nature_fits_type("suggested_nature"))

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    type: Mapped[AccountType] = mapped_column(Enum(AccountType, name="account_type_enum"), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="SGD")
    parent_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("accounts.id"), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_system: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    description: Mapped[str | None] = mapped_column(String(500), nullable=True)
    nature: Mapped[AccountNature | None] = mapped_column(_NATURE_ENUM, nullable=True)
    """What the account holds, confirmed by a person or by the code that owns the account."""
    suggested_nature: Mapped[AccountNature | None] = mapped_column(_NATURE_ENUM, nullable=True)
    """The program's guess. The reports use it while ``nature`` is empty."""

    journal_lines: Mapped[list[JournalLine]] = relationship("JournalLine", back_populates="account")
    parent: Mapped[Account | None] = relationship("Account", remote_side="Account.id", back_populates="children")
    children: Mapped[list[Account]] = relationship("Account", back_populates="parent")

    def __repr__(self) -> str:
        return f"<Account {self.name} ({self.type.value})>"
