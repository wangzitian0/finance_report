from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from src.audit import (
    SqlTraceRecordRepository,
    TraceDecisionPolicyRegistry,
    TraceEmitter,
    TraceRecord,
    TraceRecordPersistenceError,
    TraceScope,
)
from src.audit.orm import TraceRecordParentRow, TraceRecordRow
from tests.audit.trace.conftest import SqlStatements, decision as _dec, decision_policy, observation
from tests.query_budget import capture_sql_with_params

pytestmark = pytest.mark.asyncio


def _causal_set(scope: TraceScope, count: int, *, policy) -> list[TraceRecord]:
    records: list[TraceRecord] = []
    for index in range(count):
        parent = observation(scope=scope, target_id=f"subject-{index}")
        records.extend((parent, _dec([parent], policy=policy)))
    return records


async def test_audit_trace_record_9_batch_failures_and_head_chunks(db) -> None:
    policy = decision_policy()
    registry = TraceDecisionPolicyRegistry((policy,))
    repository = SqlTraceRecordRepository(db, registry)
    scope = TraceScope.tenant(uuid4())
    parent = observation(scope=scope)
    head = TraceRecord.decision(
        scope=scope,
        target=parent.target,
        policy=policy,
        execution_id=parent.execution_id,
        occurred_at=parent.occurred_at,
        parents=[parent],
    )
    await repository.append_many([parent, head])

    other_parent = observation(scope=scope, execution_id="execution-2")
    fork = TraceRecord.decision(
        scope=scope,
        target=parent.target,
        policy=policy,
        execution_id=other_parent.execution_id,
        occurred_at=other_parent.occurred_at,
        parents=[other_parent],
    )
    unrelated = observation(scope=scope, target_id="unrelated")
    with pytest.raises(TraceRecordPersistenceError, match="must supersede"):
        await repository.append_many([unrelated, other_parent, fork])
    assert (
        await db.scalar(select(func.count()).select_from(TraceRecordRow).where(TraceRecordRow.scope_id == scope.id))
        == 2
    )
    assert all((scope, r.record_id) not in repository._cache for r in (unrelated, other_parent, fork))

    fresh = observation(scope=scope, target_id="fresh", execution_id="execution-3")
    d1 = TraceRecord.decision(
        scope=scope,
        target=fresh.target,
        policy=policy,
        execution_id=fresh.execution_id,
        occurred_at=fresh.occurred_at,
        parents=[fresh],
    )
    d2 = TraceRecord.decision(
        scope=scope,
        target=fresh.target,
        policy=policy,
        execution_id=fresh.execution_id,
        occurred_at=fresh.occurred_at.replace(microsecond=9),
        parents=[fresh],
    )
    with pytest.raises(TraceRecordPersistenceError, match="must supersede"):
        await repository.append_many([fresh, d1, d2])
    assert (scope, fresh.record_id) not in repository._cache

    p_unreg = observation(scope=scope, target_id="unreg")
    d_unreg = TraceRecord.decision(
        scope=scope,
        target=p_unreg.target,
        policy=policy,
        execution_id=p_unreg.execution_id,
        occurred_at=p_unreg.occurred_at,
        parents=[p_unreg],
    )
    for repo_case, recs, match in (
        (repository, [d_unreg, p_unreg], "parent is missing"),
        (SqlTraceRecordRepository(db), [p_unreg, d_unreg], "no registered"),
    ):
        with pytest.raises(TraceRecordPersistenceError, match=match):
            await repo_case.append_many(recs)
    db.info.clear()
    await SqlTraceRecordRepository(db).append(p_unreg)
    await SqlTraceRecordRepository(db).append(
        observation(
            scope=scope,
            target_id="unreg",
            target_version="v2",
            assertion_version="v2",
            supersedes_id=p_unreg.record_id,
            score="0.5",
        )
    )
    with pytest.raises(TraceRecordPersistenceError, match="current parent"):
        await SqlTraceRecordRepository(db, registry).append_many([d_unreg])

    db.info.clear()
    corrupt_repo = SqlTraceRecordRepository(db, registry)
    with (
        patch.object(corrupt_repo, "_restore", AsyncMock(side_effect=RuntimeError("row is corrupt"))),
        pytest.raises(TraceRecordPersistenceError, match="TraceRecord read failed: row is corrupt"),
    ):
        await corrupt_repo.append_many([p_unreg])

    db.info.clear()
    flush_scope, flush_repo = TraceScope.tenant(uuid4()), SqlTraceRecordRepository(db, registry)
    flush_fail_records = _causal_set(flush_scope, 2, policy=policy)
    with (
        patch.object(db, "flush", AsyncMock(side_effect=SQLAlchemyError("insert refused"))),
        pytest.raises(TraceRecordPersistenceError, match="insert refused"),
    ):
        await flush_repo.append_many(flush_fail_records)
    assert (
        all(
            (flush_scope, r.record_id) not in flush_repo._cache
            and (flush_scope, r.record_id) not in flush_repo._ancestry_cache
            and (flush_scope, r.record_id) not in flush_repo._lineage_head_cache
            for r in flush_fail_records
        )
        and not flush_repo._decision_head_cache
    )

    chunk_scope = TraceScope.tenant(uuid4())
    chunk_records = _causal_set(chunk_scope, 5, policy=policy)
    await repository.append_many(chunk_records)
    decisions, absent = (
        [r for r in chunk_records if r.record_type.value == "decision"],
        observation(scope=chunk_scope, target_id="absent").lineage,
    )
    with patch("src.audit.extension.trace_repository._READ_CHUNK_SIZE", 2), SqlStatements(db) as chunked:
        found = await repository.lineages_with_decision_head(chunk_scope, [*(d.lineage for d in decisions), absent])
    assert (found, len(chunked.texts), await repository.lineages_with_decision_head(chunk_scope, [])) == (
        {d.lineage for d in decisions},
        3,
        set(),
    )

    ambiguous_db = AsyncMock(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [("financial_fact", "x", "promotion", "y")] * 2))
    )
    with pytest.raises(TraceRecordPersistenceError, match="ambiguous physical"):
        await SqlTraceRecordRepository(ambiguous_db).lineages_with_decision_head(chunk_scope, [absent])
