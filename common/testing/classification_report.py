"""How accurate the transaction classification prompt is on a synthetic labelled set. A report only.

Usage::

    python -m common.testing.classification_report [--json F] [--markdown F] [--previous F]
    LLM_API_KEY=<key> python -m common.testing.classification_report --record

The rows, their labels and the accounts they name are in ``LABELLED_SET``. The model's answers are a
VCR recording in ``RECORDING``. Both runs send what a classify run sends: one context block for each
statement, batches in order, and the high-effort pass over the hard rows. No keyword rule, user
correction, hint or example is in the prompt, so the number is that of the prompt and the model alone.

One recording is one sample: the model does not answer the same requests the same way twice. A further
sample is a recording beside the first one, named ``recording.<n>.yaml.gz``. The report replays each of
them and shows the score of each and their range. Record one with
``--record --recording <directory>/recording.<n>.yaml.gz``. ``--recording`` may be repeated to report
named files instead. The tables of the page are those of the first recording.

The report has three states, and only one has a number:

``measured``
    Every request of today's code is in the recording, byte for byte, and each recorded request is sent.
``pending_recording``
    There is no recording.
``stale_recording``
    Today's requests differ from the recorded ones: the prompt, the model, the decoding, the context or
    the rows changed. Record again.

None of the three fails the run. ``last_measured`` is carried from the earlier report, and it names
the prompt version and the set that it belongs to.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import gzip
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import yaml

from common.testing import board_io, classification_score

SCHEMA_VERSION = 1
ROOT = Path(__file__).resolve().parents[2]
_HERE = "common/testing/data/classification_baseline"
LABELLED_SET = f"{_HERE}/labelled_set.yaml"
RECORDING = f"{_HERE}/recording.yaml.gz"
RECORD_COMMAND = "LLM_API_KEY=<key> apps/backend/.venv/bin/python -m common.testing.classification_report --record"
_REPLAY_KEY = "replay-key"
_MISS = "CannotOverwriteExistingCassetteException"


class RecordingFailed(Exception):
    """The recording is not complete, so it is not kept."""


class StaleRecording(Exception):
    """The requests of today's code are not the recorded requests."""


# --- the labelled set ---------------------------------------------------------


@dataclass(frozen=True)
class OwnAccount:
    name: str
    type: str
    currency: str
    institution: str | None = None
    last4: str | None = None
    nature: str | None = None

    def line(self) -> Any:
        """The account as ``read_own_account_lines`` of a classify run holds it."""
        from src.reconciliation import OwnAccountLine

        return OwnAccountLine(
            account=f"{self.institution} *{self.last4}"
            if self.institution
            else self.name,
            type=self.type,
            currency=self.currency,
            nature=self.nature,
        )


@dataclass(frozen=True)
class Statement:
    key: str
    institution: str
    currency: str
    account_last4: str
    period_start: datetime.date
    period_end: datetime.date
    custody_account: str


@dataclass(frozen=True)
class Row:
    id: str
    statement: str
    date: datetime.date
    direction: str
    amount: Decimal
    currency: str
    description: str
    category: str
    reason: str

    @property
    def direction_value(self) -> Any:
        from src.extraction.base.source_vocabulary import TransactionDirection

        return TransactionDirection(self.direction)


@dataclass(frozen=True)
class LabelledSet:
    own_accounts: tuple[OwnAccount, ...]
    statements: tuple[Statement, ...]
    rows: tuple[Row, ...]
    digest: str

    def rows_of(self, statement: str) -> tuple[Row, ...]:
        """The rows of one statement, in the order that the prompt lists them."""
        return tuple(
            sorted(
                (r for r in self.rows if r.statement == statement),
                key=lambda r: (r.date, r.id),
            )
        )


def load_labelled_set(path: Path) -> LabelledSet:
    text = path.read_text(encoding="utf-8")
    document = yaml.safe_load(text)
    statements = tuple(Statement(**item) for item in document["statements"])
    currency = {statement.key: statement.currency for statement in statements}
    rows = tuple(
        Row(
            **{**item, "amount": Decimal(item["amount"])},
            currency=currency[item["statement"]],
        )
        for item in document["transactions"]
    )
    canonical = json.dumps(document, sort_keys=True, ensure_ascii=False, default=str)
    return LabelledSet(
        own_accounts=tuple(OwnAccount(**item) for item in document["own_accounts"]),
        statements=statements,
        rows=rows,
        digest=hashlib.sha256(canonical.encode()).hexdigest()[:12],
    )


