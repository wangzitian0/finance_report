"""The tables of the old path, as they are in the database. `old_books.py` reads them, and this file goes with it:
a migration drops the tables after production has converted.
"""

from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID

from sqlalchemy import (
    DDL,
    DECIMAL,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum as SQLEnum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base
from src.platform.orm.base import TimestampMixin, UserOwnedMixin, UUIDMixin


class ReconciliationStatus(str, Enum):
    AUTO_ACCEPTED = "auto_accepted"
    PENDING_REVIEW = "pending_review"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


class RuleType(str, Enum):
    KEYWORD_MATCH = "keyword_match"
    REGEX_MATCH = "regex_match"
    ML_MODEL = "ml_model"


class ClassificationStatus(str, Enum):
    DRAFT = "draft"
    APPLIED = "applied"
    SUPERSEDED = "superseded"


class DispositionKind(str, Enum):
    JOURNAL_MATCH = "journal_match"
    TRANSFER_LEG = "transfer_leg"
    REVIEWED_UNMATCHED = "reviewed_unmatched"


class TransferPairDecision(str, Enum):
    AUTO_PAIRED = "auto_paired"
    REVIEWER_PAIRED = "reviewer_paired"


class TransferPairReviewState(str, Enum):
    PAIRED = "paired"
    PENDING_REVIEW = "pending_review"


class TransferPairLegRole(str, Enum):
    OUT = "out"
    IN = "in"


class ReconciliationMatch(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "reconciliation_matches"
    __table_args__ = (
        Index("idx_reconciliation_matches_run_id", "run_id"),
        Index(
            "uq_reconciliation_matches_active_atomic_txn",
            "atomic_txn_id",
            unique=True,
            postgresql_where=text(
                "superseded_by_id IS NULL AND status NOT IN ('superseded'::reconciliation_status_enum, 'rejected'::reconciliation_status_enum)"
            ),
        ),
    )

    atomic_txn_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("atomic_transactions.id", ondelete="CASCADE"),
        nullable=False,
    )
    journal_entry_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    run_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    match_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    score_breakdown: Mapped[dict[str, float | str]] = mapped_column(JSONB, default=dict)
    status: Mapped[ReconciliationStatus] = mapped_column(
        SQLEnum(
            ReconciliationStatus,
            name="reconciliation_status_enum",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        default=ReconciliationStatus.PENDING_REVIEW,
    )
    disposition_kind: Mapped[DispositionKind] = mapped_column(
        SQLEnum(
            DispositionKind,
            name="reconciliation_disposition_kind_enum",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=DispositionKind.JOURNAL_MATCH,
        server_default=DispositionKind.JOURNAL_MATCH.value,
    )
    version: Mapped[int] = mapped_column(Integer, default=1)
    superseded_by_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("reconciliation_matches.id"),
        nullable=True,
    )


event.listen(
    ReconciliationMatch.__table__,
    "after_create",
    DDL(
        "ALTER TABLE reconciliation_matches SET (autovacuum_analyze_scale_factor = 0.02, autovacuum_analyze_threshold = 50)"
    ).execute_if(dialect="postgresql"),
)


class ReconciliationMatchJournalEntry(Base, TimestampMixin):
    __tablename__ = "reconciliation_match_journal_entries"
    __table_args__ = (Index("idx_reconciliation_match_journal_entries_entry", "journal_entry_id"),)

    match_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("reconciliation_matches.id", ondelete="CASCADE"),
        primary_key=True,
    )
    journal_entry_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("journal_entries.id", ondelete="RESTRICT"),
        primary_key=True,
    )


