"""Version-bound human confirmation for reviewable statement source envelopes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from uuid import UUID

from sqlalchemy import desc, or_, select, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import (
    DeclarativeTracePolicy,
    Ratio,
    TraceAuthorityProfile,
    TraceCausality,
    TraceDecisionOutcome,
    TraceEmitter,
    TraceLineage,
    TraceRecord,
    TraceResult,
    TraceScope,
    TraceTargetClass,
    VersionedTraceRef,
    canonical_json_digest,
)
from src.extraction.base.result import StatementEvidenceType, StatementExtractionResult, StatementSourceType
from src.extraction.base.reviewed_statement_envelope import (
    ReviewedStatementEnvelopeCommand,
    supports_reviewed_statement_envelope,
)
from src.extraction.base.run_vocabulary import RunKind
from src.extraction.base.source_vocabulary import BankStatementStatus, Stage1Status
from src.extraction.extension.custody_binding import resolve_bank_custody_account
from src.extraction.extension.source_document_links import atomic_txn_matches_document
from src.extraction.extension.statement_runs import ActiveRunExists, get_active_run
from src.extraction.orm.layer2 import AtomicTransaction, AtomicTransactionIdentity
from src.extraction.orm.reviewed_statement_envelope import (
    ReviewedStatementEnvelope,
    StatementExtractionResultRecord,
)
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import AccountType, get_owned_account_or_none
from src.platform import ConflictError, ResourceNotFoundError, ValidationFailedError


class ReviewedStatementEnvelopeConflict(ConflictError):
    """A different review command targets an already-confirmed source version."""


def _authority(*, tier: str, proof_kind: str, provenance: str, execution_stage: str) -> TraceAuthorityProfile:
    return TraceAuthorityProfile(
        package="extraction",
        tier=tier,
        proof_kind=proof_kind,
        provenance=provenance,
        execution_stage=execution_stage,
        assertion_owner_digest=canonical_json_digest(
            f"reviewed-statement-envelope:{tier}:{proof_kind}:v1", default=str
        ),
        producer_version="1",
    )


@dataclass(frozen=True, slots=True)
class ReviewedEnvelopeInvariantTracePolicy(DeclarativeTracePolicy):
    assertion: VersionedTraceRef = field(
        default_factory=lambda: VersionedTraceRef("invariant", "reviewed-statement-envelope-integrity", "1")
    )
    authority: TraceAuthorityProfile = field(
        default_factory=lambda: _authority(
            tier="CODE-ONLY", proof_kind="exact", provenance="deterministic", execution_stage="product.runtime"
        )
    )

    def fold(self, parents: Sequence[TraceRecord]) -> TraceDecisionOutcome:
        valid = len(parents) == 1 and parents[0].reason_code == "reviewed_envelope_invariants_satisfied"
        return TraceDecisionOutcome(
            result=TraceResult.AUTHORITATIVE if valid else TraceResult.REJECTED,
            reason_code="reviewed_envelope_integrity_satisfied" if valid else "reviewed_envelope_integrity_failed",
            score=Ratio(Decimal("1" if valid else "0")),
        )


@dataclass(frozen=True, slots=True)
class ReviewedEnvelopeDecisionTracePolicy(DeclarativeTracePolicy):
    assertion: VersionedTraceRef = field(
        default_factory=lambda: VersionedTraceRef("review", "reviewed-statement-envelope", "1")
    )
    authority: TraceAuthorityProfile = field(
        default_factory=lambda: _authority(
            tier="CODE-ONLY", proof_kind="exact", provenance="manual", execution_stage="manual.adjudication"
        )
    )
    causality: TraceCausality = TraceCausality.MANIFEST

    def fold(self, parents: Sequence[TraceRecord]) -> TraceDecisionOutcome:
        valid = (
            any(p.target.kind == "statement_extraction_result" for p in parents)
            and any(p.reason_code == "reviewed_envelope_operator_confirmed" for p in parents)
            and any(p.reason_code == "reviewed_envelope_integrity_satisfied" for p in parents)
        )
        return TraceDecisionOutcome(
            result=TraceResult.AUTHORITATIVE if valid else TraceResult.REJECTED,
            reason_code="reviewed_envelope_confirmed" if valid else "reviewed_envelope_parents_invalid",
            score=Ratio(Decimal("1" if valid else "0")),
        )


def reviewed_envelope_trace_policies() -> tuple[
    ReviewedEnvelopeInvariantTracePolicy, ReviewedEnvelopeDecisionTracePolicy
]:
    return ReviewedEnvelopeInvariantTracePolicy(), ReviewedEnvelopeDecisionTracePolicy()


async def _load_owned_source_record(
    db: AsyncSession, statement: StatementSummary
) -> StatementExtractionResultRecord | None:
    if statement.current_extraction_result_id is None:
        return None
    rec = await db.get(StatementExtractionResultRecord, statement.current_extraction_result_id)
    if rec is None or rec.user_id != statement.user_id or rec.statement_id != statement.id:
        return None
    return rec


async def _insert_or_load_result_record(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    result: StatementExtractionResult,
    source_trace_record_id: UUID,
    run_id: UUID | None = None,
) -> StatementExtractionResultRecord:
    payload = result.to_payload()
    if StatementExtractionResult.from_payload(payload) != result:
        raise ValidationFailedError("statement extraction result failed typed persistence validation")

    candidate = StatementExtractionResultRecord(
        user_id=statement.user_id,
        statement_id=statement.id,
        content_digest=result.content_digest,
        source_content_digest=result.source_content_digest,
        schema_version=result.schema_version,
        producer_version=result.producer_version,
        payload=payload,
        caliber=result.caliber,
        run_id=run_id,
        page_numbers=list(result.page_numbers),
        source_trace_record_id=source_trace_record_id,
        created_at=datetime.now(UTC),
    )
    try:
        async with db.begin_nested():
            db.add(candidate)
            await db.flush()
        source_record = candidate
    except IntegrityError:
        found = (
            await db.execute(
                select(StatementExtractionResultRecord).where(
                    StatementExtractionResultRecord.user_id == statement.user_id,
                    StatementExtractionResultRecord.statement_id == statement.id,
                    StatementExtractionResultRecord.content_digest == result.content_digest,
                )
            )
        ).scalar_one_or_none()
        if found is None:
            raise RuntimeError("source-result conflict did not expose a canonical winner") from None
        source_record = found
    if source_record.payload != payload:
        raise ValidationFailedError("statement extraction result digest collision")
    return source_record


async def persist_caliber_observation_result(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    result: StatementExtractionResult,
    source_trace_record_id: UUID,
    run_id: UUID | None = None,
) -> StatementExtractionResultRecord:
    """Persist an immutable non-reconciled caliber observation without mutating statement.current_extraction_result_id."""
    return await _insert_or_load_result_record(
        db,
        statement=statement,
        result=result,
        source_trace_record_id=source_trace_record_id,
        run_id=run_id,
    )


async def persist_statement_extraction_result(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    result: StatementExtractionResult,
    source_trace_record_id: UUID,
    run_id: UUID | None = None,
) -> StatementExtractionResultRecord:
    source_record = await _insert_or_load_result_record(
        db,
        statement=statement,
        result=result,
        source_trace_record_id=source_trace_record_id,
        run_id=run_id,
    )

    previous_id = statement.current_extraction_result_id
    if previous_id != source_record.id:
        statement.current_extraction_result_id = source_record.id
        if previous_id is not None and result.requires_review:
            statement.account_id = None
            statement.account_by_person = False
            statement.currency = result.statement_currency
            statement.period_start, statement.period_end = result.period_start, result.period_end
            if len(result.balances) == 1:
                bal = result.balances[0]
                statement.currency = statement.currency or bal.currency
                statement.opening_balance, statement.closing_balance = bal.opening, bal.closing
            else:
                statement.opening_balance = statement.closing_balance = None
            statement.manual_opening_balance = None
            statement.status = BankStatementStatus.PARSED
            statement.stage1_status = Stage1Status.PENDING_REVIEW
            statement.balance_validated = result.balance_validated
            statement.validation_error = "Source facts require reviewer confirmation: " + ", ".join(
                result.missing_required_facts
            )
    elif (
        cur_env := await current_reviewed_statement_envelope(db, user_id=statement.user_id, statement_id=statement.id)
    ) is not None:
        _apply_envelope_to_statement(statement, cur_env)
    if (
        isinstance(statement.extraction_metadata, dict)
        and "statement_extraction_result" in statement.extraction_metadata
    ):
        remaining = {k: v for k, v in statement.extraction_metadata.items() if k != "statement_extraction_result"}
        remaining.setdefault("is_brokerage", result.source_type is StatementSourceType.BROKERAGE)
        remaining.setdefault("result_id", str(result.result_id))
        statement.extraction_metadata = remaining
    await db.flush()
    return source_record


async def current_reviewed_statement_envelope(
    db: AsyncSession, *, user_id: UUID, statement_id: UUID
) -> ReviewedStatementEnvelope | None:
    statement = await db.get(StatementSummary, statement_id)
    if statement is None or statement.user_id != user_id or statement.current_extraction_result_id is None:
        return None
    return (
        await db.execute(
            select(ReviewedStatementEnvelope)
            .where(
                ReviewedStatementEnvelope.user_id == user_id,
                ReviewedStatementEnvelope.statement_id == statement.id,
                ReviewedStatementEnvelope.source_result_id == statement.current_extraction_result_id,
            )
            .order_by(desc(ReviewedStatementEnvelope.created_at), desc(ReviewedStatementEnvelope.id))
            .limit(1)
        )
    ).scalar_one_or_none()


async def current_reviewed_statement_envelopes(
    db: AsyncSession, *, user_id: UUID, statements: Sequence[StatementSummary]
) -> dict[UUID, ReviewedStatementEnvelope]:
    """Batch-load latest reviewed envelope for each statement's current extraction result."""
    pairs = [
        (statement.id, statement.current_extraction_result_id)
        for statement in statements
        if statement.user_id == user_id and statement.current_extraction_result_id is not None
    ]
    if not pairs:
        return {}
    rows = (
        (
            await db.execute(
                select(ReviewedStatementEnvelope)
                .where(ReviewedStatementEnvelope.user_id == user_id)
                .where(
                    tuple_(
                        ReviewedStatementEnvelope.statement_id,
                        ReviewedStatementEnvelope.source_result_id,
                    ).in_(pairs)
                )
                .order_by(
                    ReviewedStatementEnvelope.statement_id,
                    desc(ReviewedStatementEnvelope.created_at),
                    desc(ReviewedStatementEnvelope.id),
                )
            )
        )
        .scalars()
        .all()
    )
    envelopes: dict[UUID, ReviewedStatementEnvelope] = {}
    for row in rows:
        envelopes.setdefault(row.statement_id, row)
    return envelopes