# --- the product under measurement --------------------------------------------


def use_backend(root: Path) -> None:
    """Make ``src`` the backend of ``root``."""
    backend = str(root / "apps/backend")
    if backend not in sys.path:
        sys.path.insert(0, backend)


def statement_context(labelled: LabelledSet, key: str) -> Any:
    """The context of one statement, with the own accounts in the order of their names, as production reads them."""
    from src.reconciliation import StatementClassificationContext

    [statement] = [s for s in labelled.statements if s.key == key]
    accounts = {account.name: account for account in labelled.own_accounts}
    custody = accounts[statement.custody_account]
    return StatementClassificationContext(
        institution=statement.institution,
        currency=statement.currency,
        account_last4=statement.account_last4,
        period_start=statement.period_start.isoformat(),
        period_end=statement.period_end.isoformat(),
        custody_account_name=custody.name,
        custody_account_type=custody.type,
        own_accounts=tuple(accounts[name].line() for name in sorted(accounts)),
    )


def _transactions(rows: Sequence[Row]) -> list[Any]:
    from src.extraction.orm.layer2 import AtomicTransaction

    return [
        AtomicTransaction(
            id=UUID(bytes=hashlib.sha256(row.id.encode()).digest()[:16]),
            user_id=UUID(int=1),
            txn_date=row.date,
            amount=row.amount,
            direction=row.direction_value,
            description=row.description,
            currency=row.currency,
            dedup_hash=hashlib.sha256(row.id.encode()).hexdigest(),
            source_documents=[],
        )
        for row in rows
    ]


async def _ask(labelled: LabelledSet) -> tuple[dict[str, str | None], int]:
    """Classify each statement as a classify run does. Return the answer of each row and the unreadable batches.

    Batches run one after another: the share of the high-effort pass must not depend on which reply comes first.
    """
    from src.llm import ModelCallFailed, ModelFailureKind
    from src.reconciliation import (
        ask_model,
        classify_escalation_scope,
        model_batches,
        policy_for,
    )

    answers: dict[str, str | None] = {}
    unreadable = 0
    for statement in labelled.statements:
        rows = labelled.rows_of(statement.key)
        context = statement_context(labelled, statement.key)
        ids = iter(rows)
        with classify_escalation_scope():
            for batch in model_batches(_transactions(rows)):
                try:
                    proposals = await ask_model(
                        batch,
                        policy_for(statement.period_end),
                        statement_context=context,
                    )
                except ModelCallFailed as error:
                    # Production leaves the rows of a batch without an answer. A reply that is no list is such an
                    # answer of the model. A call that failed for another reason measured nothing.
                    if error.kind is not ModelFailureKind.BAD_REPLY:
                        raise
                    unreadable += 1
                    proposals = [None] * len(batch)
                for proposal in proposals:
                    answers[next(ids).id] = proposal.category if proposal else None
    return answers, unreadable


@contextmanager
def _pinned_settings(base_url: str | None, api_key: str) -> Iterator[None]:
    """Send the request of the default provider and models: a variable of the developer must not change it."""
    from pydantic_ai import models
    from src.config import (
        DEFAULT_LLM_BASE_URL,
        DEFAULT_LLM_PROVIDER,
        DEFAULT_LLM_ROLE_MODELS,
        settings,
    )

    pinned = {
        "ai_provider": DEFAULT_LLM_PROVIDER,
        "ai_base_url": base_url or DEFAULT_LLM_BASE_URL,
        "ai_api_key": api_key,
        **DEFAULT_LLM_ROLE_MODELS,
    }
    before = {name: getattr(settings, name) for name in pinned}
    for name, value in pinned.items():
        setattr(settings, name, value)
    try:
        with models.override_allow_model_requests(True):
            yield
    finally:
        for name, value in before.items():
            setattr(settings, name, value)


