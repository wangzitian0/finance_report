"""The classification baseline of the test board (#3508, slice 2).

Four things are checked: the scorer against values worked out by hand, the synthetic labelled set
as data, the statement context against the code of production, and the record / replay / report path. That path runs against a local stub server in a
temporary directory. Its replies are test input, not a measurement of any model.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import sys
import threading
from collections import Counter
from collections.abc import Iterator
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from common.testing import classification_report as report_tool
from common.testing import classification_score

ROOT = Path(__file__).resolve().parents[2]

report_tool.use_backend(ROOT)

from src.reconciliation import TransactionCategory  # noqa: E402
from src.reconciliation.extension.prompts import classification as templates  # noqa: E402
from src.reconciliation.extension.transaction_classification import (  # noqa: E402
    NON_PNL_CATEGORIES,
    REVIEW_ONLY_CATEGORIES,
    category_fits_direction,
)

# Counted by hand from the labelled set. A change of the set changes this table in the same commit.
LABEL_COUNTS = {
    "SALARY": 4,
    "INTEREST": 4,
    "INVESTMENT_INCOME": 5,
    "REFUND": 7,
    "OTHER_INCOME": 4,
    "DINING": 6,
    "GROCERIES": 4,
    "TRANSPORT": 6,
    "HOUSING": 4,
    "UTILITIES": 5,
    "SHOPPING": 4,
    "HEALTHCARE": 4,
    "ENTERTAINMENT": 4,
    "TRAVEL": 3,
    "EDUCATION": 3,
    "INSURANCE": 4,
    "FEES": 7,
    "INTEREST_EXPENSE": 3,
    "INCOME_TAX": 2,
    "OTHER_EXPENSE": 2,
    "TRANSFER": 8,
    "CARD_REPAYMENT": 5,
    "LOAN_PRINCIPAL": 5,
    "INVESTMENT_TRADE": 8,
}
TOTAL = 111
CATALOG = tuple(category.value for category in TransactionCategory)


# --- scorer -----------------------------------------------------------------


def test_the_scorer_matches_values_worked_out_by_hand() -> None:
    pairs = [
        ("SALARY", "SALARY"),  # right
        ("DINING", "OTHER_EXPENSE"),  # wrong, into an other bucket
        ("OTHER_EXPENSE", "OTHER_EXPENSE"),  # right, in an other bucket
        ("TRANSFER", "TRANSFER"),  # right
        ("TRANSFER", "INVESTMENT_TRADE"),  # non-P&L confused with non-P&L
        ("CARD_REPAYMENT", "OTHER_EXPENSE"),  # non-P&L read as P&L
        ("LOAN_PRINCIPAL", None),  # no answer
        ("OTHER_EXPENSE", "LOAN_PRINCIPAL"),  # loan interest read as principal
        ("INVESTMENT_TRADE", "PET_CARE"),  # outside the catalog
        ("REFUND", "OTHER_INCOME"),  # wrong, into an other bucket
    ]
    score = classification_score.score(pairs, CATALOG)
    assert (score["total"], score["correct"], score["accuracy_percent"]) == (
        10,
        3,
        "30.0",
    )
    assert (score["no_answer"], score["off_catalog"]) == (1, 1)
    assert score["per_category"]["TRANSFER"] == {
        "labelled": 2,
        "correct": 1,
        "answered": 1,
    }
    assert score["per_category"]["OTHER_EXPENSE"] == {
        "labelled": 2,
        "correct": 1,
        "answered": 3,
    }
    assert score["per_category"]["SALARY"] == {
        "labelled": 1,
        "correct": 1,
        "answered": 1,
    }
    assert score["per_category"]["GROCERIES"] == {
        "labelled": 0,
        "correct": 0,
        "answered": 0,
    }
    empty = dict.fromkeys(classification_score.CONFUSION_COLUMNS, 0)
    assert score["non_pnl_confusion"] == {
        "TRANSFER": {**empty, "TRANSFER": 1, "INVESTMENT_TRADE": 1},
        "CARD_REPAYMENT": {**empty, "P&L": 1},
        "LOAN_PRINCIPAL": {**empty, "none": 1},
        "INVESTMENT_TRADE": {**empty, "none": 1},
        "P&L": {**empty, "LOAN_PRINCIPAL": 1, "P&L": 4},
    }
    # 4 of the 10 answers are OTHER_*, and 3 of those 4 carry another label.
    assert score["other_bucket"] == {"answered": 4, "wrong": 3, "share_percent": "40.0"}


def test_the_scorer_refuses_an_empty_set() -> None:
    with pytest.raises(ValueError, match="no rows"):
        classification_score.score([], CATALOG)


def test_the_scorer_and_the_product_name_the_same_groups() -> None:
    assert set(classification_score.NON_PNL) == {c.value for c in NON_PNL_CATEGORIES}
    assert set(classification_score.OTHER_BUCKETS) == {
        c.value for c in REVIEW_ONLY_CATEGORIES
    }


# --- the labelled set --------------------------------------------------------


def _labelled():
    return report_tool.load_labelled_set(ROOT / report_tool.LABELLED_SET)


def test_the_labelled_set_covers_every_category_with_a_reason_each() -> None:
    labelled = _labelled()
    rows = labelled.rows
    assert len(rows) == TOTAL == sum(LABEL_COUNTS.values())
    assert Counter(row.category for row in rows) == LABEL_COUNTS
    assert set(LABEL_COUNTS) == set(CATALOG)
    assert len({row.id for row in rows}) == TOTAL
    assert (
        len({(row.statement, row.description, row.direction) for row in rows}) == TOTAL
    )
    for row in rows:
        assert row.reason.strip() and "\n" not in row.reason, row.id
        assert isinstance(row.amount, Decimal) and row.amount > 0, row.id
        # A label must be one that the product can book for this direction.
        assert category_fits_direction(
            TransactionCategory(row.category), row.direction_value
        ), row.id


def test_each_statement_holds_its_own_currency_and_period() -> None:
    labelled = _labelled()
    assert {s.currency for s in labelled.statements} == {"SGD", "HKD", "CNY"}
    for statement in labelled.statements:
        rows = labelled.rows_of(statement.key)
        assert rows, statement.key
        assert [r.date for r in rows] == sorted(r.date for r in rows)
        assert all(
            statement.period_start <= r.date <= statement.period_end for r in rows
        )
        assert statement.custody_account in {a.name for a in labelled.own_accounts}


def test_the_context_lists_own_accounts_in_the_order_of_their_names() -> None:
    labelled = _labelled()
    assert [s.key for s in labelled.statements] == ["sg", "hk", "cn"]
    context = report_tool.statement_context(labelled, "sg")
    names = sorted(account.name for account in labelled.own_accounts)
    assert len(context.own_accounts) == len(names) > 5
    by_name = {a.name: a for a in labelled.own_accounts}
    assert list(context.own_accounts) == [by_name[name].line() for name in names]
    seen = {
        (line.account, line.type, line.currency, line.nature)
        for line in context.own_accounts
    }
    assert ("DBS *4821", "ASSET", "SGD", "cash") in seen
    assert ("Brokerage - Moomoo SG", "ASSET", "SGD", "cash") in seen
    assert ("UOB *1208", "LIABILITY", "SGD", "credit_card") in seen


@pytest.mark.parametrize("key", ["sg", "hk", "cn"])
def test_the_baseline_context_is_the_context_of_a_classify_run(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    """The code of production builds the context from the synthetic accounts.

    Its three database reads answer from the labelled set; the accounts come back in the
    order of their names, as the query of production asks.
    """
    from src.extraction.extension import statement_classification_run as run
    from src.ledger import AccountNature, AccountType

    labelled = _labelled()
    [wanted] = [s for s in labelled.statements if s.key == key]
    accounts = {
        own.name: SimpleNamespace(
            id=uuid4(),
            name=own.name,
            type=AccountType(own.type),
            currency=own.currency,
            nature=AccountNature(own.nature),
        )
        for own in labelled.own_accounts
    }
    bindings = [
        SimpleNamespace(
            account_id=accounts[own.name].id,
            institution=own.institution,
            account_last4=own.last4,
        )
        for own in labelled.own_accounts
        if own.institution
    ]

    async def account_by_id(_session, account_id):
        return next(a for a in accounts.values() if a.id == account_id)

    async def custody_accounts(_session, *, user_id, limit, include_system):
        assert not include_system
        return [accounts[name] for name in sorted(accounts)][:limit]

    class _Session:
        async def execute(self, _query):
            return SimpleNamespace(
                scalars=lambda: SimpleNamespace(all=lambda: bindings)
            )

    monkeypatch.setattr(run, "get_account_by_id", account_by_id)
    monkeypatch.setattr(run, "list_active_custody_accounts", custody_accounts)
    statement = SimpleNamespace(
        institution=wanted.institution,
        currency=wanted.currency,
        account_last4=wanted.account_last4,
        period_start=wanted.period_start,
        period_end=wanted.period_end,
        account_id=accounts[wanted.custody_account].id,
    )

    built = asyncio.run(run._build_statement_context(_Session(), statement, uuid4()))

    assert built == report_tool.statement_context(labelled, key)


# --- record, replay, report --------------------------------------------------


class _Stub(BaseHTTPRequestHandler):
    """Answer each row of a classification request with one category, streamed as the provider does."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        fault = self.server.fault(body)
        if (
            fault == "drop"
        ):  # close the connection with no response, as a lost connection does
            self.close_connection = True
            return
        if fault:
            self.send_response(fault)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
            return
        category, confidence = self.server.answer(body)
        prompt = body["messages"][-1]["content"]
        rows = [
            json.loads(line)
            for line in prompt.splitlines()
            if line.startswith('{"index": ')
        ]
        text = json.dumps(
            [
                {
                    "index": r["index"],
                    "category": category,
                    "confidence": confidence,
                    "reason": "stub",
                }
                for r in rows
            ]
        )
        frames = [
            {"delta": {"role": "assistant", "content": text}, "finish_reason": None},
            {"delta": {}, "finish_reason": "stop"},
        ]
        reply = b"".join(
            b"data: "
            + json.dumps(
                {
                    "id": "stub",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": body["model"],
                    "choices": [{"index": 0, **frame}],
                }
            ).encode()
            + b"\n\n"
            for frame in frames
        )
        reply += b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)


