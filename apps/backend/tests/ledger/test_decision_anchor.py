from __future__ import annotations

import ast
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import Result, Select, event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session

from src.audit import (
    JournalEntrySourceType,
    TraceAuthorityProfile,
    TraceCausality,
    TraceDecisionOutcome,
    TraceDecisionPolicyRegistry,
    TraceDecisionRef,
    TraceEmitter,
    TraceRecord,
    TraceResult,
    TraceScope,
    TraceTargetClass,
    VersionedTraceRef,
    trace_decision_projection,
)
from src.audit.extension.trace_repository import SqlTraceRecordRepository
from src.audit.money import Currency
from src.config import settings
from src.ledger import (
    AccountType,
    DecisionAnchor,
    DecisionAnchorError,
    Direction,
    JournalEntryAuthorityState,
    ResolvedJournalContribution,
    current_anchored_journal_entries,
    ledger_trace_policy_registry,
    list_journal_contributions,
    submit_anchored_journal_entry,
    worst_confidence_tier,
)
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.ledger.base.decision_anchor import journal_command_target
from src.ledger.base.validators import ValidationError
from src.ledger.extension import anchored_posting
from src.ledger.extension.anchored_posting import (
    AnchoredJournalCommand,
    ManualJournalAttestationPolicy,
    SystemJournalCommandPolicy,
    validate_decision_anchor,
)
from src.ledger.extension.opening_positions import OpeningPositionPolicy
from src.platform import BASE_CURRENCY_KEY
from src.platform.orm.app_config import AppConfig
from src.reconciliation.extension.reviewed_disposition import _find_existing_entry
from tests.ledger._ledger_helpers import _Policy, _TraceRepository, _decision_records, lines_pair, make_account


async def _seed_anchored(
    db: AsyncSession, user_id: UUID, memo: str, amount: str = "100.00", execution_id: str = "test-decision-anchor"
):
    debit = await make_account(db, user_id, f"{memo} cash {uuid4()}", AccountType.ASSET)
    credit = await make_account(db, user_id, f"{memo} income {uuid4()}", AccountType.INCOME)
    source_identity = f"statement-transaction:{uuid4()}"
    lines_data = lines_pair(debit.id, credit.id, amount)
    target = journal_command_target(
        entry_date=date(2026, 7, 18),
        memo=memo,
        lines_data=lines_data,
        base_currency="SGD",
        source_identity=source_identity,
    )
    obs, decision = _decision_records(user_id=user_id, target=target, execution_id=execution_id)
    repository = SqlTraceRecordRepository(db, TraceDecisionPolicyRegistry((_Policy(),)))
    await TraceEmitter(repository).emit_many((obs, decision))
    command = AnchoredJournalCommand.from_mappings(
        entry_date=date(2026, 7, 18),
        memo=memo,
        lines_data=lines_data,
        base_currency="SGD",
        source_type=JournalEntrySourceType.AUTO_PARSED,
        source_id=uuid4(),
        source_identity=source_identity,
        decision_anchor=DecisionAnchor.from_record(decision),
        post_immediately=True,
    )
    return source_identity, target, obs, decision, repository, command


async def test_submit_anchored_journal_entry_idempotent_immutable_and_contributions(
    db: AsyncSession, test_user
) -> None:
    uid = test_user.id
    source_id, target, obs, decision, repository, command = await _seed_anchored(db, uid, "Anchored salary")
    first = await submit_anchored_journal_entry(
        db, user_id=uid, command=command, trace_repository=repository, base_currency="SGD"
    )
    retry = await submit_anchored_journal_entry(
        db, user_id=uid, command=command, trace_repository=repository, base_currency="SGD"
    )
    reclassified = await submit_anchored_journal_entry(
        db,
        user_id=uid,
        command=replace(command, source_type=JournalEntrySourceType.USER_CONFIRMED),
        trace_repository=repository,
        base_currency="SGD",
    )
    assert retry.id == first.id == reclassified.id
    assert first.decision_anchor_id == decision.record_id
    assert first.decision_authority_state is JournalEntryAuthorityState.ANCHORED

    current = list(
        (
            await db.execute(
                current_anchored_journal_entries(user_id=uid, target_kind="journal_command", target_id=source_id)
            )
        ).scalars()
    )
    assert [item.id for item in current] == [first.id]
    assert (
        await db.execute(
            current_anchored_journal_entries(
                user_id=uid, target_kind="journal_command", target_id=f"statement-transaction:{uuid4()}"
            )
        )
    ).scalar_one_or_none() is None
    contributions = await list_journal_contributions(
        db, user_id=uid, start_date=date(2026, 7, 1), end_date=date(2026, 7, 31)
    )
    assert (
        len(contributions) == 1
        and contributions[0].is_authoritative
        and contributions[0].decision_id == decision.record_id
    )

    await db.commit()
    first.decision_anchor_id = uuid4()
    with pytest.raises(IntegrityError):
        await db.commit()
    await db.rollback()

    changed = _decision_records(user_id=uid, target=target, execution_id="replacement")[-1]
    with pytest.raises(DecisionAnchorError, match="source target"):
        await submit_anchored_journal_entry(
            db,
            user_id=uid,
            command=replace(command, decision_anchor=DecisionAnchor.from_record(changed)),
            trace_repository=_TraceRepository((changed,), current=changed),
            base_currency="SGD",
        )

    correction = TraceRecord.observation(
        scope=obs.scope,
        target=VersionedTraceRef(target.kind, target.id, "correction-v2"),
        target_class=TraceTargetClass.FINANCIAL,
        assertion=obs.assertion,
        authority=obs.authority,
        result=TraceResult.PASS,
        execution_id="current-authority-correction",
        evidence_manifest_digest="4" * 64,
        occurred_at=datetime(2026, 7, 18, tzinfo=UTC),
        score=None,
        reason_code="source-evidence-corrected",
        supersedes_id=obs.record_id,
    )
    await repository.append(correction)
    assert (
        list(
            (
                await db.execute(
                    current_anchored_journal_entries(user_id=uid, target_kind="journal_command", target_id=source_id)
                )
            ).scalars()
        )
        == []
    )