class _GzipPersister:
    """The recording on disk, compressed. A streamed reply is large, and the content is kept as recorded."""

    @staticmethod
    def load_cassette(cassette_path: str | Path, serializer: Any) -> Any:
        from vcr.persisters.filesystem import CassetteNotFoundError
        from vcr.serialize import deserialize

        path = Path(cassette_path)
        if not path.is_file():
            raise CassetteNotFoundError()
        return deserialize(
            gzip.decompress(path.read_bytes()).decode("utf-8"), serializer
        )

    @staticmethod
    def save_cassette(
        cassette_path: str | Path, cassette_dict: Any, serializer: Any
    ) -> None:
        from vcr.serialize import serialize

        data = serialize(cassette_dict, serializer).encode("utf-8")
        # No time stamp: the same content gives the same bytes.
        Path(cassette_path).write_bytes(gzip.compress(data, mtime=0))


def _cassette(root: Path, path: Path, record_mode: str) -> Any:
    """The recorder of the backend tests, with its matcher and its removal of keys."""
    import vcr

    source = root / "apps/backend/tests/_support/llm_replay.py"
    spec = importlib.util.spec_from_file_location("_llm_replay", source)
    replay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(replay)
    recorder = vcr.VCR(**replay.llm_vcr_config())
    recorder.register_matcher("llm_body", replay.llm_body_matches)
    if path.suffix == ".gz":
        recorder.register_persister(_GzipPersister)
    return recorder.use_cassette(str(path), record_mode=record_mode)


def replay_recording(
    root: Path, recording: Path, labelled: LabelledSet, base_url: str | None
) -> tuple[dict[str, str | None], int]:
    """Answer today's requests from the recording, with no network and no key."""
    with (
        _pinned_settings(base_url, _REPLAY_KEY),
        _cassette(root, recording, "none") as cassette,
    ):
        try:
            answers = asyncio.run(_ask(labelled))
        except Exception as error:
            if type(error).__name__ != _MISS:
                raise
            raise StaleRecording(
                "a request of today's code has no recorded answer"
            ) from error
        if not cassette.all_played:
            raise StaleRecording("a recorded request is no longer sent")
    return answers


def record(
    root: Path, recording: Path, labelled: LabelledSet, base_url: str | None
) -> None:
    """Record into a new file, replay it, and only then put it in the place of the old one."""
    key = os.environ["LLM_API_KEY"]
    recording.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=recording.parent) as scratch:
        new = Path(scratch) / recording.name
        try:
            with (
                _pinned_settings(base_url, key),
                _cassette(root, new, "all") as cassette,
            ):
                asyncio.run(_ask(labelled))
                statuses = {
                    response["status"]["code"] for response in cassette.responses
                }
        except Exception as error:
            raise RecordingFailed(
                f"a model call failed ({type(error).__name__}: {error})"
            ) from error
        # The high-effort pass keeps the first answers when its call fails. A recording must not hide that.
        if statuses != {200}:
            raise RecordingFailed(f"a reply had HTTP status {sorted(statuses)}")
        try:
            replay_recording(root, new, labelled, base_url)
        except StaleRecording as error:
            raise RecordingFailed(
                f"the new recording does not replay: {error}"
            ) from error
        os.replace(new, recording)


# --- the report ---------------------------------------------------------------


def recordings_of(root: Path) -> list[Path]:
    """``RECORDING``, then the further samples beside it in the order of their names."""
    first = root / RECORDING
    stem = first.name.removesuffix(".yaml.gz")
    return [first, *sorted(first.parent.glob(f"{stem}.*.yaml.gz"))]


def _sample(
    root: Path,
    recording: Path,
    labelled: LabelledSet,
    catalog: Sequence[str],
    base_url: str | None,
) -> dict[str, Any]:
    """The score of one recording, or why it gives none."""
    sample: dict[str, Any] = {
        "recording": recording.name,
        "status": "pending_recording",
        "stale_because": None,
        "score": None,
    }
    if not recording.exists():
        return sample
    try:
        answers, unreadable = replay_recording(root, recording, labelled, base_url)
    except StaleRecording as error:
        return {**sample, "status": "stale_recording", "stale_because": str(error)}
    score = classification_score.score(
        [(row.category, answers[row.id]) for row in labelled.rows], catalog
    )
    score["unreadable_batches"] = unreadable
    return {**sample, "status": "measured", "score": score}


