"""The tables that no part of the product writes any more, as they are in the database: those of the old path,
which `old_books.py` reads, and those of the deleted workflow package. A migration drops them all after production
has converted, and this file goes with it.
"""

from datetime import UTC, date, datetime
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
    ForeignKeyConstraint,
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


_TRACE_ENUMS = {
    "trace_scope_kind": ("TENANT", "REPOSITORY", "ENVIRONMENT"),
    "trace_record_type": ("OBSERVATION", "DECISION"),
    "trace_result": ("PASS", "FAIL", "ERROR", "SKIPPED", "UNPROVEN", "AUTHORITATIVE", "REVIEW", "REJECTED"),
    "trace_target_class": ("GENERAL", "FINANCIAL"),
    "trace_causality": ("DIRECT", "MANIFEST"),
}


def _trace_enum(name: str) -> SQLEnum:
    return SQLEnum(*_TRACE_ENUMS[name], name=name)


class TraceRecordRow(Base):
    __tablename__ = "trace_records"
    __table_args__ = (
        UniqueConstraint(
            "scope_kind",
            "scope_id",
            "id",
            name="uq_trace_records_scope_id",
        ),
        UniqueConstraint(
            "content_digest",
            name="uq_trace_records_content_digest",
        ),
        UniqueConstraint(
            "supersedes_id",
            name="uq_trace_records_supersedes_once",
        ),
        ForeignKeyConstraint(
            ["scope_kind", "scope_id", "supersedes_id"],
            [
                "trace_records.scope_kind",
                "trace_records.scope_id",
                "trace_records.id",
            ],
            name="fk_trace_supersedes_scope",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "score IS NULL OR (score >= 0 AND score <= 1)",
            name="ck_trace_records_score_ratio",
        ),
        CheckConstraint(
            "schema_version = '1'",
            name="ck_trace_records_schema_version",
        ),
        CheckConstraint(
            "(record_type = 'OBSERVATION' AND parent_count = 0) OR (record_type = 'DECISION' AND parent_count > 0)",
            name="ck_trace_records_parent_count",
        ),
        CheckConstraint(
            "(record_type = 'OBSERVATION' AND result IN "
            "('PASS', 'FAIL', 'ERROR', 'SKIPPED', 'UNPROVEN') "
            "AND causality IS NULL) OR "
            "(record_type = 'DECISION' AND result IN "
            "('AUTHORITATIVE', 'REVIEW', 'REJECTED') "
            "AND causality IS NOT NULL)",
            name="ck_trace_records_type_result_causality",
        ),
        Index(
            "ix_trace_records_scope",
            "scope_kind",
            "scope_id",
        ),
        Index(
            "ix_trace_records_lineage",
            "scope_kind",
            "scope_id",
            "target_kind",
            "target_id",
            "assertion_kind",
            "assertion_id",
        ),
        Index(
            "ix_trace_records_supersedes_lookup",
            "scope_kind",
            "scope_id",
            "supersedes_id",
            postgresql_where=text("supersedes_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    scope_kind: Mapped[str] = mapped_column(_trace_enum("trace_scope_kind"), nullable=False)
    scope_id: Mapped[str] = mapped_column(String(200), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(16), nullable=False)
    record_type: Mapped[str] = mapped_column(_trace_enum("trace_record_type"), nullable=False)
    target_kind: Mapped[str] = mapped_column(String(200), nullable=False)
    target_id: Mapped[str] = mapped_column(String(200), nullable=False)
    target_version: Mapped[str] = mapped_column(String(200), nullable=False)
    target_class: Mapped[str] = mapped_column(_trace_enum("trace_target_class"), nullable=False)
    assertion_kind: Mapped[str] = mapped_column(String(200), nullable=False)
    assertion_id: Mapped[str] = mapped_column(String(200), nullable=False)
    assertion_version: Mapped[str] = mapped_column(String(200), nullable=False)
    authority_package: Mapped[str] = mapped_column(String(100), nullable=False)
    authority_tier: Mapped[str] = mapped_column(String(20), nullable=False)
    proof_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    provenance: Mapped[str] = mapped_column(String(200), nullable=False)
    execution_stage: Mapped[str] = mapped_column(String(100), nullable=False)
    assertion_owner_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    producer_version: Mapped[str] = mapped_column(String(200), nullable=False)
    result: Mapped[str] = mapped_column(_trace_enum("trace_result"), nullable=False)
    execution_id: Mapped[str] = mapped_column(String(200), nullable=False)
    causality: Mapped[str | None] = mapped_column(_trace_enum("trace_causality"), nullable=True)
    evidence_manifest_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    parent_count: Mapped[int] = mapped_column(Integer, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    supersedes_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    score: Mapped[Decimal | None] = mapped_column(DECIMAL(20, 18), nullable=True)
    reason_code: Mapped[str] = mapped_column(String(200), nullable=False)
    content_digest: Mapped[str] = mapped_column(String(64), nullable=False)


class TraceRecordParentRow(Base):
    __tablename__ = "trace_record_parents"
    __table_args__ = (
        ForeignKeyConstraint(
            ["scope_kind", "scope_id", "record_id"],
            [
                "trace_records.scope_kind",
                "trace_records.scope_id",
                "trace_records.id",
            ],
            name="fk_trace_parent_child_scope",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["scope_kind", "scope_id", "parent_id"],
            [
                "trace_records.scope_kind",
                "trace_records.scope_id",
                "trace_records.id",
            ],
            name="fk_trace_parent_parent_scope",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_trace_record_parents_parent_lookup",
            "scope_kind",
            "scope_id",
            "parent_id",
        ),
    )

    scope_kind: Mapped[str] = mapped_column(_trace_enum("trace_scope_kind"), primary_key=True)
    scope_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    record_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    parent_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)


event.listen(
    TraceRecordRow.__table__,
    "after_create",
    DDL(
        "ALTER TABLE trace_records SET (autovacuum_analyze_scale_factor = 0.02, autovacuum_analyze_threshold = 50)"
    ).execute_if(dialect="postgresql"),
)

_CREATE_APPEND_ONLY_FUNCTION = DDL(
    """
    CREATE OR REPLACE FUNCTION reject_trace_record_mutation() RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION 'TraceRecord assurance rows are append-only';
    END;
    $$ LANGUAGE plpgsql
    """
).execute_if(dialect="postgresql")
_CREATE_RECORD_TRIGGER = DDL(
    """
    CREATE TRIGGER trace_records_append_only
    BEFORE UPDATE OR DELETE ON trace_records
    FOR EACH ROW EXECUTE FUNCTION reject_trace_record_mutation()
    """
).execute_if(dialect="postgresql")
_CREATE_PARENT_TRIGGER = DDL(
    """
    CREATE TRIGGER trace_record_parents_append_only
    BEFORE UPDATE OR DELETE ON trace_record_parents
    FOR EACH ROW EXECUTE FUNCTION reject_trace_record_mutation()
    """
).execute_if(dialect="postgresql")
_DROP_APPEND_ONLY_FUNCTION = DDL("DROP FUNCTION IF EXISTS reject_trace_record_mutation()").execute_if(
    dialect="postgresql"
)
_CREATE_LINK_VALIDATION_FUNCTION = DDL(
    """
    CREATE OR REPLACE FUNCTION validate_trace_record_links() RETURNS trigger AS $$
    DECLARE
        child trace_records%%ROWTYPE;
        child_xmin xid;
        child_record_type trace_record_type;
        child_id uuid;
        child_scope_kind trace_scope_kind;
        child_scope_id text;
        actual_parent_count integer;
        has_unsatisfied_parent boolean;
        has_superseded_parent boolean;
        has_decision_parent boolean;
        has_cross_target_parent boolean;
        has_llm_parent boolean;
        has_code_guard_parent boolean;
    BEGIN
        IF TG_TABLE_NAME = 'trace_records' THEN
            child := NEW;
            IF child.record_type = 'OBSERVATION' THEN
                IF child.parent_count <> 0 THEN
                    RAISE EXCEPTION 'TraceRecord parent link count does not match sealed parent_count';
                END IF;
                RETURN NULL;
            END IF;
        ELSE
            SELECT xmin, record_type INTO child_xmin, child_record_type FROM trace_records
             WHERE scope_kind = NEW.scope_kind
               AND scope_id = NEW.scope_id
               AND id = NEW.record_id;
            IF child_record_type = 'OBSERVATION' THEN
                RAISE EXCEPTION 'OBSERVATION cannot have parent links';
            END IF;
            IF child_xmin = pg_current_xact_id()::xid THEN
                PERFORM 1 FROM trace_records parent
                 WHERE parent.scope_kind = NEW.scope_kind
                   AND parent.scope_id = NEW.scope_id
                   AND parent.id = NEW.parent_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'TraceRecord parent link references missing parent';
                END IF;
                RETURN NULL;
            END IF;
            SELECT * INTO child FROM trace_records
             WHERE scope_kind = NEW.scope_kind
               AND scope_id = NEW.scope_id
               AND id = NEW.record_id;
        END IF;

        child_id := child.id;
        child_scope_kind := child.scope_kind;
        child_scope_id := child.scope_id;

        SELECT
            count(*),
            coalesce(bool_or(
                (child.result = 'REJECTED' AND parent.result NOT IN ('PASS', 'AUTHORITATIVE', 'FAIL'))
                OR
                (child.result <> 'REJECTED' AND parent.result NOT IN ('PASS', 'AUTHORITATIVE'))
            ), false),
            coalesce(bool_or(
                EXISTS (
                    SELECT 1 FROM trace_records superseder
                     WHERE superseder.scope_kind = link.scope_kind
                       AND superseder.scope_id = link.scope_id
                       AND superseder.supersedes_id = link.parent_id
                )
            ), false),
            coalesce(bool_or(parent.record_type = 'DECISION'), false),
            coalesce(bool_or(
                parent.target_kind <> child.target_kind
                OR parent.target_id <> child.target_id
                OR parent.target_version <> child.target_version
                OR parent.execution_id <> child.execution_id
            ), false),
            coalesce(bool_or(parent.authority_tier IN ('LLM-LED', 'LLM-ONLY')), false),
            coalesce(bool_or(
                parent.record_type = 'DECISION'
                AND parent.target_kind = child.target_kind
                AND parent.target_id = child.target_id
                AND parent.target_version = child.target_version
                AND parent.target_class = 'FINANCIAL'
                AND parent.authority_tier = 'CODE-ONLY'
                AND parent.assertion_kind IN ('invariant', 'promotion')
                AND parent.result = 'AUTHORITATIVE'
            ), false)
        INTO
            actual_parent_count,
            has_unsatisfied_parent,
            has_superseded_parent,
            has_decision_parent,
            has_cross_target_parent,
            has_llm_parent,
            has_code_guard_parent
        FROM trace_record_parents link
        JOIN trace_records parent ON
             parent.scope_kind = link.scope_kind
         AND parent.scope_id = link.scope_id
         AND parent.id = link.parent_id
        WHERE link.scope_kind = child_scope_kind
          AND link.scope_id = child_scope_id
          AND link.record_id = child_id;

        IF child.record_type = 'DECISION' AND actual_parent_count = 0 THEN
            RAISE EXCEPTION 'DECISION requires at least one parent link';
        END IF;
        IF child.parent_count <> actual_parent_count THEN
            RAISE EXCEPTION 'TraceRecord parent link count does not match sealed parent_count';
        END IF;
        IF child.record_type = 'DECISION' AND has_unsatisfied_parent THEN
            RAISE EXCEPTION 'DECISION has an unsatisfied parent result';
        END IF;
        IF child.record_type = 'DECISION' AND has_superseded_parent THEN
            RAISE EXCEPTION 'DECISION requires current parent heads';
        END IF;
        IF child.record_type = 'DECISION' AND has_decision_parent AND EXISTS (
            WITH RECURSIVE ancestry(parent_id) AS (
                SELECT link.parent_id
                  FROM trace_record_parents link
                 WHERE link.scope_kind = child_scope_kind
                   AND link.scope_id = child_scope_id
                   AND link.record_id = child_id
                UNION
                SELECT link.parent_id
                  FROM ancestry
                  JOIN trace_record_parents link ON
                       link.scope_kind = child_scope_kind
                   AND link.scope_id = child_scope_id
                   AND link.record_id = ancestry.parent_id
            )
            SELECT 1 FROM ancestry WHERE parent_id = child_id
        ) THEN
            RAISE EXCEPTION 'TraceRecord parent graph must be acyclic';
        END IF;
        IF child.record_type = 'DECISION' AND child.causality = 'DIRECT' AND has_cross_target_parent THEN
            RAISE EXCEPTION 'DIRECT decision has cross-target or cross-execution parent';
        END IF;
        IF child.target_class = 'FINANCIAL'
           AND child.result = 'AUTHORITATIVE'
           AND has_llm_parent
           AND (child.authority_tier <> 'CODE-ONLY' OR NOT has_code_guard_parent) THEN
            RAISE EXCEPTION 'financial LLM authority requires a CODE-ONLY guard';
        END IF;
        RETURN NULL;
    END;
    $$ LANGUAGE plpgsql
    """
).execute_if(dialect="postgresql")
_CREATE_INSERT_VALIDATION_FUNCTION = DDL(
    """
    CREATE OR REPLACE FUNCTION validate_trace_record_insert() RETURNS trigger AS $$
    DECLARE
        previous trace_records%%ROWTYPE;
    BEGIN
        PERFORM pg_advisory_xact_lock(hashtextextended(concat_ws(E'\\x1f',
            NEW.scope_kind::text, NEW.scope_id, NEW.target_kind, NEW.target_id,
            NEW.assertion_kind, NEW.assertion_id), 0));
        IF NEW.supersedes_id IS NOT NULL THEN
            SELECT * INTO previous FROM trace_records
             WHERE scope_kind = NEW.scope_kind
               AND scope_id = NEW.scope_id
               AND id = NEW.supersedes_id;
            IF FOUND AND (
                previous.record_type <> NEW.record_type
                OR previous.target_kind <> NEW.target_kind
                OR previous.target_id <> NEW.target_id
                OR previous.target_class <> NEW.target_class
                OR previous.assertion_kind <> NEW.assertion_kind
                OR previous.assertion_id <> NEW.assertion_id
            ) THEN
                RAISE EXCEPTION 'TraceRecord supersession changed stable lineage';
            END IF;
            IF FOUND AND EXISTS (
                SELECT 1 FROM trace_records superseder
                 WHERE superseder.scope_kind = NEW.scope_kind
                   AND superseder.scope_id = NEW.scope_id
                   AND superseder.supersedes_id = previous.id
            ) THEN
                RAISE EXCEPTION 'TraceRecord can only supersede a current head';
            END IF;
        ELSIF NEW.record_type = 'DECISION' AND EXISTS (
            SELECT 1 FROM trace_records current_record
             WHERE current_record.scope_kind = NEW.scope_kind
               AND current_record.scope_id = NEW.scope_id
               AND current_record.record_type = 'DECISION'
               AND current_record.target_kind = NEW.target_kind
               AND current_record.target_id = NEW.target_id
               AND current_record.assertion_kind = NEW.assertion_kind
               AND current_record.assertion_id = NEW.assertion_id
               AND NOT EXISTS (
                   SELECT 1 FROM trace_records superseder
                    WHERE superseder.scope_kind = NEW.scope_kind
                      AND superseder.scope_id = NEW.scope_id
                      AND superseder.supersedes_id = current_record.id
               )
        ) THEN
            RAISE EXCEPTION 'TraceRecord decision lineage already has a current head';
        END IF;
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql
    """
).execute_if(dialect="postgresql")
_CREATE_INSERT_VALIDATION_TRIGGER = DDL(
    """
    CREATE TRIGGER trace_records_validate_insert
    BEFORE INSERT ON trace_records
    FOR EACH ROW EXECUTE FUNCTION validate_trace_record_insert()
    """
).execute_if(dialect="postgresql")
_CREATE_RECORD_LINK_VALIDATION_TRIGGER = DDL(
    """
    CREATE CONSTRAINT TRIGGER trace_records_validate_links
    AFTER INSERT ON trace_records
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION validate_trace_record_links()
    """
).execute_if(dialect="postgresql")
_CREATE_PARENT_LINK_VALIDATION_TRIGGER = DDL(
    """
    CREATE CONSTRAINT TRIGGER trace_record_parents_validate_links
    AFTER INSERT ON trace_record_parents
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION validate_trace_record_links()
    """
).execute_if(dialect="postgresql")
_DROP_LINK_VALIDATION_FUNCTION = DDL("DROP FUNCTION IF EXISTS validate_trace_record_links()").execute_if(
    dialect="postgresql"
)
_DROP_INSERT_VALIDATION_FUNCTION = DDL("DROP FUNCTION IF EXISTS validate_trace_record_insert()").execute_if(
    dialect="postgresql"
)

event.listen(TraceRecordRow.__table__, "after_create", _CREATE_APPEND_ONLY_FUNCTION)
event.listen(TraceRecordRow.__table__, "after_create", _CREATE_RECORD_TRIGGER)
event.listen(TraceRecordParentRow.__table__, "after_create", _CREATE_PARENT_TRIGGER)
event.listen(
    TraceRecordParentRow.__table__,
    "after_create",
    _CREATE_LINK_VALIDATION_FUNCTION,
)
event.listen(
    TraceRecordParentRow.__table__,
    "after_create",
    _CREATE_INSERT_VALIDATION_FUNCTION,
)
event.listen(
    TraceRecordParentRow.__table__,
    "after_create",
    _CREATE_INSERT_VALIDATION_TRIGGER,
)
event.listen(
    TraceRecordParentRow.__table__,
    "after_create",
    _CREATE_RECORD_LINK_VALIDATION_TRIGGER,
)
event.listen(
    TraceRecordParentRow.__table__,
    "after_create",
    _CREATE_PARENT_LINK_VALIDATION_TRIGGER,
)
event.listen(TraceRecordRow.__table__, "after_drop", _DROP_APPEND_ONLY_FUNCTION)
event.listen(TraceRecordRow.__table__, "after_drop", _DROP_LINK_VALIDATION_FUNCTION)
event.listen(TraceRecordRow.__table__, "after_drop", _DROP_INSERT_VALIDATION_FUNCTION)


# The read model of the deleted workflow package. Nothing reads it.


class WorkflowEventFamily(str, Enum):
    SOURCE_UPLOADED = "source.uploaded"
    SOURCE_PARSING_STARTED = "source.parsing.started"
    SOURCE_PARSING_COMPLETED = "source.parsing.completed"
    SOURCE_PARSING_FAILED = "source.parsing.failed"
    RECORD_VALIDATION_PASSED = "record.validation.passed"
    RECORD_VALIDATION_FAILED = "record.validation.failed"
    LEDGER_AUTO_POSTED = "ledger.auto_posted"
    REVIEW_REQUIRED = "review.required"
    REVIEW_COMPLETED = "review.completed"
    RECONCILIATION_BLOCKED = "reconciliation.blocked"
    REPORT_PROCESSING = "report.processing"
    REPORT_READY = "report.ready"
    REPORT_BLOCKED = "report.blocked"
    REPORT_GENERATED = "report.generated"


class WorkflowEventSeverity(str, Enum):
    INFO = "info"
    SUCCESS = "success"
    WARNING = "warning"
    ACTION_REQUIRED = "action_required"
    BLOCKED = "blocked"


class WorkflowEventStatus(str, Enum):
    UNREAD = "unread"
    READ = "read"
    ARCHIVED = "archived"


class WorkflowReportImpact(str, Enum):
    NONE = "none"
    PROCESSING = "processing"
    READY = "ready"
    BLOCKED = "blocked"
    STALE = "stale"


class WorkflowSessionStatus(str, Enum):
    ACTIVE = "active"
    GENERATED = "generated"
    ARCHIVED = "archived"


class WorkflowSession(Base, UUIDMixin, UserOwnedMixin, TimestampMixin):
    __tablename__ = "workflow_sessions"
    __table_args__ = (
        UniqueConstraint("user_id", "dedupe_key", name="uq_workflow_sessions_user_dedupe_key"),
        CheckConstraint(
            "report_href IS NULL OR (report_href LIKE '/%' AND report_href NOT LIKE '//%' AND report_href NOT LIKE '%://%')",
            name="ck_workflow_sessions_report_href_internal",
        ),
        Index("idx_workflow_sessions_user_status_last_event", "user_id", "status", "last_event_at"),
    )

    user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    status: Mapped[WorkflowSessionStatus] = mapped_column(
        SQLEnum(
            WorkflowSessionStatus,
            name="workflow_session_status_enum",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=WorkflowSessionStatus.ACTIVE,
    )
    title: Mapped[str] = mapped_column(String(160), nullable=False, default="Upload-to-report session")
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="Current upload-to-report workflow.")
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    last_event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    source_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    report_href: Mapped[str | None] = mapped_column(String(500), nullable=True)


class WorkflowEvent(Base, UUIDMixin, UserOwnedMixin, TimestampMixin):
    __tablename__ = "workflow_events"
    __table_args__ = (
        UniqueConstraint("user_id", "dedupe_key", name="uq_workflow_events_user_dedupe_key"),
        CheckConstraint(
            "action_href LIKE '/%' AND action_href NOT LIKE '//%' AND action_href NOT LIKE '%://%'",
            name="ck_workflow_events_action_href_internal",
        ),
        Index("idx_workflow_events_user_status_occurred", "user_id", "status", "occurred_at"),
        Index("idx_workflow_events_user_severity_occurred", "user_id", "severity", "occurred_at"),
        Index("idx_workflow_events_user_family_occurred", "user_id", "family", "occurred_at"),
        Index("idx_workflow_events_user_source", "user_id", "source_type", "source_id"),
        Index("idx_workflow_events_user_session_occurred", "user_id", "session_id", "occurred_at"),
    )

    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    session_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("workflow_sessions.id", ondelete="SET NULL"),
        nullable=True,
    )
    family: Mapped[WorkflowEventFamily] = mapped_column(
        SQLEnum(
            WorkflowEventFamily,
            name="workflow_event_family_enum",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    severity: Mapped[WorkflowEventSeverity] = mapped_column(
        SQLEnum(
            WorkflowEventSeverity,
            name="workflow_event_severity_enum",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    status: Mapped[WorkflowEventStatus] = mapped_column(
        SQLEnum(
            WorkflowEventStatus,
            name="workflow_event_status_enum",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=WorkflowEventStatus.UNREAD,
    )
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    source_type: Mapped[str] = mapped_column(String(50), nullable=False)
    source_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    action_href: Mapped[str] = mapped_column(String(500), nullable=False)
    report_impact: Mapped[WorkflowReportImpact] = mapped_column(
        SQLEnum(
            WorkflowReportImpact,
            name="workflow_report_impact_enum",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=WorkflowReportImpact.NONE,
    )
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)


class WorkflowSyncState(Base, TimestampMixin):
    __tablename__ = "workflow_sync_states"

    # No delete cascade: account purge deletes every user_id table before the user row.
    user_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id"), primary_key=True)
    source_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    package_readiness: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