async def get_current_statement_extraction_result(
    db: AsyncSession,
    *,
    user_id: UUID,
    statement_id: UUID,
    statement: StatementSummary | None = None,
) -> StatementExtractionResult | None:
    if statement is None:
        statement = await db.get(StatementSummary, statement_id)
    if statement is None or statement.user_id != user_id:
        return None
    source_record = await _load_owned_source_record(db, statement)
    return None if source_record is None else StatementExtractionResult.from_payload(source_record.payload)


async def list_statement_caliber_results(
    db: AsyncSession,
    *,
    user_id: UUID,
    statement_id: UUID,
    limit: int = 25,
) -> Sequence[StatementExtractionResultRecord]:
    """Return persisted caliber and reconciled extraction result records for one tenant-owned statement."""
    return (
        (
            await db.execute(
                select(StatementExtractionResultRecord)
                .where(
                    StatementExtractionResultRecord.user_id == user_id,
                    StatementExtractionResultRecord.statement_id == statement_id,
                )
                .order_by(desc(StatementExtractionResultRecord.created_at), desc(StatementExtractionResultRecord.id))
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )


async def is_source_result_promoted_authoritative(
    db: AsyncSession,
    *,
    user_id: UUID,
    source_result: StatementExtractionResult,
) -> bool | None:
    """Return whether extraction promotion policy marked this result authoritative, or None if absent."""
    from src.audit import SqlTraceRecordRepository
    from src.extraction.extension.extraction_trace import (
        ExtractionPromotionTracePolicy,
        extraction_trace_policy_registry,
    )

    repository = SqlTraceRecordRepository(db, extraction_trace_policy_registry())
    target = VersionedTraceRef(
        "statement_extraction_result", str(source_result.result_id), source_result.content_digest
    )
    lineage = TraceLineage.from_refs(target, ExtractionPromotionTracePolicy().assertion)
    decisions = await repository.current_decisions(TraceScope.tenant(user_id), (lineage,))
    decision = decisions.get(lineage)
    if decision is None:
        return None
    return decision.result is TraceResult.AUTHORITATIVE


async def require_current_statement_envelope_trust(db: AsyncSession, *, statement: StatementSummary) -> None:
    if statement.current_extraction_result_id is None:
        return
    source_record = await _load_owned_source_record(db, statement)
    if source_record is None:
        raise ValidationFailedError("Statement current source result is unavailable")
    source_result = StatementExtractionResult.from_payload(source_record.payload)
    envelope = await current_reviewed_statement_envelope(db, user_id=statement.user_id, statement_id=statement.id)
    promoted = await is_source_result_promoted_authoritative(db, user_id=statement.user_id, source_result=source_result)
    reviewable = supports_reviewed_statement_envelope(source_result, promoted_authoritative=promoted)

    if not source_result.requires_review and envelope is None:
        _require_projection_matches_source(statement, source_result)
        if reviewable and source_result.evidence_type is not StatementEvidenceType.POSITION_SNAPSHOT:
            raise ValidationFailedError(
                "Current source requires explicit human confirmation before posting",
                error_id="envelope_confirmation_required",
            )
        return
    if not reviewable:
        raise ValidationFailedError(
            "Current source result has facts that this statement-envelope review cannot confirm: "
            + ", ".join(source_result.missing_required_facts)
        )
    if envelope is None:
        raise ValidationFailedError(
            "Current source facts require an explicit reviewed envelope before posting: "
            + ", ".join(source_result.missing_required_facts),
            error_id="envelope_confirmation_required",
        )
    if statement.manual_opening_balance is not None:
        raise ValidationFailedError("Manual opening-balance override cannot replace a reviewed statement envelope")
    attrs = ("account_id", "currency", "period_start", "period_end", "opening_balance", "closing_balance")
    if tuple(getattr(statement, a) for a in attrs) != tuple(getattr(envelope, a) for a in attrs):
        raise ValidationFailedError("Statement projection diverges from its current reviewed envelope")
    if envelope.institution is not None and statement.institution != envelope.institution:
        raise ValidationFailedError("Statement projection diverges from its current reviewed envelope")
    from src.extraction.extension.statement_contribution import resolve_statement_contribution

    contribution = await resolve_statement_contribution(db, user_id=statement.user_id, statement_id=statement.id)
    if contribution.state != "authoritative" or contribution.decision is None:
        raise ValidationFailedError("Current human source confirmation is no longer authoritative")


def _require_projection_matches_source(statement: StatementSummary, source_result: StatementExtractionResult) -> None:
    if len(source_result.balances) != 1:
        return
    bal = source_result.balances[0]
    if source_result.statement_currency not in (None, bal.currency):
        return  # The one balance is of another currency: the statement's own printed figure was not cash.
    src = (
        source_result.statement_currency or bal.currency,
        source_result.period_start,
        source_result.period_end,
        bal.opening,
        bal.closing,
    )
    proj = (
        statement.currency,
        statement.period_start,
        statement.period_end,
        statement.opening_balance,
        statement.closing_balance,
    )
    if proj != src:
        raise ValidationFailedError("Statement projection diverges from its current source result")


_REVIEW_ENDED_STATUSES = frozenset({BankStatementStatus.APPROVED, BankStatementStatus.REJECTED})


def _apply_envelope_to_statement(statement: StatementSummary, envelope: ReviewedStatementEnvelope) -> None:
    # An approved statement has posted entries. A rejected statement waits for a rerun. Neither returns to PARSED
    # through an envelope that was confirmed earlier (#3029 item 9).
    if statement.status in _REVIEW_ENDED_STATUSES:
        return
    # The reviewer confirmed the conflicts of the earlier account, currency and period. Another account can hold an
    # approved statement with the same rows, so a change of one of these facts needs a new confirmation (#3178).
    if (statement.account_id, statement.currency, statement.period_start, statement.period_end) != (
        envelope.account_id,
        envelope.currency,
        envelope.period_start,
        envelope.period_end,
    ):
        statement.clear_conflict_resolution()
    statement.account_id = envelope.account_id
    statement.account_by_person = True
    if envelope.institution is not None:
        statement.institution = envelope.institution
    statement.currency = envelope.currency
    statement.period_start, statement.period_end = envelope.period_start, envelope.period_end
    statement.opening_balance, statement.closing_balance = envelope.opening_balance, envelope.closing_balance
    statement.manual_opening_balance = None
    statement.status = BankStatementStatus.PARSED
    statement.stage1_status = Stage1Status.PENDING_REVIEW
    statement.balance_validated = True
    statement.validation_error = None


async def _resolve_statement_transaction_currencies(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    source_result: StatementExtractionResult,
    user_id: UUID,
    currency: str,
) -> None:
    """Propagate confirmed statement currency onto currency-unresolved Layer-2 rows of this statement (#3254, #3268)."""
    uploaded_doc_id = getattr(statement, "uploaded_document_id", None)
    if uploaded_doc_id is None:
        return
    fact_ids = {t.fact_id for t in source_result.transactions if getattr(t, "fact_id", None)}
    if not fact_ids:
        return
    alias_txn_ids = select(AtomicTransactionIdentity.atomic_txn_id).where(
        AtomicTransactionIdentity.user_id == user_id,
        or_(
            AtomicTransactionIdentity.identity_hash.in_(fact_ids),
            AtomicTransactionIdentity.legacy_hash.in_(fact_ids),
        ),
    )
    await db.execute(
        update(AtomicTransaction)
        .where(
            AtomicTransaction.user_id == user_id,
            AtomicTransaction.currency_unresolved.is_(True),
            atomic_txn_matches_document(uploaded_doc_id),
            or_(
                AtomicTransaction.dedup_hash.in_(fact_ids),
                AtomicTransaction.id.in_(alias_txn_ids),
            ),
        )
        .values(
            currency=currency,
            currency_unresolved=False,
            currency_resolved_by=user_id,
            currency_resolved_at=datetime.now(UTC),
        )
    )


async def confirm_reviewed_statement_envelope(
    db: AsyncSession,
    *,
    user_id: UUID,
    statement_id: UUID,
    command: ReviewedStatementEnvelopeCommand,
    trace_emitter: TraceEmitter,
) -> ReviewedStatementEnvelope:
    statement = (
        await db.execute(
            select(StatementSummary)
            .where(StatementSummary.id == statement_id, StatementSummary.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if statement is None:
        raise ResourceNotFoundError("Statement not found or access denied")
    if statement.status is BankStatementStatus.RETIRED:
        raise ValidationFailedError("Retired statement cannot receive a new source confirmation")
    # One guard before both branches below, the first confirmation and the replay of the same command: each
    # writes PARSED. A rerun leaves the current extraction result in place, so the old digest still matches.
    # A confirmation that wrote PARSED over an extract run would let an approve post entries that the finalize of
    # the run then overwrites. An active extract run gives 409 with its id. A classify run writes answers of rows, not
    # source facts, so the confirmation passes during it (#2994).
    active_run = await get_active_run(db, statement.id)
    if active_run is not None and active_run.kind is RunKind.EXTRACT:
        raise ActiveRunExists(active_run.id)
    if statement.status is BankStatementStatus.PARSING:
        raise ValidationFailedError("Statement is parsing again. Reload the statement before confirming its envelope.")
    if statement.current_extraction_result_id is None:
        raise ValidationFailedError("Statement has no current source result; reparse before confirming its envelope")

    source_record = await _load_owned_source_record(db, statement)
    if source_record is None:
        raise ValidationFailedError("Statement current source result is unavailable")
    if command.source_result_digest != source_record.content_digest:
        raise ValidationFailedError("Command does not match the current source result digest")
    source_result = StatementExtractionResult.from_payload(source_record.payload)
    if source_result.content_digest != command.source_result_digest:
        raise ValidationFailedError("Current source result identity is invalid")
    promoted = await is_source_result_promoted_authoritative(db, user_id=user_id, source_result=source_result)
    if not supports_reviewed_statement_envelope(source_result, promoted_authoritative=promoted):
        raise ValidationFailedError("Current source result cannot be confirmed with a cash statement envelope")
    _validate_command_against_source(command, source_result)
    institution = source_result.institution or command.institution

    account = await get_owned_account_or_none(db, user_id=user_id, account_id=command.account_id)
    if account is None or not account.is_active or account.type not in (AccountType.ASSET, AccountType.LIABILITY):
        raise ValidationFailedError("A user-owned active asset or liability custody account is required")
    if account.currency.strip().upper() != command.currency:
        raise ValidationFailedError("Custody account currency must match the confirmed statement currency")
    if source_result.source_type is StatementSourceType.BANK and institution and source_result.account_last4:
        await resolve_bank_custody_account(
            db,
            user_id=user_id,
            institution=institution,
            account_last4=source_result.account_last4,
            currency=command.currency,
            account_id=account.id,
            account_type=account.type,
        )

    existing = (
        await db.execute(
            select(ReviewedStatementEnvelope).where(
                ReviewedStatementEnvelope.user_id == user_id,
                ReviewedStatementEnvelope.statement_id == statement.id,
                ReviewedStatementEnvelope.command_digest == command.digest,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        # The replay of an applied command returns its envelope. The apply step skips a statement whose review ended.
        _apply_envelope_to_statement(statement, existing)
        if statement.status not in _REVIEW_ENDED_STATUSES:
            await _resolve_statement_transaction_currencies(
                db, statement=statement, source_result=source_result, user_id=user_id, currency=existing.currency
            )
        await db.flush()
        return existing
    if statement.status in _REVIEW_ENDED_STATUSES:
        raise ReviewedStatementEnvelopeConflict(
            "The review of this statement ended. Reject it if it is approved, then reparse it, "
            "before you confirm its source."
        )

    if (await current_reviewed_statement_envelope(db, user_id=user_id, statement_id=statement.id)) is not None:
        raise ReviewedStatementEnvelopeConflict(
            "A different reviewed envelope already confirms this source result; reparse before replacing it"
        )
    previous = (
        await db.execute(
            select(ReviewedStatementEnvelope)
            .where(ReviewedStatementEnvelope.user_id == user_id, ReviewedStatementEnvelope.statement_id == statement.id)
            .order_by(desc(ReviewedStatementEnvelope.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()

    source_parent = await trace_emitter.repository.get(TraceScope.tenant(user_id), source_record.source_trace_record_id)
    if source_parent is None:
        raise ValidationFailedError("Current source result audit anchor is unavailable")
    trace_records = await trace_emitter.emit_after_earlier(
        partial(
            _build_review_trace_records,
            user_id=user_id,
            statement_id=statement.id,
            source_result=source_result,
            command=command,
            source_parent=source_parent,
            occurred_at=datetime.now(UTC),
        )
    )

    envelope = ReviewedStatementEnvelope(
        user_id=user_id,
        statement_id=statement.id,
        source_result_id=source_record.id,
        account_id=account.id,
        currency=command.currency,
        period_start=command.period_start,
        period_end=command.period_end,
        opening_balance=command.opening_balance,
        closing_balance=command.closing_balance,
        rationale=command.rationale,
        institution=command.institution,
        command_digest=command.digest,
        review_trace_record_id=trace_records[-1].record_id,
        supersedes_id=previous.id if previous is not None else None,
        created_at=datetime.now(UTC),
    )
    db.add(envelope)
    _apply_envelope_to_statement(statement, envelope)
    await _resolve_statement_transaction_currencies(
        db, statement=statement, source_result=source_result, user_id=user_id, currency=envelope.currency
    )
    await db.flush()
    return envelope


def _validate_command_against_source(
    command: ReviewedStatementEnvelopeCommand, source_result: StatementExtractionResult
) -> None:
    if source_result.evidence_type not in (
        StatementEvidenceType.TRANSACTION_LEDGER,
        StatementEvidenceType.POSITION_SNAPSHOT,
    ):
        raise ValidationFailedError(
            "Only transaction-ledger or position-snapshot sources accept an envelope confirmation"
        )
    if source_result.institution is None and command.institution is None:
        raise ValidationFailedError(
            "The source states no institution. The confirmation must state the institution of the statement."
        )
    # The command never replaces an institution that the source states.
    if None not in (source_result.institution, command.institution) and (
        command.institution != source_result.institution
    ):
        raise ValidationFailedError("Confirmed institution must match the declared source fact")
    declared: dict[str, object] = {
        "currency": source_result.statement_currency,
        "period_start": source_result.period_start,
        "period_end": source_result.period_end,
    }
    if len(source_result.balances) == 1:
        bal = source_result.balances[0]
        declared.update(
            currency=source_result.statement_currency or bal.currency,
            opening_balance=bal.opening,
            closing_balance=bal.closing,
        )
    for name, value in declared.items():
        if value is not None and getattr(command, name) != value:
            raise ValidationFailedError(f"Confirmed {name} must match the declared source fact")
    if source_result.evidence_type is StatementEvidenceType.TRANSACTION_LEDGER:
        if any(txn.currency is not None and txn.currency != command.currency for txn in source_result.transactions):
            raise ValidationFailedError("Every transaction currency must match the confirmed statement currency")
        net = sum(
            (txn.amount if txn.direction == "IN" else -txn.amount for txn in source_result.transactions),
            start=Decimal("0"),
        )
        if command.opening_balance + net != command.closing_balance:
            raise ValidationFailedError("Confirmed opening balance plus source transactions must equal closing balance")


def _build_review_trace_records(
    supersedes: Mapping[TraceLineage, UUID | None],
    *,
    user_id: UUID,
    statement_id: UUID,
    source_result: StatementExtractionResult,
    command: ReviewedStatementEnvelopeCommand,
    source_parent: TraceRecord,
    occurred_at: datetime,
) -> tuple[TraceRecord, ...]:
    execution_id = f"statement:{statement_id}:reviewed-envelope:{command.digest}"
    target = VersionedTraceRef("reviewed_statement_envelope", str(source_result.result_id), command.digest)
    scope = TraceScope.tenant(user_id)
    operator = TraceRecord.observation(
        scope=scope,
        target=target,
        target_class=TraceTargetClass.FINANCIAL,
        assertion=VersionedTraceRef("review", "operator-envelope-confirmation", "1"),
        authority=_authority(
            tier="CODE-LED", proof_kind="exact", provenance="manual", execution_stage="manual.adjudication"
        ),
        result=TraceResult.PASS,
        execution_id=execution_id,
        evidence_manifest_digest=source_result.content_digest,
        occurred_at=occurred_at,
        score=Ratio(Decimal("1")),
        reason_code="reviewed_envelope_operator_confirmed",
    )
    invariant = TraceRecord.observation(
        scope=scope,
        target=target,
        target_class=TraceTargetClass.FINANCIAL,
        assertion=VersionedTraceRef("invariant", "reviewed-envelope-command-validation", "1"),
        authority=_authority(
            tier="CODE-ONLY", proof_kind="exact", provenance="deterministic", execution_stage="product.runtime"
        ),
        result=TraceResult.PASS,
        execution_id=execution_id,
        evidence_manifest_digest=command.digest,
        occurred_at=occurred_at,
        score=Ratio(Decimal("1")),
        reason_code="reviewed_envelope_invariants_satisfied",
    )
    guard_policy, decision_policy = ReviewedEnvelopeInvariantTracePolicy(), ReviewedEnvelopeDecisionTracePolicy()
    guard = TraceRecord.decision(
        scope=scope,
        target=target,
        policy=guard_policy,
        execution_id=execution_id,
        occurred_at=occurred_at,
        parents=(invariant,),
        supersedes_id=supersedes.get(TraceLineage.from_refs(target, guard_policy.assertion)),
    )
    decision = TraceRecord.decision(
        scope=scope,
        target=target,
        policy=decision_policy,
        execution_id=execution_id,
        occurred_at=occurred_at,
        parents=(source_parent, operator, guard),
        supersedes_id=supersedes.get(TraceLineage.from_refs(target, decision_policy.assertion)),
    )
    return operator, invariant, guard, decision
