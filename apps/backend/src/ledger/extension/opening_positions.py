"""Persist and project starting stock under exact ledger authority."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import Select, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.audit import (
    DeclarativeTracePolicy,
    JournalEntrySourceType,
    TraceAuthorityProfile,
    TraceCausality,
    TraceDecisionOutcome,
    TraceDecisionPolicyRegistry,
    TraceDecisionRef,
    TraceEmitter,
    TraceLineage,
    TraceRecord,
    TraceResult,
    TraceScope,
    TraceTargetClass,
    VersionedTraceRef,
    canonical_json_digest,
    current_authoritative_trace_decisions,
    text_digest,
    trace_decision_projection,
)
from src.audit.extension.trace_repository import SqlTraceRecordRepository
from src.ledger.base.opening import OpeningPosition
from src.ledger.orm.account import AccountType
from src.ledger.orm.journal import (
    Direction,
    JournalEntry,
    JournalEntryAuthorityState,
    JournalEntryStatus,
    JournalLine,
)
from src.ledger.orm.opening_position import OpeningPositionRecord


@dataclass(frozen=True, slots=True)
class OpeningPositionPolicy(DeclarativeTracePolicy):
    assertion: VersionedTraceRef = field(
        default_factory=lambda: VersionedTraceRef("ledger_opening_position", "initialized", "1")
    )
    authority: TraceAuthorityProfile = field(
        default_factory=lambda: TraceAuthorityProfile(
            package="ledger",
            tier="CODE-ONLY",
            proof_kind="exact",
            provenance="deterministic",
            execution_stage="product.runtime",
            assertion_owner_digest=text_digest("ledger-opening-position-v1"),
            producer_version="1",
        )
    )
    causality: TraceCausality = TraceCausality.MANIFEST

    def fold(self, parents: Sequence[TraceRecord]) -> TraceDecisionOutcome:
        inputs = [p for p in parents if p.assertion == VersionedTraceRef("ledger_opening_input", "starting-stock", "1")]
        sources = [p for p in parents if p not in inputs]
        valid = (
            len(inputs) == 1
            and inputs[0].result is TraceResult.PASS
            and len(sources) <= 1
            and all(
                p.result is TraceResult.AUTHORITATIVE and p.target_class is TraceTargetClass.FINANCIAL for p in sources
            )
        )
        return TraceDecisionOutcome(
            TraceResult.AUTHORITATIVE if valid else TraceResult.REJECTED,
            "opening_position_initialized" if valid else "opening_position_invalid",
        )


def position_digest(
    *,
    account_id: UUID,
    effective_date: date,
    amount: Decimal,
    currency: str,
    fx_rate: Decimal | None,
    journal_entry_id: UUID | None,
    source_decision_id: UUID | None,
) -> str:
    payload = {
        "account_id": str(account_id),
        "effective_date": effective_date.isoformat(),
        "amount": str(amount.normalize()),
        "currency": currency,
        "fx_rate": str(fx_rate.normalize()) if fx_rate is not None else None,
        "journal_entry_id": str(journal_entry_id) if journal_entry_id else None,
        "source_decision_id": str(source_decision_id) if source_decision_id else None,
    }
    return canonical_json_digest(payload)


async def record_opening_position(
    db: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    effective_date: date,
    amount: Decimal,
    currency: str,
    fx_rate: Decimal | None,
    journal_entry_id: UUID | None,
    source_decision_id: UUID | None = None,
    trace_emitter: TraceEmitter | None = None,
) -> OpeningPositionRecord:
    digest = position_digest(
        account_id=account_id,
        effective_date=effective_date,
        amount=amount,
        currency=currency,
        fx_rate=fx_rate,
        journal_entry_id=journal_entry_id,
        source_decision_id=source_decision_id,
    )
    policy = OpeningPositionPolicy()
    target = VersionedTraceRef("opening_position", str(account_id), digest)
    scope = TraceScope.tenant(user_id)
    now = datetime.now(UTC)
    observation = TraceRecord.observation(
        scope=scope,
        target=target,
        target_class=TraceTargetClass.FINANCIAL,
        assertion=VersionedTraceRef("ledger_opening_input", "starting-stock", "1"),
        authority=policy.authority,
        result=TraceResult.PASS,
        execution_id=f"opening-position:{account_id}:{digest}",
        evidence_manifest_digest=digest,
        occurred_at=now,
        reason_code="opening_position_materialized",
        score=None,
    )
    emitter = trace_emitter or TraceEmitter(SqlTraceRecordRepository(db, TraceDecisionPolicyRegistry((policy,))))
    repository = emitter.repository
    parents = [observation]
    if source_decision_id is not None:
        if trace_emitter is None:
            raise ValueError("Source-backed opening requires a composed trace emitter")
        source = await repository.get(scope, source_decision_id)
        if source is None or source.result is not TraceResult.AUTHORITATIVE:
            raise ValueError("Opening source decision is not authoritative")
        parents.append(source)
    previous = await repository.decision_head(scope, TraceLineage.from_refs(target, policy.assertion))
    decision = TraceRecord.decision(
        scope=scope,
        target=target,
        policy=policy,
        execution_id=observation.execution_id,
        occurred_at=now,
        parents=parents,
        supersedes_id=previous.record.record_id if previous else None,
    )
    await emitter.emit_many((observation, decision))
    versions = (
        (await db.execute(select(OpeningPositionRecord.version).where(OpeningPositionRecord.account_id == account_id)))
        .scalars()
        .all()
    )
    record = OpeningPositionRecord(
        user_id=user_id,
        account_id=account_id,
        version=max(versions, default=0) + 1,
        effective_date=effective_date,
        amount=amount,
        currency=currency,
        fx_rate=fx_rate,
        journal_entry_id=journal_entry_id,
        decision_id=decision.record_id,
        source_decision_id=source_decision_id,
        content_digest=digest,
    )
    db.add(record)
    await db.flush()
    return record


_SYSTEM_OPENING_TARGET_PREFIX = "ledger-system:opening-balance:"


def _historical_opening_entries(*, user_id: UUID, as_of: date, excluded_entry_ids: set[UUID]) -> Select:
    """Select the opening entries of the book, and those whose decision is a system opening-balance journal command.

    The decision must still be current: the caller keeps only entries whose anchor is in the
    current-authority read. An entry of the book follows from the statement rows and names no decision.
    """
    decisions = trace_decision_projection(TraceScope.tenant(user_id)).subquery("opening_command_decisions")
    anchored = (
        select(JournalEntry.id)
        .join(decisions, decisions.c.decision_id == JournalEntry.decision_anchor_id)
        .where(JournalEntry.user_id == user_id)
        .where(JournalEntry.decision_authority_state == JournalEntryAuthorityState.ANCHORED)
        .where(decisions.c.assertion_kind == "ledger_system_command")
        .where(decisions.c.target_id.startswith(_SYSTEM_OPENING_TARGET_PREFIX, autoescape=True))
    )
    of_book = (
        select(JournalEntry.id)
        .join(JournalLine, JournalLine.journal_entry_id == JournalEntry.id)
        .where(JournalEntry.user_id == user_id, JournalEntry.source_type == JournalEntrySourceType.BOOK)
        .where(JournalLine.event_type == "opening_balance")
    )
    query = select(JournalEntry).where(
        JournalEntry.id.in_(union_all(anchored, of_book)),
        JournalEntry.entry_date <= as_of,
        JournalEntry.status.in_([JournalEntryStatus.POSTED, JournalEntryStatus.RECONCILED]),
    )
    if excluded_entry_ids:
        query = query.where(JournalEntry.id.not_in(excluded_entry_ids))
    return query


async def list_opening_positions(db: AsyncSession, *, user_id: UUID, as_of: date) -> tuple[OpeningPosition, ...]:
    """Read exact current starting-stock evidence, including historical anchored commands.

    Facts with stale source authority are returned as unproven, never silently
    accepted as a trustworthy starting balance. Voided entries are not positions.
    The current-authority read covers only the decisions of these facts (#2602).
    """
    records = (
        (
            await db.execute(
                select(OpeningPositionRecord)
                .where(OpeningPositionRecord.user_id == user_id, OpeningPositionRecord.effective_date <= as_of)
                .order_by(OpeningPositionRecord.version.desc())
            )
        )
        .scalars()
        .all()
    )
    latest_records = []
    seen = set()
    for row in records:
        if row.account_id in seen:
            continue
        # A voided latest version ends that account's initialized position. Do
        # not resurrect an older version or an older legacy journal fallback.
        seen.add(row.account_id)
        latest_records.append(row)
    entry_ids = {row.journal_entry_id for row in latest_records if row.journal_entry_id}
    # One statement reads the journal entries of all latest records (#2583).
    record_entries = (
        {
            entry.id: entry
            for entry in (await db.execute(select(JournalEntry).where(JournalEntry.id.in_(entry_ids)))).scalars()
        }
        if entry_ids
        else {}
    )
    # Existing system opening operations are already immutable evidence. Project
    # them without modifying old facts or trusting a user-editable memo/tag.
    # Only an entry anchored to a system opening-balance decision can give a position,
    # so the query reads only those entries, not every anchored entry (#2583).
    entries: Sequence[JournalEntry] = (
        (
            await db.execute(
                _historical_opening_entries(user_id=user_id, as_of=as_of, excluded_entry_ids=entry_ids).options(
                    selectinload(JournalEntry.lines).selectinload(JournalLine.account)
                )
            )
        )
        .scalars()
        .all()
    )
    authorities = await current_authoritative_trace_decisions(
        db,
        TraceScope.tenant(user_id),
        {
            *(row.decision_id for row in latest_records),
            *(row.source_decision_id for row in latest_records if row.source_decision_id is not None),
            *(
                entry.decision_anchor_id
                for entry in (*record_entries.values(), *entries)
                if entry.decision_anchor_id is not None
            ),
        },
    )
    positions = []
    for row in latest_records:
        journal_current = True
        if row.journal_entry_id:
            entry = record_entries.get(row.journal_entry_id)
            if entry is not None and entry.status == JournalEntryStatus.VOID:
                continue
            journal_current = (
                entry is not None
                and entry.user_id == user_id
                and entry.status in (JournalEntryStatus.POSTED, JournalEntryStatus.RECONCILED)
                and entry.decision_anchor_id in authorities
            )
        evidence = authorities.get(row.decision_id)
        digest = position_digest(
            account_id=row.account_id,
            effective_date=row.effective_date,
            amount=row.amount,
            currency=row.currency,
            fx_rate=row.fx_rate,
            journal_entry_id=row.journal_entry_id,
            source_decision_id=row.source_decision_id,
        )
        valid = (
            journal_current
            and evidence is not None
            and evidence.assertion_kind == "ledger_opening_position"
            and evidence.assertion_id == "initialized"
            and evidence.assertion_version == "1"
            and evidence.target_kind == "opening_position"
            and evidence.target_id == str(row.account_id)
            and evidence.target_version == digest == row.content_digest
        )
        if row.source_decision_id is not None and row.source_decision_id not in authorities:
            valid = False
        decision = (
            TraceDecisionRef(
                row.decision_id,
                VersionedTraceRef("opening_position", str(row.account_id), digest),
                OpeningPositionPolicy().assertion,
            )
            if valid
            else None
        )
        source_evidence = authorities.get(row.source_decision_id) if valid and row.source_decision_id else None
        source_decision = (
            TraceDecisionRef(
                row.source_decision_id,
                VersionedTraceRef(
                    source_evidence.target_kind, source_evidence.target_id, source_evidence.target_version
                ),
                VersionedTraceRef(
                    source_evidence.assertion_kind, source_evidence.assertion_id, source_evidence.assertion_version
                ),
            )
            if source_evidence is not None and row.source_decision_id is not None
            else None
        )
        positions.append(
            OpeningPosition(
                row.account_id,
                row.effective_date,
                row.amount,
                row.currency,
                row.fx_rate,
                row.journal_entry_id,
                decision,
                "authoritative" if valid else "unproven",
                None if valid else "opening_authority_not_current",
                source_decision,
            )
        )
    for historical_entry in entries:
        if historical_entry.id in entry_ids:
            continue
        if historical_entry.source_type is JournalEntrySourceType.BOOK:
            positions += [
                OpeningPosition(
                    line.account_id,
                    historical_entry.entry_date,
                    line.amount if (line.direction is Direction.DEBIT) == (kind is AccountType.ASSET) else -line.amount,
                    line.currency,
                    line.fx_rate,
                    historical_entry.id,
                    None,
                )
                for line in historical_entry.lines
                for kind in [line.account.type]
                if kind in (AccountType.ASSET, AccountType.LIABILITY)
            ]
            continue
        if historical_entry.decision_anchor_id is None:
            continue
        # The query selected system opening-balance decisions; only a current one gives a position.
        evidence = authorities.get(historical_entry.decision_anchor_id)
        if evidence is None:
            continue
        for line in historical_entry.lines:
            acct = line.account
            if acct.user_id != user_id or acct.is_system or acct.id in seen:
                continue
            normal = Direction.DEBIT if acct.type in (AccountType.ASSET, AccountType.EXPENSE) else Direction.CREDIT
            amount = line.amount if line.direction == normal else -line.amount
            decision = TraceDecisionRef(
                historical_entry.decision_anchor_id,
                VersionedTraceRef(evidence.target_kind, evidence.target_id, evidence.target_version),
                VersionedTraceRef(evidence.assertion_kind, evidence.assertion_id, evidence.assertion_version),
            )
            positions.append(
                OpeningPosition(
                    acct.id,
                    historical_entry.entry_date,
                    amount,
                    line.currency,
                    line.fx_rate,
                    historical_entry.id,
                    decision,
                )
            )
            seen.add(acct.id)
    return tuple(positions)


async def has_opening_position_journal(db: AsyncSession, *, user_id: UUID, journal_entry_id: UUID) -> bool:
    """Return True when an OpeningPositionRecord points at the given journal entry."""
    return (
        await db.scalar(
            select(OpeningPositionRecord.id)
            .where(OpeningPositionRecord.user_id == user_id, OpeningPositionRecord.journal_entry_id == journal_entry_id)
            .limit(1)
        )
    ) is not None