def build_report(
    root: Path,
    recordings: Sequence[Path],
    previous: dict[str, Any] | None,
    base_url: str | None = None,
) -> dict[str, Any]:
    use_backend(root)
    from src.config import DEFAULT_LLM_ROLE_MODELS
    from src.reconciliation import TransactionCategory, policy_for
    from src.reconciliation.extension.prompts.classification import (
        CLASSIFICATION_PROMPT_TEMPLATE_VERSION,
    )

    labelled = load_labelled_set(root / LABELLED_SET)
    policy = policy_for(max(statement.period_end for statement in labelled.statements))
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": "pending_recording",
        "prompt_template_version": CLASSIFICATION_PROMPT_TEMPLATE_VERSION,
        "policy_version": policy.version,
        "model": DEFAULT_LLM_ROLE_MODELS["small_model"],
        "labelled_rows": len(labelled.rows),
        "set_digest": labelled.digest,
        "stale_because": None,
        "score": None,
        "runs": [],
        "range": None,
        "last_measured": (previous or {}).get("last_measured"),
    }
    catalog = [category.value for category in TransactionCategory]
    samples = [
        _sample(root, recording, labelled, catalog, base_url)
        for recording in recordings
    ]
    fields = ("correct", "total", "accuracy_percent")
    report["runs"] = [
        {name: sample[name] for name in ("recording", "status", "stale_because")}
        | {name: (sample["score"] or {}).get(name) for name in fields}
        for sample in samples
    ]
    if correct := [
        run["correct"] for run in report["runs"] if run["correct"] is not None
    ]:
        report["range"] = {
            "recordings": len(correct),
            "lowest": min(correct),
            "highest": max(correct),
        }
    first = samples[0]
    report |= {name: first[name] for name in ("status", "stale_because", "score")}
    if first["score"] is None:
        return report
    measured = (
        {
            name: report[name]
            for name in (
                "prompt_template_version",
                "policy_version",
                "model",
                "set_digest",
            )
        }
        | {name: first["score"][name] for name in fields}
        | report["range"]
    )
    return {**report, "last_measured": measured}


def _number(measured: dict[str, Any]) -> str:
    return f"{measured['correct']} of {measured['total']} ({measured['accuracy_percent']}%)"


def _spread(measured: dict[str, Any]) -> str:
    """An earlier measurement: its number, or its range when it had several recordings."""
    if measured.get("recordings", 1) == 1:
        return _number(measured)
    return f"{measured['lowest']} to {measured['highest']} of {measured['total']} over {measured['recordings']} recordings"


def _delta(report: dict[str, Any], previous: dict[str, Any] | None, note: str) -> str:
    earlier = (previous or {}).get("last_measured")
    if not earlier:
        return note or "no baseline: the earlier report holds no measurement"
    named = f"prompt template version {earlier['prompt_template_version']}, {earlier['model']}"
    if earlier["set_digest"] != report["set_digest"]:
        return f"no delta: the labelled set changed since the earlier measurement ({named}: {_spread(earlier)})"
    if report["range"]["recordings"] > 1 or earlier.get("recordings", 1) > 1:
        return f"no signed change over several recordings: the earlier measurement ({named}) is {_spread(earlier)}"
    change = board_io.signed(report["score"]["correct"] - earlier["correct"])
    return f"{change} correct against the earlier measurement ({named}: {_number(earlier)})"


def _runs_table(report: dict[str, Any]) -> list[str]:
    return [
        board_io.table(
            ["recording", "status", "correct", "accuracy %"],
            [
                [
                    run["recording"],
                    run["status"],
                    "-" if run["correct"] is None else run["correct"],
                    run["accuracy_percent"] or "-",
                ]
                for run in report["runs"]
            ],
        )
    ]