@pytest.fixture
def stub() -> Iterator[ThreadingHTTPServer]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    server.requests, server.fault = [], lambda _body: None
    server.answer = lambda _body: ("DINING", 90)
    server.url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _report(
    tmp_path: Path, recording: Path, *extra: str, base_url: str | None = None
) -> tuple[dict, str]:
    out, page = (
        tmp_path / "classification_report.json",
        tmp_path / "classification_report.md",
    )
    argv = [
        "--root",
        str(ROOT),
        "--recording",
        str(recording),
        "--json",
        str(out),
        "--markdown",
        str(page),
        *extra,
    ]
    assert report_tool.main(argv, base_url=base_url) == 0
    return json.loads(out.read_text()), page.read_text()


def test_without_a_recording_the_board_says_pending_and_shows_no_number(
    tmp_path: Path,
) -> None:
    report, page = _report(tmp_path, tmp_path / "recording.yaml")
    assert report["status"] == "pending_recording"
    assert report["score"] is None and report["last_measured"] is None
    assert "pending recording" in page and "%" not in page
    assert report_tool.RECORD_COMMAND in page
    assert (
        report["prompt_template_version"]
        == templates.CLASSIFICATION_PROMPT_TEMPLATE_VERSION
    )
    assert report["labelled_rows"] == TOTAL


