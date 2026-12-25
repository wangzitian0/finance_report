"""Fail-closed TraceRecord writer composed with a repository port."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from src.audit.base.trace import TraceLineage, TraceRecord, TraceRecordType

#: Builds a causal set. It is given, by lineage, the earlier decision that the decision of the set supersedes.
TraceSetBuilder = Callable[[Mapping[TraceLineage, UUID | None]], Sequence[TraceRecord]]


@dataclass(frozen=True, slots=True)
class TraceEmitter:
    repository: Any

    async def emit(self, record: TraceRecord) -> TraceRecord:
        """Return after the repository flushes the append in the caller's UoW."""
        return await self.repository.append(record)

    async def emit_many(self, records: Sequence[TraceRecord]) -> tuple[TraceRecord, ...]:
        """Flush an ordered causal set; any failure must abort the caller's UoW.

        A repository that appends a set with a fixed number of statements (``append_many``) receives the
        whole set. Any other repository receives the records one by one, in order.
        """
        append_many = getattr(type(self.repository), "append_many", None)
        if append_many is not None:
            return tuple(await self.repository.append_many(records))
        emitted: list[TraceRecord] = []
        for record in records:
            emitted.append(await self.emit(record))
        return tuple(emitted)

    async def emit_after_earlier(self, build: TraceSetBuilder) -> tuple[TraceRecord, ...]:
        """Emit a set whose targets another execution may have decided before, as when a removed file comes back.

        The new decision supersedes the earlier one. A decision of the same execution is emitted as it was.
        """
        supersedes: dict[TraceLineage, UUID | None] = {}
        records = build(supersedes)
        for record in records:
            if record.record_type is not TraceRecordType.DECISION:
                continue
            head = await self.repository.decision_head(record.scope, record.lineage)
            if head is not None:
                earlier = head.record
                same = earlier.execution_id == record.execution_id
                supersedes[record.lineage] = earlier.supersedes_id if same else earlier.record_id
        return await self.emit_many(build(supersedes) if any(supersedes.values()) else records)
