"""State module of a statement run (#2994).

A run moves from requested to running, then to one terminal state. This module is the only code that
changes the state columns of `statement_runs`. Each change is one conditional `UPDATE ... WHERE state IN
(...)` in `_update_runs`. If the UPDATE matches no row, the run left the expected state, for example because
the reaper failed it. The call then raises `StaleRun` and changes nothing. A partial unique index allows one
active run per statement. No advisory lock and no `SELECT ... FOR UPDATE` guard a run.

Each transition writes one TraceRecord observation in the same transaction. Every function flushes and
never commits. The caller commits right after the call and before any model call. The trace repository
holds an advisory lock on the record lineage until that commit.

A TraceRecord has no field for free text, and the audit contract keeps user text out of its fields. The
requested record therefore pins the hints, the actor and the other inputs with a digest. The digest is the
SHA-256 of their canonical JSON, stored in `evidence_manifest_digest`. The immutable run row keeps the
hints verbatim.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, and_, case, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.platform import ConflictError, ValidationFailedError, paginate
from src.audit import (
    SqlTraceRecordRepository,
    TraceAuthorityProfile,
    TraceEmitter,
    TraceRecord,
    TraceResult,
    TraceScope,
    TraceTargetClass,
    VersionedTraceRef,
    canonical_json_digest,
    text_digest,
)
from src.extraction.base.issue_codes import RunDiagnosticsSnapshot, classify_run_failure_code
from src.extraction.base.source_vocabulary import BankStatementStatus
from src.extraction.base.run_vocabulary import (
    ACTIVE_RUN_STATES,
    ERROR_MESSAGE_MAX_LENGTH,
    RunActorKind,
    RunKind,
    RunState,
    RunTrigger,
)
from src.extraction.base.types import RunHints
from src.extraction.extension.prompts.hints import run_prompt_digest
from src.extraction.extension.prompts.statement import PARSING_PROMPT_TEMPLATE_VERSION, hints_apply_to_file_type
from src.extraction.orm.statement_run import StatementRun
from src.extraction.orm.statement_summary import StatementSummary
from src.observability import get_logger

logger = get_logger(__name__)

DEFAULT_STALE_AFTER = timedelta(minutes=5)
HEARTBEAT_LOST = "heartbeat_lost"
CLAIM_TIMEOUT = "claim_timeout"
_SEQ_ATTEMPTS = 3
_TEMPLATE_VERSIONS = {
    RunKind.EXTRACT: PARSING_PROMPT_TEMPLATE_VERSION,
}
_ERROR_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

_TRACE_AUTHORITY = TraceAuthorityProfile(
    package="extraction",
    tier="CODE-ONLY",
    proof_kind="exact",
    provenance="deterministic",
    execution_stage="product.runtime",
    assertion_owner_digest=text_digest("extraction:statement_run:v1"),
    producer_version="1",
)
_TRACE_RESULT = {
    RunState.REQUESTED: TraceResult.PASS,
    RunState.RUNNING: TraceResult.PASS,
    RunState.SUCCEEDED: TraceResult.PASS,
    RunState.FAILED: TraceResult.FAIL,
    RunState.CANCELLED: TraceResult.SKIPPED,
}


class ActiveRunExists(ConflictError, RuntimeError):
    """The statement already has a requested or running run."""

    def __init__(self, active_run_id: UUID) -> None:
        super().__init__(
            "The statement has an active run. Wait for it to end.",
            extra={"active_run_id": str(active_run_id)},
        )
        self.active_run_id = active_run_id


class HintsNotApplicable(ValidationFailedError, RuntimeError):
    """The hints cannot reach a model: a CSV parse sends no prompt."""


class StatementStatusChanged(ConflictError, RuntimeError):
    """The status of the statement is not one that the caller allows. Another transaction changed it."""


class StaleRun(ConflictError, RuntimeError):
    """The run is not in a state that allows the transition. The call changed nothing."""

    def __init__(self, run_id: UUID, to_state: RunState) -> None:
        super().__init__(f"Run {run_id} cannot change to {to_state.value}: it is not in an accepted state")
        self.run_id = run_id
        self.to_state = to_state


def _now() -> datetime:
    return datetime.now(UTC)


async def _update_runs(db: AsyncSession, *where: ColumnElement[bool], **values: object) -> list[StatementRun]:
    """Run the only UPDATE on statement_runs. The WHERE clause holds the state guard."""
    result = await db.execute(
        update(StatementRun)
        .where(*where)
        .values(**values)
        .returning(StatementRun)
        .execution_options(populate_existing=True, synchronize_session=False)
    )
    return sorted(result.scalars(), key=lambda run: (run.requested_at, str(run.id)))


async def _transition(
    db: AsyncSession, *where: ColumnElement[bool], to_state: RunState, **values: object
) -> list[StatementRun]:
    """Change the state of every run that matches, then write one trace record for each."""
    runs = await _update_runs(db, *where, state=to_state, **values)
    if runs:
        await TraceEmitter(SqlTraceRecordRepository(db)).emit_many([_trace_record(run) for run in runs])
        for run in runs:
            _log_transition(run)
    return runs


def _only(runs: list[StatementRun], run_id: UUID, to_state: RunState) -> StatementRun:
    if not runs:
        raise StaleRun(run_id, to_state)
    return runs[0]


def _occurred_at(run: StatementRun) -> datetime:
    """The time of the transition, as the UPDATE wrote it into the row."""
    moment = {
        RunState.REQUESTED: run.requested_at,
        RunState.RUNNING: run.started_at,
    }.get(run.state, run.finished_at)
    assert moment is not None, f"run {run.id} in state {run.state.value} has no transition time"
    return moment


def _reason_code(run: StatementRun) -> str:
    if run.state is RunState.REQUESTED:
        return f"run_requested.{run.actor_kind.value}.{run.trigger.value}"
    if run.state is RunState.FAILED:
        return f"run_failed.{run.error_code}"
    return f"run_{run.state.value}"


def _manifest(run: StatementRun) -> dict[str, object]:
    """The facts that the evidence digest of the record pins. Free error text is not one of them."""
    if run.state is RunState.REQUESTED:
        return {
            "kind": run.kind.value,
            "actor_kind": run.actor_kind.value,
            "trigger": run.trigger.value,
            "seq": run.seq,
            "hints": run.hints,
            "model": run.model,
            "prompt_template_version": run.prompt_template_version,
            "prompt_digest": run.prompt_digest,
            "parent_run_id": str(run.parent_run_id) if run.parent_run_id is not None else None,
        }
    manifest: dict[str, object] = {"state": run.state.value, "run_id": str(run.id)}
    if run.state is RunState.SUCCEEDED:
        manifest["extraction_result_id"] = str(run.extraction_result_id) if run.extraction_result_id else None
        manifest["result_summary_digest"] = (
            canonical_json_digest(run.result_summary) if run.result_summary is not None else None
        )
    if run.state is RunState.FAILED:
        manifest["error_code"] = run.error_code
    return manifest


def _trace_record(run: StatementRun) -> TraceRecord:
    return TraceRecord.observation(
        scope=TraceScope.tenant(run.user_id),
        target=VersionedTraceRef("statement_run", str(run.id), "1"),
        target_class=TraceTargetClass.GENERAL,
        assertion=VersionedTraceRef("statement_run_transition", f"{run.kind.value}.{run.state.value}", "1"),
        authority=_TRACE_AUTHORITY,
        result=_TRACE_RESULT[run.state],
        execution_id=f"statement:{run.statement_id}:run:{run.id}",
        evidence_manifest_digest=canonical_json_digest(_manifest(run)),
        occurred_at=_occurred_at(run),
        score=None,
        reason_code=_reason_code(run),
    )


def _log_transition(run: StatementRun) -> None:
    """Log ids, codes, the hints digest and the keyword count. Hint text never reaches a log."""
    fields: dict[str, object] = {
        "run_id": str(run.id),
        "kind": run.kind.value,
        "state": run.state.value,
        "hints_digest": canonical_json_digest(run.hints),
        "hint_keyword_count": len(run.hints.get("keywords", [])),
    }
    if run.state is RunState.FAILED:
        fields["error_code"] = run.error_code
    logger.info("statement.run.transition", **fields)


async def _next_seq(db: AsyncSession, statement_id: UUID) -> int:
    highest = await db.scalar(
        select(func.coalesce(func.max(StatementRun.seq), 0)).where(StatementRun.statement_id == statement_id)
    )
    return int(highest or 0) + 1


async def lock_statement_for_run(
    db: AsyncSession,
    statement_id: UUID,
    user_id: UUID,
    *,
    allowed: frozenset[BankStatementStatus],
) -> StatementSummary | None:
    """Lock the statement row of the user and return it when its status is in `allowed`, else None.

    The lock comes before the run insert. A caller that sets the status after the run therefore never
    overwrites a status that another transaction committed in between. The lock lasts until the caller
    commits or rolls back.

    The lock is FOR NO KEY UPDATE (`key_share=True`), never FOR UPDATE. The foreign key check of a run insert
    takes FOR KEY SHARE on the statement row. FOR UPDATE would block that check: the route would wait for the
    worker run in the unique index while the worker waited for the statement row, and Postgres would abort
    the worker. Rule: no FOR UPDATE on the statement row before a run insert.
    """
    statement = await db.scalar(
        select(StatementSummary)
        .where(StatementSummary.id == statement_id, StatementSummary.user_id == user_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    return statement if statement is not None and statement.status in allowed else None


async def get_active_run(db: AsyncSession, statement_id: UUID) -> StatementRun | None:
    """Return the requested or running run of the statement, if one exists."""
    return await db.scalar(
        select(StatementRun)
        .where(StatementRun.statement_id == statement_id, StatementRun.state.in_(ACTIVE_RUN_STATES))
        .execution_options(populate_existing=True)
    )


async def active_run_kinds(db: AsyncSession, statement_ids: Sequence[UUID]) -> dict[UUID, RunKind]:
    """Return the kind of the requested or running run of each statement that has one. One query for all ids."""
    if not statement_ids:
        return {}
    rows = await db.execute(
        select(StatementRun.statement_id, StatementRun.kind).where(
            StatementRun.statement_id.in_(statement_ids), StatementRun.state.in_(ACTIVE_RUN_STATES)
        )
    )
    return {statement_id: kind for statement_id, kind in rows}


async def get_latest_run(db: AsyncSession, statement_id: UUID) -> StatementRun | None:
    """Return the run with the highest attempt number of the statement, whatever its state."""
    return await db.scalar(
        select(StatementRun)
        .where(StatementRun.statement_id == statement_id)
        .order_by(StatementRun.seq.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )


@dataclass(frozen=True, slots=True)
class StatementRunRecord:
    """Plain read model of one run for the audit list. The ORM class stays inside the package."""

    id: UUID
    seq: int
    kind: RunKind
    state: RunState
    actor_kind: RunActorKind
    trigger: RunTrigger
    parent_run_id: UUID | None
    hints: RunHints
    model: str | None
    prompt_template_version: str | None
    prompt_digest: str | None
    error_code: str | None
    error_message: str | None
    requested_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    #: How the run ended, from the `outcome` of its result summary. Only a classify run writes one (#3029).
    outcome: str | None = None
    #: Redacted PII-free run diagnostics stored in `result_summary['diagnostics']` (L4).
    diagnostics: RunDiagnosticsSnapshot | None = None


def _to_run_record(run: StatementRun) -> StatementRunRecord:
    names = [
        field.name for field in fields(StatementRunRecord) if field.name not in {"hints", "outcome", "diagnostics"}
    ]
    summary = run.result_summary or {}
    outcome = summary.get("outcome")
    diagnostics = RunDiagnosticsSnapshot.from_dict(summary.get("diagnostics"))
    if run.state is RunState.FAILED and run.error_code:
        if run.error_code in {HEARTBEAT_LOST, CLAIM_TIMEOUT}:
            resolved_failure_code = run.error_code
        else:
            resolved_failure_code = classify_run_failure_code(
                error_type=run.error_code, message=run.error_message or ""
            ).value
        if diagnostics is None:
            diagnostics = RunDiagnosticsSnapshot(failure_code=resolved_failure_code)
        elif diagnostics.failure_code is None:
            diagnostics = RunDiagnosticsSnapshot(
                modality=diagnostics.modality,
                page_count=diagnostics.page_count,
                batch_count=diagnostics.batch_count,
                pass_durations_ms=list(diagnostics.pass_durations_ms),
                expected_closing=diagnostics.expected_closing,
                calculated_closing=diagnostics.calculated_closing,
                balance_gap=diagnostics.balance_gap,
                suspect_row_indices=list(diagnostics.suspect_row_indices),
                rows_not_in_text_indices=list(diagnostics.rows_not_in_text_indices),
                issue_codes=list(diagnostics.issue_codes),
                failure_code=resolved_failure_code,
            )
    return StatementRunRecord(
        **{name: getattr(run, name) for name in names},
        outcome=outcome if isinstance(outcome, str) else None,
        diagnostics=diagnostics,
        # A stored row that the current rules reject must not break the audit list: no validation here.
        hints=RunHints.model_construct(
            keywords=list(run.hints.get("keywords", [])),
            note=run.hints.get("note"),
            target_pages=[
                int(p) for p in (run.hints.get("target_pages") or []) if isinstance(p, int) and not isinstance(p, bool)
            ],
        ),
    )


async def list_runs(db: AsyncSession, statement_id: UUID, user_id: UUID) -> list[StatementRunRecord]:
    """Return the runs of one statement of one user, ordered by attempt number."""
    rows = await db.execute(
        select(StatementRun)
        .where(StatementRun.statement_id == statement_id, StatementRun.user_id == user_id)
        .order_by(StatementRun.seq)
        .execution_options(populate_existing=True)
    )
    return [_to_run_record(run) for run in rows.scalars()]


async def list_runs_page(
    db: AsyncSession, statement_id: UUID, user_id: UUID, *, limit: int, offset: int
) -> tuple[list[StatementRunRecord], int]:
    """Return one paginated slice of statement runs and total count in SQL."""
    rows, total = await paginate(
        db,
        select(StatementRun)
        .where(StatementRun.statement_id == statement_id, StatementRun.user_id == user_id)
        .execution_options(populate_existing=True),
        limit=limit,
        offset=offset,
        order_by=(StatementRun.seq,),
    )
    return [_to_run_record(run) for run in rows], total


async def create_run(
    db: AsyncSession,
    *,
    statement_id: UUID,
    user_id: UUID,
    kind: RunKind,
    actor_kind: RunActorKind,
    trigger: RunTrigger,
    hints: RunHints,
    model: str | None = None,
    prompt_template_version: str | None = None,
    prompt_digest: str | None = None,
    parent_run_id: UUID | None = None,
) -> StatementRun:
    """Insert a requested run with the next attempt number.

    A run that names no prompt version stores the template version of its kind and the digest of its own model
    and hints (`run_prompt_digest`), so a reader recomputes the digest from the stored columns. The digest does not
    name the other inputs of the prompt, such as the institution or the document kind of a parse.

    The partial unique index rejects a second active run. The function then raises `ActiveRunExists`
    with the id of the active run.
    """
    if prompt_template_version is None and prompt_digest is None:
        own_accounts: list[dict[str, str]] = []
        category_table = ""
        if kind is RunKind.CLASSIFY:
            from src.config import settings
            from src.extraction.extension.statement_classification_run import read_own_account_lines
            from src.extraction.extension.statement_validation import resolve_statement_transactions
            from src.reconciliation import (
                CLASSIFICATION_PROMPT_TEMPLATE_VERSION,
                get_few_shot_examples,
                own_account_data,
                rendered_category_table,
            )

            if model is None:
                model = settings.small_model
            prompt_template_version = CLASSIFICATION_PROMPT_TEMPLATE_VERSION
            current_descriptions: list[str] = []
            statement_row = await db.get(StatementSummary, statement_id)
            if statement_row is not None:
                try:
                    current_descriptions = [
                        txn.description for txn in await resolve_statement_transactions(db, statement_row)
                    ]
                except ValueError:
                    current_descriptions = []
            examples = tuple(
                await get_few_shot_examples(
                    db,
                    user_id=user_id,
                    limit=15,
                    current_descriptions=current_descriptions,
                )
            )
            own_accounts = own_account_data(await read_own_account_lines(db, user_id))
            category_table = rendered_category_table()
        else:
            prompt_template_version = _TEMPLATE_VERSIONS[kind]
            examples = ()
        prompt_digest = run_prompt_digest(
            prompt_template_version,
            model,
            hints,
            few_shot_examples=examples,
            own_accounts=own_accounts,
            category_table=category_table,
        )
    requested_at = _now()
    last_error: IntegrityError | None = None
    for _attempt in range(_SEQ_ATTEMPTS):
        run = StatementRun(
            id=uuid4(),
            statement_id=statement_id,
            user_id=user_id,
            seq=await _next_seq(db, statement_id),
            kind=kind,
            state=RunState.REQUESTED,
            actor_kind=actor_kind,
            trigger=trigger,
            parent_run_id=parent_run_id,
            hints=hints.model_dump(mode="json"),
            model=model,
            prompt_template_version=prompt_template_version,
            prompt_digest=prompt_digest,
            requested_at=requested_at,
        )
        try:
            async with db.begin_nested():
                db.add(run)
                await db.flush()
        except IntegrityError as error:
            active = await get_active_run(db, statement_id)
            if active is not None:
                raise ActiveRunExists(active.id) from None
            # A run that finished while this call ran took the number. Take the next number.
            last_error = error
            continue
        await TraceEmitter(SqlTraceRecordRepository(db)).emit_many([_trace_record(run)])
        _log_transition(run)
        return run
    assert last_error is not None
    raise last_error  # The engine hides the INSERT parameters, which hold the hints (`create_app_engine`).


@dataclass(frozen=True, slots=True)
class StartedRun:
    """The result of `start_user_extract_run`: the new run, the locked statement and the source bytes."""

    run_id: UUID
    statement: StatementSummary
    content: bytes


async def start_user_extract_run(
    db: AsyncSession,
    *,
    statement_id: UUID,
    user_id: UUID,
    file_type: str,
    hints: RunHints,
    allowed_statuses: frozenset[BankStatementStatus],
    strict_hints: bool,
    load_content: Callable[[], Awaitable[bytes]],
    while_pending: Callable[[], Awaitable[StatementSummary]] | None = None,
) -> StartedRun:
    """Start a user run that extracts the statement again. The one entry of POST runs and of the reject.

    The order is fixed and every step before the run insert writes nothing:
    1. The CSV rule. A CSV parse sends no prompt, so hints on a CSV statement raise `HintsNotApplicable`
       with `strict_hints`, and are dropped (empty hints) without it. This comes before any storage read.
    2. `load_content` reads the source bytes. Its failure leaves the database untouched.
    3. The statement row is locked with FOR NO KEY UPDATE and its status checked against `allowed_statuses`.
       A status that changed after the caller's read raises `StatementStatusChanged`.
    4. The run is inserted with the latest run as its parent. An active run raises `ActiveRunExists`.
    5. `while_pending` runs (the reject workflow), then the status is set to PARSING and the error cleared.

    The statement row comes first and the run insert second, the order of the whole change. The function does
    not commit: the caller commits, then dispatches the job.
    """
    effective = hints
    if not hints.is_empty and not hints_apply_to_file_type(file_type):
        if strict_hints:
            raise HintsNotApplicable("Hints apply to PDF and image statements only. A CSV statement sends no prompt.")
        effective = RunHints()
    content = await load_content()
    locked, run = await _start_user_run(
        db, statement_id, user_id, allowed_statuses, kind=RunKind.EXTRACT, hints=effective
    )
    statement = await while_pending() if while_pending is not None else locked
    statement.status = BankStatementStatus.PARSING
    statement.validation_error = None
    # A new extraction gives new rows. The reviewer confirmed the rows of the earlier one (#3178).
    statement.clear_conflict_resolution()
    return StartedRun(run_id=run.id, statement=statement, content=content)


async def _start_user_run(
    db: AsyncSession,
    statement_id: UUID,
    user_id: UUID,
    allowed_statuses: frozenset[BankStatementStatus],
    *,
    kind: RunKind,
    hints: RunHints,
) -> tuple[StatementSummary, StatementRun]:
    """Lock the statement row, check its status, then insert a user run with the latest run as parent. No commit.

    A status outside `allowed_statuses` raises `StatementStatusChanged`. An active run raises `ActiveRunExists`.
    """
    locked = await lock_statement_for_run(db, statement_id, user_id, allowed=allowed_statuses)
    if locked is None:
        raise StatementStatusChanged("The statement changed while the run started.")
    previous_run = await get_latest_run(db, statement_id)
    run = await create_run(
        db,
        statement_id=statement_id,
        user_id=user_id,
        kind=kind,
        actor_kind=RunActorKind.USER,
        trigger=RunTrigger.RERUN,
        hints=hints,
        parent_run_id=previous_run.id if previous_run is not None else None,
    )
    return locked, run


async def start_user_classify_run(db: AsyncSession, *, statement_id: UUID, user_id: UUID, hints: RunHints) -> UUID:
    """Start a user run that classifies the rows again, and return its id. Only a PARSED statement qualifies.

    The hints are allowed for every file type: the model classifies the rows of a CSV too, so the extraction rule
    `hints_apply_to_file_type` does not apply. The run sets no status. The caller commits, then dispatches it.
    """
    _, run = await _start_user_run(
        db, statement_id, user_id, frozenset({BankStatementStatus.PARSED}), kind=RunKind.CLASSIFY, hints=hints
    )
    return run.id


async def claim_run(db: AsyncSession, run_id: UUID) -> StatementRun:
    """Move a requested run to running. Of two concurrent callers, one wins and one gets `StaleRun`."""
    now = _now()
    runs = await _transition(
        db,
        StatementRun.id == run_id,
        StatementRun.state == RunState.REQUESTED,
        to_state=RunState.RUNNING,
        started_at=now,
        heartbeat_at=now,
    )
    return _only(runs, run_id, RunState.RUNNING)


async def heartbeat_run(db: AsyncSession, run_id: UUID, *, result_summary: dict | None = None) -> bool:
    """Show that the worker lives, and store its progress counters when given. False: the run is no longer running."""
    values = {} if result_summary is None else {"result_summary": result_summary}
    runs = await _update_runs(
        db, StatementRun.id == run_id, StatementRun.state == RunState.RUNNING, heartbeat_at=_now(), **values
    )
    return bool(runs)


async def finish_run(
    db: AsyncSession,
    run_id: UUID,
    *,
    extraction_result_id: UUID | None = None,
    result_summary: dict | None = None,
) -> StatementRun:
    """Move a running run to succeeded. A finish after the reaper failed the run raises `StaleRun`."""
    runs = await _transition(
        db,
        StatementRun.id == run_id,
        StatementRun.state == RunState.RUNNING,
        to_state=RunState.SUCCEEDED,
        finished_at=_now(),
        extraction_result_id=extraction_result_id,
        result_summary=result_summary,
    )
    return _only(runs, run_id, RunState.SUCCEEDED)


async def fail_run(
    db: AsyncSession,
    run_id: UUID,
    *,
    error_code: str,
    error_message: str,
    result_summary: dict | None = None,
) -> StatementRun:
    """Move a requested or running run to failed.

    `error_code` is a short machine code. The caller redacts `error_message`.
    """
    if _ERROR_CODE.fullmatch(error_code) is None:
        raise ValueError("error_code is 1 to 64 characters: a lowercase letter, then lowercase letters, digits or _")
    if len(error_message) > ERROR_MESSAGE_MAX_LENGTH:
        raise ValueError(f"error_message has at most {ERROR_MESSAGE_MAX_LENGTH} characters")
    extra_fields: dict[str, object] = {}
    if result_summary is not None:
        extra_fields["result_summary"] = result_summary
    runs = await _transition(
        db,
        StatementRun.id == run_id,
        StatementRun.state.in_(ACTIVE_RUN_STATES),
        to_state=RunState.FAILED,
        finished_at=_now(),
        error_code=error_code,
        error_message=error_message,
        **extra_fields,
    )
    return _only(runs, run_id, RunState.FAILED)


async def reap_stale_runs(
    db: AsyncSession,
    *,
    stale_after: timedelta = DEFAULT_STALE_AFTER,
    now: datetime | None = None,
) -> list[UUID]:
    """Fail every run that shows no sign of a worker for longer than `stale_after`. Return the failed run ids.

    A running run with an old `heartbeat_at` fails with `heartbeat_lost`. A requested run with an old
    `requested_at` fails with `claim_timeout`: its dispatch was lost.
    """
    moment = now or _now()
    cutoff = moment - stale_after
    never_claimed = StatementRun.state == RunState.REQUESTED
    seconds = int(stale_after.total_seconds())
    runs = await _transition(
        db,
        or_(
            and_(StatementRun.state == RunState.RUNNING, StatementRun.heartbeat_at < cutoff),
            and_(never_claimed, StatementRun.requested_at < cutoff),
        ),
        to_state=RunState.FAILED,
        finished_at=moment,
        error_code=case((never_claimed, CLAIM_TIMEOUT), else_=HEARTBEAT_LOST),
        error_message=case(
            (never_claimed, f"No worker claimed the run within {seconds} seconds."),
            else_=f"The worker sent no heartbeat for more than {seconds} seconds.",
        ),
    )
    return [run.id for run in runs]


async def same_prompt_classify_run_ids(db: AsyncSession, statement_id: UUID, prompt_digest: str | None) -> set[UUID]:
    """Return ids of runs on ``statement_id`` whose prompt digest matches ``prompt_digest``."""
    rows = await db.execute(
        select(StatementRun.id).where(
            StatementRun.statement_id == statement_id,
            StatementRun.prompt_digest == prompt_digest,
        )
    )
    return set(rows.scalars())


__all__ = [
    "ActiveRunExists",
    "HintsNotApplicable",
    "StaleRun",
    "StartedRun",
    "StatementRunRecord",
    "StatementStatusChanged",
    "active_run_kinds",
    "claim_run",
    "create_run",
    "fail_run",
    "finish_run",
    "get_active_run",
    "get_latest_run",
    "heartbeat_run",
    "list_runs",
    "list_runs_page",
    "lock_statement_for_run",
    "reap_stale_runs",
    "same_prompt_classify_run_ids",
    "start_user_classify_run",
    "start_user_extract_run",
]
