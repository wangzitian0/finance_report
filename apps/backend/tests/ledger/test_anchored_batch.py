from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType, TraceDecisionPolicyRegistry, TraceEmitter
from src.audit.extension.trace_repository import SqlTraceRecordRepository
from src.ledger import (
    PROCESSING_ACCOUNT_CODE,
    AccountType,
    AnchoredJournalCommand,
    DecisionAnchor,
    DecisionAnchorError,
    Direction,
    JournalEntryStatus,
    submit_anchored_journal_entries,
    submit_anchored_journal_entry,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.ledger.base.decision_anchor import journal_command_target
from src.ledger.base.validators import ValidationError
from src.ledger.extension import anchored_posting
from src.ledger.extension.repository import post_journal_entries
from tests.ledger._ledger_helpers import (
    _Policy,
    _TraceRepository,
    _decision_records,
    lines_pair,
    make_account,
)
from tests.query_budget import capture_sql

pytestmark = pytest.mark.asyncio
ENTRY_DATE = date(2026, 7, 18)


async def _accounts(db: AsyncSession, user_id: UUID, *, debit_code: str | None = None) -> tuple[Account, Account]:
    return (
        await make_account(db, user_id, f"batch cash {uuid4()}", AccountType.ASSET, code=debit_code),
        await make_account(db, user_id, f"batch income {uuid4()}", AccountType.INCOME),
    )


async def _commands(
    db: AsyncSession,
    user_id: UUID,
    count: int,
    *,
    accounts: tuple[Account, Account] | None = None,
    source_type: JournalEntrySourceType = JournalEntrySourceType.AUTO_PARSED,
    post_immediately: bool = True,
    repository: SqlTraceRecordRepository | None = None,
) -> tuple[list[AnchoredJournalCommand], SqlTraceRecordRepository]:
    debit, credit = accounts or await _accounts(db, user_id)
    repository = repository or SqlTraceRecordRepository(db, TraceDecisionPolicyRegistry((_Policy(),)))
    commands: list[AnchoredJournalCommand] = []
    for index in range(count):
        source_id = uuid4()
        lines_data = lines_pair(debit.id, credit.id, Decimal("10.00") + index)
        memo = f"Batch command {index}"
        source_identity = f"statement-transaction:{source_id}"
        target = journal_command_target(
            entry_date=ENTRY_DATE,
            memo=memo,
            lines_data=lines_data,
            base_currency="SGD",
            source_identity=source_identity,
        )
        obs, dec = _decision_records(user_id=user_id, target=target)
        await TraceEmitter(repository).emit_many((obs, dec))
        commands.append(
            AnchoredJournalCommand.from_mappings(
                entry_date=ENTRY_DATE,
                memo=memo,
                lines_data=lines_data,
                base_currency="SGD",
                source_type=source_type,
                source_id=source_id,
                source_identity=source_identity,
                decision_anchor=DecisionAnchor.from_record(dec),
                post_immediately=post_immediately,
            )
        )
    return commands, repository


async def test_batch_idempotency_conflict_and_atomicity(db, test_user) -> None:
    commands, repository = await _commands(db, test_user.id, 3)
    mismatched = replace(commands[1], decision_anchor=commands[0].decision_anchor)
    with pytest.raises(DecisionAnchorError, match="target"):
        await submit_anchored_journal_entries(
            db,
            user_id=test_user.id,
            commands=[commands[0], mismatched, commands[2]],
            base_currency="SGD",
            trace_repository=repository,
        )
    assert await db.scalar(select(func.count()).select_from(JournalEntry)) == 0

    first = await submit_anchored_journal_entries(
        db, user_id=test_user.id, commands=commands, base_currency="SGD", trace_repository=repository
    )
    again = await submit_anchored_journal_entries(
        db, user_id=test_user.id, commands=commands, base_currency="SGD", trace_repository=repository
    )
    assert [e.id for e in again] == [e.id for e in first] and await db.scalar(
        select(func.count()).select_from(JournalEntry)
    ) == 3

    cmd = commands[0]
    target = journal_command_target(
        entry_date=ENTRY_DATE,
        memo=cmd.memo,
        lines_data=cmd.lines_data,
        base_currency="SGD",
        source_identity=cmd.source_identity,
    )
    replacement = _decision_records(user_id=test_user.id, target=target, execution_id="replacement")[-1]
    with pytest.raises(DecisionAnchorError, match="different decision already owns"):
        await submit_anchored_journal_entries(
            db,
            user_id=test_user.id,
            commands=[replace(cmd, decision_anchor=DecisionAnchor.from_record(replacement))],
            base_currency="SGD",
            trace_repository=_TraceRepository((replacement,), current=replacement),
        )
    assert await db.scalar(select(func.count()).select_from(JournalEntry)) == 3