def render_markdown(
    report: dict[str, Any], previous: dict[str, Any] | None, note: str
) -> str:
    version = (
        f"Prompt template version {report['prompt_template_version']}, policy version {report['policy_version']}, "
        f"model `{report['model']}`, {report['labelled_rows']} synthetic rows (set `{report['set_digest']}`)."
    )
    lines = ["## Classification baseline", "", version, ""]
    score = report["score"]
    if score is None:
        if report["status"] == "pending_recording":
            lines += [
                "**Accuracy: pending recording.** No model answer is recorded, so there is no number."
            ]
        else:
            lines += [
                f"**Accuracy: the recording is stale** ({report['stale_because']}), so there is no number."
            ]
        if earlier := report["last_measured"]:
            lines += [
                "",
                f"Last measurement, not of this state: prompt template version {earlier['prompt_template_version']}, "
                f"policy version {earlier['policy_version']}, model `{earlier['model']}`, "
                f"set `{earlier['set_digest']}`: {_spread(earlier)}.",
            ]
        if len(report["runs"]) > 1:
            lines += ["", *_runs_table(report)]
        lines += ["", f"Record with: `{RECORD_COMMAND}`"]
        return "\n".join(lines) + "\n"

    other = score["other_bucket"]
    spread = report["range"]
    if spread["recordings"] == 1:
        lines += [
            f"**Accuracy: {_number(score)}.** {_delta(report, previous, note)}.",
            "",
            "This is one recording, so one sample: two recordings of the same prompt have differed by 5 rows.",
            "A difference of a few rows between two reports is not evidence of a better or a worse prompt.",
            "",
        ]
    else:
        lines += [
            f"**Accuracy: {spread['lowest']} to {spread['highest']} of {score['total']} over "
            f"{spread['recordings']} recordings.** {_delta(report, previous, note)}.",
            "",
            "Each recording is one sample of the same requests; the range shows how far the samples differ.",
            "Two measurements whose ranges overlap do not show that one prompt is better.",
            "",
        ]
    if len(report["runs"]) > 1:
        lines += [
            *_runs_table(report),
            f"The counts below are those of `{report['runs'][0]['recording']}` alone.",
            "",
        ]
    lines += [
        f"No answer: {score['no_answer']}; outside the catalog: {score['off_catalog']}; "
        f"unreadable batches: {score['unreadable_batches']}.",
        f"Answered OTHER_INCOME or OTHER_EXPENSE: {other['answered']} of {score['total']} "
        f"({other['share_percent']}%), of which {other['wrong']} are labelled otherwise.",
        "",
        "### Per category",
        "",
        board_io.table(
            ["category", "labelled", "correct", "answered"],
            [
                [name, c["labelled"], c["correct"], c["answered"]]
                for name, c in score["per_category"].items()
            ],
        ),
        "### Own money and debt: label (row) against answer (column)",
        "",
        board_io.table(
            ["label", *classification_score.CONFUSION_COLUMNS],
            [[name, *row.values()] for name, row in score["non_pnl_confusion"].items()],
        ),
    ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None, *, base_url: str | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument(
        "--recording",
        type=Path,
        action="append",
        help=f"may be repeated; default: {RECORDING} and the further samples beside it",
    )
    parser.add_argument(
        "--record", action="store_true", help="call the model and replace the recording"
    )
    board_io.add_report_arguments(parser)
    args = parser.parse_args(argv)
    if args.record:
        if len(args.recording or []) > 1:
            print(
                "classification_report: record one recording at a time", file=sys.stderr
            )
            return 2
        recording = args.recording[0] if args.recording else args.root / RECORDING
        if not os.environ.get("LLM_API_KEY", "").strip():
            print("classification_report: set LLM_API_KEY to record", file=sys.stderr)
            return 2
        use_backend(args.root)
        try:
            record(
                args.root,
                recording,
                load_labelled_set(args.root / LABELLED_SET),
                base_url,
            )
        except RecordingFailed as error:
            print(
                f"classification_report: nothing was recorded: {error}", file=sys.stderr
            )
            return 1
        print(f"recorded {recording}")
    previous, note = board_io.load_previous(args.previous, SCHEMA_VERSION)
    recordings = args.recording or recordings_of(args.root)
    report = build_report(args.root, recordings, previous, base_url)
    board_io.emit(report, render_markdown(report, previous, note), args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
