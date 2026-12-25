"""Pure statement-source contribution language for package consumers (#1681)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from uuid import UUID

from src.audit import TraceDecisionRef
from src.extraction.base.result import StatementExtractionResult


@dataclass(frozen=True, slots=True)
class ResolvedStatementContribution:
    """One file in the books: its current reading, its days, its accounts and the decision of its parse."""

    statement_id: UUID
    source_result_id: UUID
    source_result: StatementExtractionResult
    effective_period_start: date
    effective_period_end: date
    decision: TraceDecisionRef | None
    source_document_id: UUID | None = None
    account_id: UUID | None = None
    secondary_account_ids: tuple[UUID, ...] = ()

    @property
    def all_account_ids(self) -> tuple[UUID, ...]:
        ids: list[UUID] = []
        if self.account_id is not None:
            ids.append(self.account_id)
        for aid in self.secondary_account_ids:
            if aid not in ids:
                ids.append(aid)
        return tuple(ids)

    @property
    def decision_id(self) -> UUID | None:
        return self.decision.decision_id if self.decision is not None else None

    @property
    def input_refs(self) -> tuple[str, ...]:
        refs = [f"statement_result:{self.source_result_id}"]
        if self.source_document_id is not None:
            refs.append(f"source_document:{self.source_document_id}")
        for aid in self.all_account_ids:
            refs.append(f"account:{aid}")
        return tuple(refs)
