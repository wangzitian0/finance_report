"""Execute a classify run and auto-approve a candidate in the transaction that ends it (#2994, #3028).

The final transaction of an extract run creates the `classify` run (`statement_parsing.py`); the same task claims it
here. While it is active the statement is PARSED and the approve answers 409. The run works in short phases, each in its
own session that commits and closes: the plan (reads only), the keyword-rule answers, one write for each batch of model
answers, and the finish. The model call has no session. A timeout, an error or the reaper fails the run and keeps the
batches already written. An automatic run, or a user run with no hints, asks only the rows without an answer. A user
run with hints asks again for the rows with a model answer, and skips a row that a run of this statement with the same
prompt already answered, so a run that timed out resumes. A statement that the extract run marked
(`AUTO_APPROVE_CANDIDATE`) keeps its run active until the auto-approve ends it, in one transaction.

With the books worked out from the rows (`rebuild_book`), a marked statement is approved first, and then the model is
asked what the payers are and the books are worked out again. The run stays active until the asking ends.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.extraction.base.run_vocabulary import RunState, RunTrigger
from src.extraction.base.source_vocabulary import BankStatementStatus
from src.extraction.base.types import RunHints
from src.extraction.extension.ai_settings import classification_enabled
from src.extraction.extension.statement_posting import (
    StatementPostingDependencies,
    auto_approve_parsed_candidate,
    ledger_covered_txn_ids,
)
from src.extraction.extension.statement_runs import StaleRun, claim_run, fail_run, finish_run, heartbeat_run
from src.extraction.extension.statement_validation import resolve_statement_transactions
from src.extraction.orm.bank_custody_binding import BankCustodyBinding
from src.extraction.orm.statement_run import StatementRun
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import get_account_by_id, list_active_custody_accounts
from src.llm import ModelCallFailed, ModelFailureKind
from src.observability import (
    get_logger,
    record_confidence_tier,
    record_low_confidence_proportion,
    record_statement_classification_outcome,
)

if TYPE_CHECKING:
    from src.reconciliation import (
        ClassificationOutcome,
        ClassificationPlan,
        OwnAccountLine,
        RunAsk,
        StatementClassificationContext,
    )

logger = get_logger(__name__)

#: The key in the `result_summary` of an extract run: the parse marked the statement as an auto-approve candidate.
AUTO_APPROVE_CANDIDATE = "auto_approve_candidate"
_NOT_ASKED = frozenset({"already_classified"})
_RATE_LIMIT_RETRY_BACKOFFS: tuple[float, ...] = (4.0, 8.0)


class ClassifyOutcome(StrEnum):
    """How a run ended: the label of the counter and the `outcome` of the summary."""

    CLASSIFIED = "classified"  # each asked row has a stored answer
    PARTIAL = "partial"  # an asked row has no answer: the approve sends it to the economic review
    NOTHING_TO_CLASSIFY = "nothing_to_classify"  # every row had an answer or a rule, or no row qualified
    SKIPPED_STATE = "skipped_state"  # the statement is gone, not PARSED, or its rows cannot be resolved
    SKIPPED_DISABLED = (
        "skipped_disabled"  # no model: the user turned it off, or the deployment has none (not_configured)
    )
    TIMED_OUT = "timed_out"  # past the deadline: the batches written stay
    FAILED = "failed"  # an error: the batches written stay


#: The run error code and message of the two failure outcomes. The message holds no row text, and it does not say
#: that the rows have no answer: a failure after a batch committed leaves its answers in place.
_FAILURES = {
    ClassifyOutcome.TIMED_OUT: ("classification_timeout", "The classification ran past its deadline."),
    ClassifyOutcome.FAILED: ("classification_failed", "The classification failed."),
}


async def judge_new_payers(
    session_maker: async_sessionmaker[AsyncSession], user_id: UUID, dependencies: StatementPostingDependencies
) -> tuple[bool, Mapping[str, int]]:
    """Ask what the payers are that nobody judged yet, unless the user turned the AI off, and work the books out again.

    Returns whether the model answered a call, and how many calls failed of each kind.
    """
    async with session_maker() as session:
        may_ask = await classification_enabled(session, user_id)
    if not may_ask:
        return False, {}
    answered, failures = await dependencies.ask_payers(session_maker, user_id)
    if answered:
        async with session_maker() as session:
            await dependencies.rebuild_book(session, user_id)
            await session.commit()
    return answered, failures


async def execute_classify_run(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    run_id: UUID,
    posting_dependencies: StatementPostingDependencies,
    deadline_seconds: float | None = None,
) -> int:
    """Claim and execute one classify run. Return the number of entries that the auto-approve posted.

    This call never raises, except for a cancellation. A run that the worker cannot claim, or that the reaper failed
    while the worker ran, changes nothing more and returns 0. No heartbeat task runs: each write of the run refreshes
    `heartbeat_at`, and the deadline is shorter than the stale threshold of the reaper.
    """
    from src.reconciliation import CLASSIFICATION_PHASE_DEADLINE_SECONDS, RunAsk

    if deadline_seconds is None:
        deadline_seconds = CLASSIFICATION_PHASE_DEADLINE_SECONDS
    started = time.perf_counter()
    try:
        async with session_maker() as session:
            run = await claim_run(session, run_id)
            statement_id, user_id = run.statement_id, run.user_id
            candidate = await _parent_marked_candidate(session, run.parent_run_id)
            await session.commit()
    except StaleRun:
        logger.warning("statement.classification.claim_stale", run_id=str(run_id))
        return 0
    except Exception as exc:  # noqa: BLE001 - an error of this code must not leave the run requested for 5 minutes
        logger.warning("statement.classification.claim_failed", run_id=str(run_id), error_type=type(exc).__name__)
        await _fail(session_maker, run_id, ClassifyOutcome.FAILED)
        return 0

    posted = 0
    phase_deadline_at = time.monotonic() + deadline_seconds
    if posting_dependencies.rebuild_book is not None:
        # A proven file is in the reports at once, as "to confirm". The answers of the model make it more right.
        if candidate:
            posted = await _approve(session_maker, run_id, statement_id, user_id, posting_dependencies)
        failed: ClassifyOutcome | None = None
        summary: dict = {}
        try:
            answered, failures = await asyncio.wait_for(
                judge_new_payers(session_maker, user_id, posting_dependencies), deadline_seconds
            )
            if failures:
                summary = {"model_failures": dict(failures)}
                # Calls that all fail fail the run. With no model configured it is a model that is off, as below.
                if not answered and set(failures) != {ModelFailureKind.NOT_CONFIGURED.value}:
                    failed = ClassifyOutcome.FAILED
        except Exception as exc:  # noqa: BLE001 - the books stay as they are, and the run says what happened
            timed_out = isinstance(exc, TimeoutError) and time.monotonic() >= phase_deadline_at
            failed = ClassifyOutcome.TIMED_OUT if timed_out else ClassifyOutcome.FAILED
            logger.warning("statement.classification.payers_failed", run_id=str(run_id), error_type=type(exc).__name__)
        await _finish(session_maker, run_id, summary, failed)
        return posted
    try:
        hints = RunHints.model_validate(run.hints)  # after the claim committed; the run row is immutable

        async def covered_by(db: AsyncSession, txn_ids: Sequence[UUID]) -> set[UUID]:
            return await ledger_covered_txn_ids(db, user_id, txn_ids, posting_dependencies)

        # A user rerun with changed hints or few-shot examples produces a new prompt_digest and asks undecided rows again;
        # unchanged inputs match the earlier run's prompt_digest and skip already-answered rows.
        reask = run.trigger is RunTrigger.RERUN
        ask = RunAsk(run_id, statement_id, run.prompt_digest, reask, covered_by)
        outcome, summary = await _classify_in_phases(
            session_maker, run_id, statement_id, user_id, hints, ask, phase_deadline_at=phase_deadline_at
        )
        if outcome is ClassifyOutcome.FAILED:
            # Every model call failed: no auto-approve, the statement keeps its rows, and the run row says why.
            logger.warning(
                "statement.classification.failed",
                audit_event="statement.classification.failed",
                statement_id=str(statement_id),
                run_id=str(run_id),
                outcome=outcome.value,
                error_type="ModelCallFailed",
                model_failures=summary.get("model_failures"),
            )
            if not await _fail(session_maker, run_id, outcome, detail=_failure_detail(summary)):
                return 0
        # A candidate keeps its run active: the run ends in the transaction of the auto-approve.
        # Disabled or skipped-state runs never enter auto-approve (avoids acquiring statement_summaries lock for a no-op).
        elif candidate and outcome not in {ClassifyOutcome.SKIPPED_DISABLED, ClassifyOutcome.SKIPPED_STATE}:
            posted = await _approve_and_finish(
                session_maker, run_id, statement_id, user_id, summary, posting_dependencies
            )
        else:
            await _finish(session_maker, run_id, summary)
    except StaleRun:
        logger.warning("statement.classification.run_stale", run_id=str(run_id), statement_id=str(statement_id))
        return 0
    except Exception as exc:  # noqa: BLE001 - the statement keeps its rows, and the approve sends them to review
        # A TimeoutError of the driver is a failure, not the deadline of the run. The text of an error can hold row
        # data or driver detail: the log carries the class only.
        timed_out = isinstance(exc, _PhaseDeadlineExceeded) or (
            isinstance(exc, TimeoutError) and time.monotonic() >= phase_deadline_at
        )
        outcome = ClassifyOutcome.TIMED_OUT if timed_out else ClassifyOutcome.FAILED
        logger.warning(
            "statement.classification.failed",
            audit_event="statement.classification.failed",
            statement_id=str(statement_id),
            run_id=str(run_id),
            outcome=outcome.value,
            error_type=type(exc).__name__,
        )
        if not await _fail(session_maker, run_id, outcome):
            return 0
    record_statement_classification_outcome(outcome=outcome.value)
    logger.info(
        "statement.classification.finished",
        audit_event="statement.classification.finished",
        statement_id=str(statement_id),
        run_id=str(run_id),
        phase=outcome.value,
        duration_ms=_ms(started),
    )
    return 0 if outcome in _FAILURES else posted


async def _parent_marked_candidate(session: AsyncSession, parent_run_id: UUID | None) -> bool:
    """Return True when the extract run of this classify run marked its statement as an auto-approve candidate."""
    if parent_run_id is None:
        return False
    summary = await session.scalar(select(StatementRun.result_summary).where(StatementRun.id == parent_run_id))
    return isinstance(summary, dict) and summary.get(AUTO_APPROVE_CANDIDATE) is True


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 2)


def _log(event: str, run_id: UUID, started: float, **fields: object) -> None:
    """One structured line for a phase or a batch: ids, counts and milliseconds, never row text."""
    logger.info(f"statement.classification.{event}", run_id=str(run_id), duration_ms=_ms(started), **fields)


async def _beat(session: AsyncSession, run_id: UUID, progress: dict | None = None) -> None:
    """Refresh the heartbeat and store the progress. A run that is not running raises StaleRun: nothing is written."""
    if not await heartbeat_run(session, run_id, result_summary=progress):
        raise StaleRun(run_id, RunState.RUNNING)


async def read_own_account_lines(session: AsyncSession, user_id: UUID) -> tuple[OwnAccountLine, ...]:
    """The user's own accounts as the classification prompt names them, in the order of their account names.

    The prompt of a classify run and the digest of that run read them here, so the digest holds what is sent.
    """
    from src.reconciliation import OWN_ACCOUNT_LIMIT, OwnAccountLine

    accounts = await list_active_custody_accounts(
        session, user_id=user_id, limit=OWN_ACCOUNT_LIMIT, include_system=False
    )
    bindings = (
        (
            await session.execute(
                select(BankCustodyBinding)
                .where(BankCustodyBinding.user_id == user_id)
                .where(BankCustodyBinding.account_id.in_([account.id for account in accounts]))
                .order_by(BankCustodyBinding.account_id, BankCustodyBinding.id)
            )
        )
        .scalars()
        .all()
    )
    by_account_id = {binding.account_id: binding for binding in bindings}
    lines: list[OwnAccountLine] = []
    for account in accounts:
        binding = by_account_id.get(account.id)
        lines.append(
            OwnAccountLine(
                account=f"{binding.institution} *{binding.account_last4}" if binding is not None else account.name,
                type=account.type.value,
                currency=account.currency,
                nature=account.nature.value if account.nature is not None else None,
            )
        )
    return tuple(lines)


async def _build_statement_context(
    session: AsyncSession, statement: StatementSummary, user_id: UUID
) -> StatementClassificationContext:
    from src.reconciliation import StatementClassificationContext

    custody = await get_account_by_id(session, statement.account_id) if statement.account_id is not None else None
    return StatementClassificationContext(
        institution=statement.institution,
        currency=statement.currency,
        account_last4=statement.account_last4,
        period_start=statement.period_start.isoformat() if statement.period_start else None,
        period_end=statement.period_end.isoformat() if statement.period_end else None,
        custody_account_name=custody.name if custody is not None else None,
        custody_account_type=custody.type.value if custody is not None else None,
        own_accounts=await read_own_account_lines(session, user_id),
    )


async def _plan(
    session: AsyncSession, statement_id: UUID, user_id: UUID, ask: RunAsk
) -> tuple[
    ClassifyOutcome | None,
    list[ClassificationPlan],
    tuple[Mapping[str, object], ...],
    StatementClassificationContext | None,
]:
    """Phase a, reads only: the plan of each policy bucket. The outcome is set when there is nothing to plan."""
    from src.reconciliation import get_few_shot_examples, plan_classification, policy_buckets

    statement = await session.get(StatementSummary, statement_id)
    if statement is None or statement.user_id != user_id or statement.status is not BankStatementStatus.PARSED:
        return ClassifyOutcome.SKIPPED_STATE, [], (), None
    try:
        transactions = await resolve_statement_transactions(session, statement)
    except ValueError:  # the approval raises the same error, and the user sees it there
        return ClassifyOutcome.SKIPPED_STATE, [], (), None
    covered = await ask.covered_by(session, [txn.id for txn in transactions])
    # A row with an unresolved currency waits: the account of an answer follows the currency.
    rows = [txn for txn in transactions if txn.id not in covered and not txn.currency_unresolved]
    if not rows:
        return ClassifyOutcome.NOTHING_TO_CLASSIFY, [], (), None
    buckets = await policy_buckets(session, user_id, rows)
    plans = [await plan_classification(session, user_id, rows_, policy, run=ask) for policy, rows_ in buckets]
    examples: tuple[Mapping[str, object], ...] = ()
    statement_context: StatementClassificationContext | None = None
    if any(plan.policy is not None and plan.to_propose for plan in plans):
        examples = tuple(
            await get_few_shot_examples(
                session,
                user_id=user_id,
                limit=15,
                current_descriptions=[txn.description for txn in rows],
            )
        )
        statement_context = await _build_statement_context(session, statement, user_id)
    return None, plans, examples, statement_context


class _PhaseDeadlineExceeded(TimeoutError):
    """Raised when waiting for model batches exceeds the classification phase deadline."""


async def _classify_in_phases(
    session_maker: async_sessionmaker[AsyncSession],
    run_id: UUID,
    statement_id: UUID,
    user_id: UUID,
    hints: RunHints,
    ask: RunAsk,
    *,
    phase_deadline_at: float | None = None,
) -> tuple[ClassifyOutcome, dict]:
    """Run the phases. Return the outcome and the summary, which holds counts only. The run itself is still running."""
    import src.reconciliation as reconciliation
    from src.reconciliation import (
        ask_model,
        classify_escalation_scope,
        model_batches,
        settle_drafts,
        summarize_outcomes,
        write_answers,
    )

    started = time.perf_counter()
    async with session_maker() as session:
        skipped, plans, few_shot_examples, statement_context = await _plan(session, statement_id, user_id, ask)
    batches = [(plan, batch) for plan in plans for batch in model_batches(plan.to_propose)]
    _log(
        "plan",
        run_id,
        started,
        rows=sum(len(plan.rows) for plan in plans),
        rows_to_ask=sum(len(plan.to_propose) for plan in plans),
        batches=len(batches),
    )
    progress = {"batches_done": 0, "batches_total": len(batches), "answers_written": 0}
    started = time.perf_counter()
    prior_outcomes: list[ClassificationOutcome] = []
    async with (
        session_maker() as session
    ):  # phase b: promote existing drafts & write exact priors before asking the model
        await _beat(session, run_id, progress)
        for plan in plans:
            await settle_drafts(session, plan)
            prior_answers = getattr(plan, "prior_answers", ())
            if prior_answers and plan.policy is not None:
                prior_rows = [txn for txn, _ in prior_answers]
                prior_props = [prop for _, prop in prior_answers]
                written_priors = await write_answers(session, plan, prior_rows, prior_props)
                prior_outcomes.extend(written_priors)
                progress["answers_written"] += sum(o.wrote_row for o in written_priors)
        await session.commit()
    outcomes = [outcome for plan in plans for outcome in plan.base_outcomes()] + prior_outcomes
    _log("settle_drafts", run_id, started, already_classified=len(outcomes))

    slots = asyncio.Semaphore(reconciliation.CLASSIFICATION_PARALLEL_BATCHES)

    async def ask_batch(index: int, plan: ClassificationPlan, batch):
        async with slots:
            began = time.perf_counter()
            proposals = [None] * len(batch)
            failure: ModelFailureKind | None = None
            for attempt in range(len(_RATE_LIMIT_RETRY_BACKOFFS) + 1):
                try:
                    proposals = await ask_model(
                        batch,
                        plan.policy,
                        hints=hints,
                        few_shot_examples=few_shot_examples,
                        statement_context=statement_context,
                    )
                    failure = None
                    break
                except ModelCallFailed as exc:
                    if exc.kind is ModelFailureKind.RATE_LIMIT and attempt < len(_RATE_LIMIT_RETRY_BACKOFFS):
                        delay = _RATE_LIMIT_RETRY_BACKOFFS[attempt]
                        if phase_deadline_at is not None and (phase_deadline_at - time.monotonic()) <= delay + 5.0:
                            failure = exc.kind
                            break
                        logger.warning(
                            "statement.classification.rate_limit_retry",
                            run_id=str(run_id),
                            batch_index=index,
                            attempt=attempt + 1,
                            delay_seconds=delay,
                        )
                        await asyncio.sleep(delay)
                        continue
                    # The entry point counted and logged the failure. The rows of this batch get no answer, and the
                    # summary below counts the batch: a failed call is not an abstaining model.
                    failure = exc.kind
                    break
            return index, plan, batch, proposals, _ms(began), failure

    with classify_escalation_scope():
        tasks = [asyncio.ensure_future(ask_batch(index, plan, batch)) for index, (plan, batch) in enumerate(batches)]
        model_failures: Counter[str] = Counter()
        try:
            for finished in asyncio.as_completed(tasks):  # phase c: write each batch when its answer arrives
                if phase_deadline_at is not None:
                    remaining = phase_deadline_at - time.monotonic()
                    if remaining <= 0:
                        raise _PhaseDeadlineExceeded("Classification phase deadline exceeded")
                    try:
                        index, plan, batch, proposals, model_ms, failure = await asyncio.wait_for(
                            finished, timeout=remaining
                        )
                    except TimeoutError as exc:
                        raise _PhaseDeadlineExceeded("Classification phase deadline exceeded") from exc
                else:
                    index, plan, batch, proposals, model_ms, failure = await finished
                if failure is not None:
                    model_failures[failure.value] += 1
                started = time.perf_counter()
                written = await _write_batch(session_maker, run_id, plan, batch, proposals, progress)
                outcomes += written
                _log(
                    "batch",
                    run_id,
                    started,
                    policy_version=plan.version,
                    batch_index=index,
                    rows_asked=len(batch),
                    answers_written=sum(o.wrote_row for o in written),
                    by_disposition=dict(Counter(o.disposition for o in written)),
                    model_ms=model_ms,
                    model_failure=failure.value if failure is not None else None,
                )
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    asked = [outcome for outcome in outcomes if outcome.disposition not in _NOT_ASKED]
    if skipped is not None:
        outcome = skipped
    elif plans and plans[0].policy is None:
        outcome = ClassifyOutcome.SKIPPED_DISABLED
    elif not asked:
        outcome = ClassifyOutcome.NOTHING_TO_CLASSIFY
    elif batches and sum(model_failures.values()) == len(batches):
        # Every model call failed. With no model configured (a deployment with no key) it is the state of a model that
        # is off: keyword rules still answered, and the rows wait for the economic review as before. Any other kind
        # (or a mix) is a failed run: the model could have answered.
        outcome = (
            ClassifyOutcome.SKIPPED_DISABLED
            if set(model_failures) == {ModelFailureKind.NOT_CONFIGURED.value}
            else ClassifyOutcome.FAILED
        )
    else:
        outcome = ClassifyOutcome.PARTIAL if any(not o.wrote_row for o in asked) else ClassifyOutcome.CLASSIFIED
    summary_stats = summarize_outcomes(outcomes)
    by_disp = summary_stats.get("by_disposition", {})
    high_count = by_disp.get("applied", 0)
    medium_count = by_disp.get("review", 0)
    low_count = by_disp.get("tail", 0) + by_disp.get("fallback", 0)
    record_confidence_tier(tier="high", stage="classification", count=high_count)
    record_confidence_tier(tier="medium", stage="classification", count=medium_count)
    record_confidence_tier(tier="low", stage="classification", count=low_count)
    total_scored = high_count + medium_count + low_count
    if total_scored > 0:
        record_low_confidence_proportion(proportion=low_count / total_scored, source="classification")
    failures = {"model_failures": dict(model_failures)} if model_failures else {}
    return outcome, {"outcome": outcome.value, **summary_stats, **progress, **failures}


async def _write_batch(
    session_maker: async_sessionmaker[AsyncSession],
    run_id: UUID,
    plan: ClassificationPlan,
    batch,
    proposals,
    progress: dict,
) -> list[ClassificationOutcome]:
    """Write one batch in one short transaction. Lock order: the run row (StaleRun if reaped), then `write_answers`.

    A unique-key collision means that a writer took a row without the policy-rule lock: the second pass skips the row.
    """
    from src.reconciliation import write_answers

    retried = False
    while True:
        try:
            async with session_maker() as session:
                await _beat(session, run_id)
                written = await write_answers(session, plan, batch, proposals)
                done = {
                    **progress,
                    "batches_done": progress["batches_done"] + 1,
                    "answers_written": progress["answers_written"] + sum(outcome.wrote_row for outcome in written),
                }
                await _beat(session, run_id, done)
                await session.commit()
            progress.update(done)
            return written
        except IntegrityError as error:
            constraint = getattr(getattr(error.orig, "__cause__", None), "constraint_name", None)  # from the driver
            if retried or constraint != "uq_txn_classification_version":
                raise
            retried = True
            logger.warning(
                "statement.classification.batch_retry",
                run_id=str(run_id),
                error_type=type(error).__name__,
                constraint=constraint,
            )


async def _finish(
    session_maker: async_sessionmaker[AsyncSession],
    run_id: UUID,
    summary: dict,
    failed: ClassifyOutcome | None = None,
) -> None:
    """Move the run to succeeded, or to failed with the code and the message of `failed`."""
    async with session_maker() as session:
        if failed is None:
            await finish_run(session, run_id, result_summary=summary)
        else:
            code, message = _FAILURES[failed]
            message += _failure_detail(summary)
            await fail_run(session, run_id, error_code=code, error_message=message, result_summary=summary)
        await session.commit()


def _failure_detail(summary: Mapping[str, object]) -> str:
    """Return the sentence of a run in which every model call failed: the kinds and their counts, never row text."""
    kinds = summary.get("model_failures")
    if not isinstance(kinds, Mapping) or not kinds:
        return ""
    return " Every model call failed: " + ", ".join(f"{kind} x{count}" for kind, count in sorted(kinds.items())) + "."


async def _fail(
    session_maker: async_sessionmaker[AsyncSession], run_id: UUID, outcome: ClassifyOutcome, detail: str = ""
) -> bool:
    """End the run as failed. Return False when the run already left the active states or the write failed."""
    code, message = _FAILURES[outcome]
    message += detail
    try:
        async with session_maker() as session:
            await fail_run(session, run_id, error_code=code, error_message=message)
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - a StaleRun means the reaper failed the run; the reaper fails a run that stays active
        logger.warning("statement.classification.fail_not_written", run_id=str(run_id), error_type=type(exc).__name__)
        return False
    return True


async def _approve(
    session_maker: async_sessionmaker[AsyncSession],
    run_id: UUID,
    statement_id: UUID,
    user_id: UUID,
    posting_dependencies: StatementPostingDependencies,
) -> int:
    """Approve a marked statement while its run goes on. If that fails with an error, the statement stays PARSED."""
    try:
        async with session_maker() as session:
            posted = await auto_approve_parsed_candidate(
                session, statement_id, user_id, dependencies=posting_dependencies, ignore_run_id=run_id
            )
            await session.commit()
        return posted
    except Exception as exc:  # noqa: BLE001 - the statement stays PARSED, and the user approves it
        logger.warning("statement.auto_approve.failed", statement_id=str(statement_id), error_type=type(exc).__name__)
        return 0


async def _approve_and_finish(
    session_maker: async_sessionmaker[AsyncSession],
    run_id: UUID,
    statement_id: UUID,
    user_id: UUID,
    summary: dict,
    posting_dependencies: StatementPostingDependencies,
) -> int:
    """Approve a marked statement and end the run in one transaction, so no moment shows PARSED without an active run.

    If the approve fails with an error, the statement stays PARSED and the run ends alone.
    """
    try:
        async with session_maker() as session:
            posted = await auto_approve_parsed_candidate(
                session, statement_id, user_id, dependencies=posting_dependencies, ignore_run_id=run_id
            )
            await finish_run(session, run_id, result_summary=summary)
            await session.commit()
        return posted
    except StaleRun:
        raise
    except Exception as exc:  # noqa: BLE001 - the statement stays PARSED, and the user approves it
        logger.warning("statement.auto_approve.failed", statement_id=str(statement_id), error_type=type(exc).__name__)
    await _finish(session_maker, run_id, summary)
    return 0