def test_the_board_recording_is_stored_compressed_and_holds_no_key(
    tmp_path: Path, stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file of the board stays under the large-file limit, and its content is what was recorded."""
    assert report_tool.RECORDING.endswith(".yaml.gz")
    recording = tmp_path / "recording.yaml.gz"
    monkeypatch.setenv("LLM_API_KEY", "stub-key-not-real")
    argv = ["--root", str(ROOT), "--recording", str(recording), "--record"]
    assert report_tool.main(argv, base_url=stub.url) == 0
    packed = recording.read_bytes()
    text = gzip.decompress(packed).decode()
    assert "interactions:" in text and "stub-key-not-real" not in text
    assert len(packed) < len(text) // 3
    # A second write of the same content gives the same bytes, so a re-run makes no diff by itself.
    assert packed[4:8] == b"\x00\x00\x00\x00"
    report, _ = _report(tmp_path, recording, base_url=stub.url)
    assert report["status"] == "measured"


def test_a_recording_replays_to_the_score_with_no_server_and_no_key(
    tmp_path: Path, stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = tmp_path / "recording.yaml"
    monkeypatch.setenv("LLM_API_KEY", "stub-key-not-real")
    assert (
        report_tool.main(
            ["--root", str(ROOT), "--recording", str(recording), "--record"],
            base_url=stub.url,
        )
        == 0
    )
    text = recording.read_text()
    assert "stub-key-not-real" not in text
    # The path of production: one statement context per prompt, and a high-effort pass over the hard rows.
    prompts = [body["messages"][-1]["content"] for body in stub.requests]
    assert all("Statement & user account context" in prompt for prompt in prompts)
    assert {body.get("reasoning_effort") for body in stub.requests} == {"low", "high"}

    stub.shutdown()
    stub.server_close()
    monkeypatch.delenv("LLM_API_KEY")
    report, page = _report(tmp_path, recording, base_url=stub.url)
    assert report["status"] == "measured"
    # The stub answered DINING for every row, and 6 rows are labelled DINING.
    assert (
        report["score"]["correct"],
        report["score"]["total"],
        report["score"]["accuracy_percent"],
    ) == (
        6,
        TOTAL,
        "5.4",
    )
    assert report["score"]["per_category"]["DINING"] == {
        "labelled": 6,
        "correct": 6,
        "answered": TOTAL,
    }
    assert "6 of 111 (5.4%)" in page
    assert (
        "one sample" in page
    )  # a single score moves between runs, and the reader is told
    assert report["last_measured"]["correct"] == 6


def test_the_answers_of_the_high_effort_pass_count(
    tmp_path: Path, stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every first answer is unsure, so every row is hard. Production re-asks up to 40 rows of a statement."""
    stub.answer = lambda body: (
        ("TRANSFER", 99) if body.get("reasoning_effort") == "high" else ("DINING", 50)
    )
    recording = tmp_path / "recording.yaml"
    monkeypatch.setenv("LLM_API_KEY", "stub-key-not-real")
    assert (
        report_tool.main(
            ["--root", str(ROOT), "--recording", str(recording), "--record"],
            base_url=stub.url,
        )
        == 0
    )
    report, _ = _report(tmp_path, recording, base_url=stub.url)
    # The statements hold 53, 28 and 30 rows: 40 + 28 + 30 are asked again.
    assert report["score"]["per_category"]["TRANSFER"]["answered"] == 98
    assert report["score"]["per_category"]["DINING"]["answered"] == 13


def test_a_changed_prompt_makes_the_recording_stale_and_shows_the_last_number(
    tmp_path: Path, stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = tmp_path / "recording.yaml"
    monkeypatch.setenv("LLM_API_KEY", "stub-key-not-real")
    assert (
        report_tool.main(
            ["--root", str(ROOT), "--recording", str(recording), "--record"],
            base_url=stub.url,
        )
        == 0
    )
    before, _ = _report(tmp_path, recording, base_url=stub.url)
    previous = tmp_path / "previous.json"
    previous.write_text(json.dumps(before))

    monkeypatch.setattr(
        templates, "OTHER_BUCKET_GUIDANCE", " Prefer a specific category. "
    )
    report, page = _report(
        tmp_path, recording, "--previous", str(previous), base_url=stub.url
    )
    assert report["status"] == "stale_recording" and report["score"] is None
    assert "recording is stale" in page
    # The number of the earlier run stays visible, named with its version. It is not the number of this prompt.
    assert report["last_measured"] == before["last_measured"]
    assert f"prompt template version {before['prompt_template_version']}" in page
    assert "6 of 111 (5.4%)" in page


def test_the_delta_compares_two_measurements_of_the_same_set(
    tmp_path: Path, stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = tmp_path / "recording.yaml"
    monkeypatch.setenv("LLM_API_KEY", "stub-key-not-real")
    assert (
        report_tool.main(
            ["--root", str(ROOT), "--recording", str(recording), "--record"],
            base_url=stub.url,
        )
        == 0
    )
    now, _ = _report(tmp_path, recording, base_url=stub.url)
    previous = tmp_path / "previous.json"

    previous.write_text(
        json.dumps({**now, "last_measured": {**now["last_measured"], "correct": 4}})
    )
    _, page = _report(
        tmp_path, recording, "--previous", str(previous), base_url=stub.url
    )
    assert "+2 correct" in page

    changed = {**now["last_measured"], "correct": 4, "set_digest": "another set"}
    previous.write_text(json.dumps({**now, "last_measured": changed}))
    _, page = _report(
        tmp_path, recording, "--previous", str(previous), base_url=stub.url
    )
    assert "+2 correct" not in page and "labelled set changed" in page


def _record(recording: Path, stub, category: str) -> None:
    """Record one sample in which the model answers ``category`` for every row."""
    stub.answer = lambda _body: (category, 90)
    argv = ["--root", str(ROOT), "--recording", str(recording), "--record"]
    assert report_tool.main(argv, base_url=stub.url) == 0


def _board(tmp_path: Path, stub, *extra: str) -> tuple[dict, str]:
    """The report as the board step runs it: no recording is named."""
    out, page = tmp_path / "board.json", tmp_path / "board.md"
    argv = ["--root", str(ROOT), "--json", str(out), "--markdown", str(page), *extra]
    assert report_tool.main(argv, base_url=stub.url) == 0
    return json.loads(out.read_text()), page.read_text()


def test_each_sample_beside_the_recording_is_scored_and_the_range_is_shown(
    tmp_path: Path, stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One recording is one sample. The board replays all of them and does not state one number for them."""
    monkeypatch.setattr(report_tool, "RECORDING", str(tmp_path / "recording.yaml.gz"))
    monkeypatch.setenv("LLM_API_KEY", "stub-key-not-real")
    # 6 rows are labelled DINING, 8 TRANSFER and 7 FEES.
    _record(tmp_path / "recording.yaml.gz", stub, "DINING")
    _record(tmp_path / "recording.2.yaml.gz", stub, "TRANSFER")
    _record(tmp_path / "recording.3.yaml.gz", stub, "FEES")

    report, page = _board(tmp_path, stub)

    assert [
        (run["recording"], run["status"], run["correct"], run["accuracy_percent"])
        for run in report["runs"]
    ] == [
        ("recording.yaml.gz", "measured", 6, "5.4"),
        ("recording.2.yaml.gz", "measured", 8, "7.2"),
        ("recording.3.yaml.gz", "measured", 7, "6.3"),
    ]
    assert report["range"] == {"recordings": 3, "lowest": 6, "highest": 8}
    assert "**Accuracy: 6 to 8 of 111 over 3 recordings.**" in page
    for name in ("recording.yaml.gz", "recording.2.yaml.gz", "recording.3.yaml.gz"):
        assert f"| {name} | measured |" in page
    assert report["score"]["correct"] == 6  # the tables are of the first recording

    # An earlier measurement of several recordings is shown as its range, with no signed change.
    previous = tmp_path / "previous.json"
    earlier = {**report["last_measured"], "lowest": 4, "highest": 5}
    previous.write_text(json.dumps({**report, "last_measured": earlier}))
    _, page = _board(tmp_path, stub, "--previous", str(previous))
    assert "4 to 5 of 111 over 3 recordings" in page
    assert "correct against" not in page

    # An earlier measurement of one recording gets no signed change from several recordings either.
    one = {
        k: v for k, v in earlier.items() if k not in ("recordings", "lowest", "highest")
    }
    previous.write_text(json.dumps({**report, "last_measured": {**one, "correct": 4}}))
    _, page = _board(tmp_path, stub, "--previous", str(previous))
    assert "4 of 111" in page and "correct against" not in page


def test_a_stale_sample_is_named_and_left_out_of_the_range(
    tmp_path: Path, stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(report_tool, "RECORDING", str(tmp_path / "recording.yaml.gz"))
    monkeypatch.setenv("LLM_API_KEY", "stub-key-not-real")
    _record(tmp_path / "recording.yaml.gz", stub, "DINING")
    with monkeypatch.context() as older_prompt:
        older_prompt.setattr(templates, "OTHER_BUCKET_GUIDANCE", " An older sentence. ")
        _record(tmp_path / "recording.2.yaml.gz", stub, "TRANSFER")

    report, page = _board(tmp_path, stub)

    assert [(run["status"], run["correct"]) for run in report["runs"]] == [
        ("measured", 6),
        ("stale_recording", None),
    ]
    assert report["range"] == {"recordings": 1, "lowest": 6, "highest": 6}
    assert "| recording.2.yaml.gz | stale_recording |" in page
    assert "**Accuracy: 6 of 111 (5.4%).**" in page and "over 2 recordings" not in page


def test_named_recordings_are_reported_as_named_and_only_one_can_be_recorded(
    tmp_path: Path, stub, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "stub-key-not-real")
    first, second = tmp_path / "a.yaml", tmp_path / "b.yaml"
    _record(first, stub, "DINING")
    _record(second, stub, "TRANSFER")

    report, _ = _report(tmp_path, first, "--recording", str(second), base_url=stub.url)
    assert [(run["recording"], run["correct"]) for run in report["runs"]] == [
        ("a.yaml", 6),
        ("b.yaml", 8),
    ]

    before = second.read_bytes()
    argv = ["--root", str(ROOT), "--recording", str(first)]
    argv += ["--recording", str(second), "--record"]
    assert report_tool.main(argv, base_url=stub.url) == 2
    assert second.read_bytes() == before and "one" in capsys.readouterr().err


def test_a_recorded_request_that_is_no_longer_sent_makes_the_recording_stale(
    tmp_path: Path, stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub.answer = lambda _body: (
        "DINING",
        50,
    )  # unsure: the recording holds the high-effort pass too
    recording = tmp_path / "recording.yaml"
    monkeypatch.setenv("LLM_API_KEY", "stub-key-not-real")
    assert (
        report_tool.main(
            ["--root", str(ROOT), "--recording", str(recording), "--record"],
            base_url=stub.url,
        )
        == 0
    )

    monkeypatch.setattr(
        "src.reconciliation.classify_escalation_scope", contextlib.nullcontext
    )
    report, _ = _report(tmp_path, recording, base_url=stub.url)
    assert (report["status"], report["score"]) == ("stale_recording", None)


def test_a_high_effort_request_with_no_recorded_answer_is_stale_and_not_swallowed(
    tmp_path: Path, stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production ignores a failed high-effort call. A replay must not: it would report the first pass alone."""
    recording = tmp_path / "recording.yaml"
    monkeypatch.setenv("LLM_API_KEY", "stub-key-not-real")
    with monkeypatch.context() as first_pass_only:
        first_pass_only.setattr(
            "src.reconciliation.classify_escalation_scope", contextlib.nullcontext
        )
        argv = ["--root", str(ROOT), "--recording", str(recording), "--record"]
        assert report_tool.main(argv, base_url=stub.url) == 0

    report, _ = _report(tmp_path, recording, base_url=stub.url)
    assert (report["status"], report["score"]) == ("stale_recording", None)


@pytest.mark.parametrize(
    ("only_high_effort", "fault"),
    [(False, 401), (False, 500), (True, 500), (True, "drop")],
    ids=[
        "refused",
        "server-error",
        "high-effort-server-error",
        "high-effort-lost-connection",
    ],
)
def test_a_failed_recording_keeps_the_old_file(
    tmp_path: Path,
    stub,
    monkeypatch: pytest.MonkeyPatch,
    only_high_effort: bool,
    fault: int | str,
) -> None:
    """A failed high-effort call is silent in production, so a recording with one would measure less."""
    stub.answer = lambda _body: ("DINING", 50)
    recording = tmp_path / "recording.yaml"
    monkeypatch.setenv("LLM_API_KEY", "stub-key-not-real")
    record = ["--root", str(ROOT), "--recording", str(recording), "--record"]
    assert report_tool.main(record, base_url=stub.url) == 0
    earlier = recording.read_bytes()

    stub.fault = lambda body: (
        fault
        if not only_high_effort or body.get("reasoning_effort") == "high"
        else None
    )
    assert report_tool.main(record, base_url=stub.url) == 1
    assert recording.read_bytes() == earlier
    assert [
        p.name for p in tmp_path.iterdir() if p.suffix == ".yaml" or p.is_dir()
    ] == ["recording.yaml"]


def test_recording_without_a_key_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    recording = tmp_path / "recording.yaml"
    assert (
        report_tool.main(
            ["--root", str(ROOT), "--recording", str(recording), "--record"]
        )
        == 2
    )
    assert not recording.exists() and "LLM_API_KEY" in capsys.readouterr().err


def test_the_tool_runs_from_the_repository_root_as_the_board_step_runs_it(
    tmp_path: Path,
) -> None:
    """A new interpreter with no settings of the developer: the pending or measured state needs no service."""
    import subprocess

    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "common.testing.classification_report",
            "--json",
            str(tmp_path / "r.json"),
        ],
        cwd=ROOT,
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert "## Classification baseline" in done.stdout
    assert json.loads((tmp_path / "r.json").read_text())["labelled_rows"] == TOTAL