class ReconciliationTransferPair(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "reconciliation_transfer_pairs"
    decision: Mapped[TransferPairDecision] = mapped_column(
        SQLEnum(
            TransferPairDecision,
            name="reconciliation_transfer_pair_decision_enum",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    review_state: Mapped[TransferPairReviewState] = mapped_column(
        SQLEnum(
            TransferPairReviewState,
            name="reconciliation_transfer_pair_review_state_enum",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    confidence: Mapped[int] = mapped_column(Integer, nullable=False)
    score_breakdown: Mapped[dict[str, float | str]] = mapped_column(JSONB, nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class ReconciliationTransferPairLeg(Base):
    __tablename__ = "reconciliation_transfer_pair_legs"

    pair_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("reconciliation_transfer_pairs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    role: Mapped[TransferPairLegRole] = mapped_column(
        SQLEnum(
            TransferPairLegRole,
            name="reconciliation_transfer_pair_leg_role_enum",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        primary_key=True,
    )
    disposition_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("reconciliation_matches.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )


class ClassificationRule(Base, UUIDMixin, UserOwnedMixin, TimestampMixin):
    __tablename__ = "classification_rules"
    __table_args__ = (
        UniqueConstraint("user_id", "rule_name", "version_number", name="uq_classification_rules_version"),
    )

    version_number: Mapped[int] = mapped_column(Integer, nullable=False, comment="Monotonic version")
    effective_date: Mapped[date] = mapped_column(Date, nullable=False, comment="Rule applies from date")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    rule_name: Mapped[str] = mapped_column(String(100), nullable=False)

    rule_type: Mapped[RuleType] = mapped_column(
        SQLEnum(
            RuleType,
            name="rule_type_enum",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )

    rule_config: Mapped[dict] = mapped_column(JSONB, nullable=False, comment="Matching criteria")
    tag_mappings: Mapped[dict | None] = mapped_column(JSONB, nullable=True, comment="Tags to apply")

    default_account_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("accounts.id", ondelete="SET NULL"),
        nullable=True,
    )

    created_by: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )


class TransactionClassification(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "transaction_classification"
    __table_args__ = (
        Index(
            "uq_txn_classification_version",
            "atomic_txn_id",
            "rule_version_id",
            unique=True,
            postgresql_where=text("status IN ('draft', 'applied')"),
        ),
        Index("ix_txn_classification_txn_rule", "atomic_txn_id", "rule_version_id"),
    )

    atomic_txn_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("atomic_transactions.id", ondelete="CASCADE"),
        nullable=False,
    )

    rule_version_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("classification_rules.id", ondelete="CASCADE"),
        nullable=False,
    )

    account_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("accounts.id", ondelete="SET NULL"),
        nullable=True,
    )

    tags: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    confidence_score: Mapped[int | None] = mapped_column(Integer, nullable=True)

    status: Mapped[ClassificationStatus] = mapped_column(
        SQLEnum(
            ClassificationStatus,
            name="classification_status_enum",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=ClassificationStatus.APPLIED,
    )

    superseded_by_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("transaction_classification.id"),
        nullable=True,
    )


class CheckType(str, Enum):
    DUPLICATE = "duplicate"
    TRANSFER_PAIR = "transfer_pair"
    ANOMALY = "anomaly"


class CheckStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    FLAGGED = "flagged"


class ConsistencyCheck(Base, UUIDMixin, UserOwnedMixin, TimestampMixin):
    __tablename__ = "consistency_checks"
    __table_args__ = (Index("idx_consistency_checks_run_id", "run_id"),)

    check_type: Mapped[CheckType] = mapped_column(
        SQLEnum(
            CheckType,
            name="check_type_enum",
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
    )
    status: Mapped[CheckStatus] = mapped_column(
        SQLEnum(
            CheckStatus,
            name="check_status_enum",
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
        default=CheckStatus.PENDING,
    )
    run_id: Mapped[str | None] = mapped_column(String(128), nullable=True)

    related_txn_ids: Mapped[list] = mapped_column(JSONB, nullable=False)

    details: Mapped[dict] = mapped_column(JSONB, nullable=False)

    severity: Mapped[str] = mapped_column(String(20), default="medium")

    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)


class CorrectionLog(Base, UUIDMixin, UserOwnedMixin, TimestampMixin):
    __tablename__ = "correction_logs"

    transaction_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("atomic_transactions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    original_category: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        comment="AI-suggested category before correction",
    )
    corrected_category: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        comment="User-corrected category",
    )

    original_account_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("accounts.id", ondelete="SET NULL"),
        nullable=True,
    )
    corrected_account_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("accounts.id", ondelete="SET NULL"),
        nullable=True,
    )

    transaction_description: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Cached transaction description for few-shot prompt building",
    )


class AiFeedback(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "ai_feedback"

    suggestion_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    corrected_value: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)


class FxConversion(Base, UUIDMixin, UserOwnedMixin, TimestampMixin):
    __tablename__ = "fx_conversions"
    __table_args__ = (
        CheckConstraint("amount_from > 0", name="ck_fx_conversions_amount_from_positive"),
        CheckConstraint("amount_to > 0", name="ck_fx_conversions_amount_to_positive"),
        CheckConstraint("rate > 0", name="ck_fx_conversions_rate_positive"),
        CheckConstraint("fee >= 0", name="ck_fx_conversions_fee_non_negative"),
        CheckConstraint(
            "from_account_id <> to_account_id",
            name="ck_fx_conversions_distinct_accounts",
        ),
        Index("idx_fx_conversions_user_date", "user_id", "conversion_date"),
    )

    from_account_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("accounts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    to_account_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("accounts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    amount_from: Mapped[Decimal] = mapped_column(DECIMAL(18, 2), nullable=False)
    currency_from: Mapped[str] = mapped_column(String(3), nullable=False)
    amount_to: Mapped[Decimal] = mapped_column(DECIMAL(18, 2), nullable=False)
    currency_to: Mapped[str] = mapped_column(String(3), nullable=False)
    rate: Mapped[Decimal] = mapped_column(DECIMAL(18, 6), nullable=False)
    fee: Mapped[Decimal] = mapped_column(DECIMAL(18, 2), nullable=False, default=Decimal("0"))
    fee_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    conversion_date: Mapped[date] = mapped_column(Date, nullable=False)

    from_journal_entry_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("journal_entries.id", ondelete="SET NULL"),
        nullable=True,
    )
    to_journal_entry_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("journal_entries.id", ondelete="SET NULL"),
        nullable=True,
    )
