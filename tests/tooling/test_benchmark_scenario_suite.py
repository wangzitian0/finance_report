"""Core smoke contract tests for financial scenario benchmarks."""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.benchmarks.oracles import assert_triple_accounting_articulation
import yaml  # noqa: E402
from infra2_sdk.delivery import RuntimeHooksManifest  # noqa: E402
from common.testing.matrix import CORE_E2E_MARKER  # noqa: E402
from tests.tooling.hook_text import hook_text  # noqa: E402
import csv  # noqa: E402
import io  # noqa: E402
from unittest.mock import MagicMock  # noqa: E402
from tests.benchmarks.benchmark_summary import extract_summary_data  # noqa: E402
from tests.benchmarks.cases import case_3  # noqa: E402
from tests.benchmarks.statement_generators import (
    generate_credit_card_repayment_bank_csv,
)  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "apps" / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "apps" / "backend"))


def test_core_e2e_marker_and_benchmark_manifest() -> None:
    assert CORE_E2E_MARKER == "(smoke or e2e) and not llm"
    manifest = RuntimeHooksManifest.from_file(REPO_ROOT / "runtime-hooks.manifest.json")
    assert "common.testing.test_selection --stage core_e2e --run" in hook_text(
        manifest, "staging.post"
    )
    assert "tests.benchmarks.run_financial_scenario_benchmark" in hook_text(
        manifest, "scheduled_audit"
    )
    bench_manifest = yaml.safe_load(
        (REPO_ROOT / "tests/fixtures/benchmarks/manifest.yaml").read_text()
    )
    assert bench_manifest["version"] == "2.2"
    assert len(bench_manifest["fixtures"]) == 20


def test_benchmark_generators_oracle_and_case_3_smoke() -> None:
    csv_bytes = generate_credit_card_repayment_bank_csv(
        opening_balance=Decimal("10000.00")
    )
    rows = list(csv.DictReader(io.StringIO(csv_bytes.decode("utf-8"))))
    assert len(rows) == 1 and Decimal(rows[0]["Statement Closing Balance"]) == Decimal(
        "8800.00"
    )

    valid_bs = {
        "total_assets": "24200.00",
        "total_liabilities": "0.00",
        "total_equity": "15450.75",
        "net_income": "8749.25",
        "unrealized_fx_gain_loss": "0.00",
        "cta_adjustment": "0.00",
        "net_worth_adjustment_gain_loss": "0.00",
        "equation_delta": "0.00",
        "is_balanced": True,
    }
    assert_triple_accounting_articulation(valid_bs, {"net_income": "8749.25"})
    with pytest.raises(AssertionError, match="Balance Sheet not balanced"):
        assert_triple_accounting_articulation(
            {**valid_bs, "is_balanced": False}, {"net_income": "8749.25"}
        )

    runner = MagicMock()
    runner.create_ephemeral_client.return_value = (MagicMock(), "c3@test.example", {})
    runner.create_account.side_effect = [
        {"id": "cc-1"},
        {"id": "exp-1"},
        {"id": "rnd-1"},
    ]
    runner.upload_statement.return_value = "stmt-cc"
    runner.wait_for_statement_parsed.return_value = {
        "opening_balance": "10000.00",
        "closing_balance": "8800.00",
    }
    runner.get_balance_sheet.side_effect = [
        {
            "total_assets": "8800.00",
            "total_liabilities": "0.00",
            "total_equity": "10000.00",
            "net_income": "-1200.00",
            "equation_delta": "0.00",
            "is_balanced": True,
        },
        {
            "total_assets": "8800.02",
            "total_liabilities": "0.00",
            "total_equity": "10000.00",
            "net_income": "-1199.98",
            "equation_delta": "0.00",
            "is_balanced": True,
        },
    ]
    runner.get_income_statement.return_value = {
        "total_income": "0.00",
        "total_expenses": "1200.00",
        "net_income": "-1200.00",
    }
    runner.run_reconciliation.return_value = {"matches_created": 1}
    runner.accept_reconciliation_matches.return_value = 1
    runner.post_reconciliation_adjustment.return_value = {
        "difference": "0.02",
        "journal_entry_id": "je-adj-1",
    }

    res = case_3.execute_case_3(runner)
    assert res.status == "PASS"
    summary = extract_summary_data(
        {
            "summary": {"total": 1, "passed": 1, "failed": 0, "success": True},
            "results": [
                {"case_id": "case_3", "status": "PASS", "details": res.details}
            ],
        }
    )
    assert summary["cases_passed"] == 1
    assert summary["case_verdicts"] == {"3": "PASS"}
    assert summary["uc_coverage"].endswith("/29")

    skipped_summary = extract_summary_data(
        {
            "summary": {
                "total": 2,
                "passed": 1,
                "skipped": 1,
                "failed": 0,
                "success": True,
            },
            "results": [
                {"case_id": "case_1", "status": "PASS", "details": {}},
                {"case_id": "case_2", "status": "SKIPPED", "details": {}},
            ],
        }
    )
    assert skipped_summary["case_verdicts"] == {"1": "PASS", "2": "SKIPPED"}
    from tests.benchmarks.benchmark_summary import NOT_RUN, _verdict

    assert _verdict([{"status": "SKIPPED"}]) == "SKIPPED"
    assert _verdict([None]) == NOT_RUN
    assert _verdict([]) == NOT_RUN
    from tests.benchmarks.case_types import (
        DOMAIN_TO_CASES,
        UC_TO_CASES,
        get_case_to_ucs,
    )

    assert "extraction" in DOMAIN_TO_CASES and "UC-50" in UC_TO_CASES
    assert "UC-50" in get_case_to_ucs().get("case_1", set())


def test_parse_chat_sse_stream_accumulates_deltas_raises_on_error_and_supports_plain_fallback() -> (
    None
):
    """Merged from test_sse_chat_and_oracle_resilience: shared `/api/chat` SSE parsing."""
    from common.testing.sse_chat import ParsedChatStream, parse_chat_sse_stream

    body = (
        'event: meta\ndata: {"session_id": "s-1", "model_name": "meta-model"}\n\n'
        'event: delta\ndata: {"text": "Net worth "}\n\n'
        'event: delta\ndata: {"text": "is SGD 8500.00."}\n\n'
        "event: done\ndata: {}\n\n"
    )
    headers = {
        "X-Advisor-Metadata": json.dumps(
            {
                "citations": [
                    {"metric": "balance_sheet.total_equity", "value": "8500.00"}
                ],
                "actions": [],
            }
        ),
        "X-Model-Name": "header-model",
    }
    parsed = parse_chat_sse_stream(body, headers)
    assert isinstance(parsed, ParsedChatStream)
    assert parsed.text == "Net worth is SGD 8500.00."
    assert parsed.session_id == "s-1"
    assert parsed.model_name == "header-model"
    assert parsed.advisor_metadata == {
        "citations": [{"metric": "balance_sheet.total_equity", "value": "8500.00"}],
        "actions": [],
    }

    with pytest.raises(RuntimeError, match="AI service temporarily unavailable"):
        parse_chat_sse_stream(
            'event: meta\ndata: {"session_id": "s-2"}\n\n'
            'event: error\ndata: {"error": "AI service temporarily unavailable."}\n\n'
        )
    plain = parse_chat_sse_stream("Plain text response", {"x-model-name": "m1"})
    assert plain.text == "Plain text response"
    assert plain.model_name == "m1"


def test_oracle_excludes_1199_processing_and_handles_rejected_or_timed_out_statements(
    tmp_path: Path,
) -> None:
    """Merged from test_sse_chat_and_oracle_resilience: oracle exclusion, rejection, timeout & 2-worker progress."""
    from common.testing import matrix
    from tests.benchmarks import pdf_corpus_oracle as oracle_mod

    assert oracle_mod._is_clearing_or_investment_row(
        {"code": "1199", "name": "Transit"}
    )
    assert oracle_mod._is_clearing_or_investment_row(
        {"code": "1300", "name": "Holdings"}
    )
    bs_liability_only_with_transit = {
        "assets": [
            {"code": "1199", "name": "Processing", "amount": "1200.00"},
            {"code": "1300", "name": "Investments", "amount": "5000.00"},
        ],
        "liabilities": [{"code": "2100", "name": "Card", "amount": "650.00"}],
        "total_assets": "6200.00",
    }
    assert oracle_mod._extract_bs_cash_balance(
        bs_liability_only_with_transit
    ) == Decimal("0.00")
    assert oracle_mod._extract_bs_cash_and_transit_balance(
        bs_liability_only_with_transit
    ) == Decimal("0.00")
    bs_bank_with_transit_and_inv = {
        "assets": [
            {"code": "AUTO-BANK", "name": "DBS Bank", "amount": "15242.05"},
            {"code": "1199", "name": "Processing", "amount": "300.00"},
            {"code": "1300", "name": "Investments", "amount": "5000.00"},
            {"code": "1310", "name": "Investments", "amount": "1000.00"},
        ],
        "liabilities": [],
        "total_assets": "21542.05",
    }
    assert oracle_mod._extract_bs_cash_balance(bs_bank_with_transit_and_inv) == Decimal(
        "15242.05"
    )
    assert oracle_mod._extract_bs_cash_and_transit_balance(
        bs_bank_with_transit_and_inv
    ) == Decimal("15542.05")

    class _RejectedClient:
        def post(self, path: str, **_kw: Any) -> Any:
            return type(
                "_Resp",
                (),
                {
                    "status_code": 202,
                    "text": "",
                    "json": lambda self: {"id": "stmt-rej"},
                },
            )()

        def get(self, path: str, **_kw: Any) -> Any:
            if path.endswith("/runs"):
                return type(
                    "_Resp", (), {"status_code": 200, "json": lambda self: {"runs": []}}
                )()
            return type(
                "_Resp",
                (),
                {
                    "status_code": 200,
                    "json": lambda self: {
                        "status": "rejected",
                        "issue_codes": ["balance_mismatch"],
                        "extraction_metadata": {
                            "quarantined_transactions": [{"amount": "10.00"}]
                        },
                    },
                },
            )()

        def delete(self, _path: str) -> Any:
            return type("_Resp", (), {"status_code": 204})()

    spec = oracle_mod.load_pdf_benchmark_corpus()[0]
    rej = oracle_mod.run_live_pdf_statement_verification(_RejectedClient(), spec)
    assert rej["statement_status"] == "rejected"
    assert rej["issue_codes"] == ["balance_mismatch"]
    assert rej["quarantined_row_count"] == 1
    assert rej["comparison"]["passed"] is False
    assert oracle_mod._classify_oracle_error(rej) == "STATEMENT_REJECTED"

    assert matrix.stage_parallelism(matrix.STAGING_AI_OCR_STAGE) == 2
    manifest = json.loads(
        (oracle_mod.REPO_ROOT / "runtime-hooks.manifest.json").read_text()
    )
    by_id = {c["id"]: c for c in manifest["checks"]}
    assert "--max-workers 2" in " ".join(by_id["pdf_corpus_oracle"]["argv"])

    seen_counts: list[int] = []
    specs = oracle_mod.load_pdf_benchmark_corpus()[:2]
    summary_path = tmp_path / "partial_summary.json"

    def _on_progress(partial: list[dict[str, Any]]) -> None:
        seen_counts.append(len(partial))
        rep = oracle_mod._build_oracle_report_data(
            partial, manifest_version="2.2", app_url=None
        )
        oracle_mod._save_oracle_outputs(
            rep, json_report=None, output_summary=summary_path
        )

    results = oracle_mod._execute_fixtures(
        specs, app_url=None, max_workers=2, on_progress=_on_progress
    )
    assert len(results) == 2 and seen_counts == [1, 2]
    assert json.loads(summary_path.read_text(encoding="utf-8"))["fixtures_total"] == 2

    deleted_paths: list[str] = []

    class _TimeoutClient:
        def post(self, path: str, **_kw: Any) -> Any:
            return type(
                "_Resp",
                (),
                {
                    "status_code": 202,
                    "text": "",
                    "json": lambda self: {"id": "stmt-to"},
                },
            )()

        def get(self, _path: str, **_kw: Any) -> Any:
            return type(
                "_Resp",
                (),
                {"status_code": 200, "json": lambda self: {"status": "parsing"}},
            )()

        def delete(self, path: str) -> Any:
            deleted_paths.append(path)
            return type("_Resp", (), {"status_code": 204})()

    with pytest.raises(TimeoutError, match="stmt-to"):
        oracle_mod.run_live_pdf_statement_verification(
            _TimeoutClient(),
            spec,
            poll_timeout_seconds=Decimal("0"),
            poll_interval_seconds=Decimal("0"),
        )
    assert deleted_paths == ["/api/statements/stmt-to"]

    rep = oracle_mod._build_oracle_report_data(
        [
            {"fixture_id": "a", "status": "PASS", "duration_seconds": 100.0},
            {"fixture_id": "b", "status": "PASS", "duration_seconds": 120.0},
        ],
        manifest_version="2.2",
        app_url=None,
        wall_duration_seconds=125.4321,
    )
    assert rep["summary"]["duration_seconds"] == 125.432


def test_scenario_benchmark_dispatch_emits_incremental_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Merged from test_sse_chat_and_oracle_resilience: incremental benchmark dispatch callback."""
    from tests.benchmarks import run_financial_scenario_benchmark as scen_mod
    from tests.benchmarks.case_types import CaseResult

    monkeypatch.setattr(
        scen_mod,
        "execute_case_1",
        lambda _runner: CaseResult("case_1", "C1", "PASS", 1.0, {}),
    )
    monkeypatch.setattr(
        scen_mod,
        "execute_case_2",
        lambda _runner: CaseResult("case_2", "C2", "PASS", 2.0, {}),
    )
    seen_case_counts: list[int] = []
    res = scen_mod._dispatch_cases(
        scen_mod.ScenarioBenchmarkRunner(base_url="http://localhost:8000"),
        "1,2",
        on_progress=lambda partial: seen_case_counts.append(len(partial)),
    )
    assert len(res) == 2 and seen_case_counts == [1, 2]


def test_scenario_dispatch_runs_cases_on_workers_with_a_runner_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `max_workers=2` two cases run at the same time (#3473).

    Each executor waits at a two-party barrier: a sequential loop would time the barrier out. Each
    case gets its own runner, results come back in case order, and the runner of the caller keeps
    the auth context of the last case, as a sequential run leaves it.
    """
    import threading

    from tests.benchmarks import run_financial_scenario_benchmark as scen_mod
    from tests.benchmarks.case_types import CaseResult

    meeting = threading.Barrier(2, timeout=10)
    runners_by_case: dict[str, object] = {}

    def _executor(case_id: str):
        def _run(runner) -> CaseResult:
            runners_by_case[case_id] = runner
            meeting.wait()
            runner.last_auth_context = {"case": case_id}
            return CaseResult(case_id, case_id.upper(), "PASS", 1.0, {})

        return _run

    for number in (1, 2, 3, 4):
        monkeypatch.setattr(
            scen_mod, f"execute_case_{number}", _executor(f"case_{number}")
        )
    caller_runner = scen_mod.ScenarioBenchmarkRunner(
        base_url="http://localhost:8000", timeout=33.0, verify=False, enable_ai=False
    )
    partial_sizes: list[list[str]] = []

    results = scen_mod._dispatch_cases(
        caller_runner,
        "1,2,3,4",
        on_progress=lambda partial: partial_sizes.append([r.case_id for r in partial]),
        max_workers=2,
    )

    assert [r.case_id for r in results] == ["case_1", "case_2", "case_3", "case_4"]
    assert partial_sizes[-1] == ["case_1", "case_2", "case_3", "case_4"]
    assert all(ids == sorted(ids) for ids in partial_sizes)
    used = list(runners_by_case.values())
    assert len({id(r) for r in used}) == 4 and caller_runner not in used
    assert all(
        (r.base_url, r.timeout, r.verify, r.enable_ai)
        == ("http://localhost:8000", 33.0, False, False)
        for r in used
    )
    assert caller_runner.last_auth_context == {"case": "case_4"}


def test_scenario_dispatch_on_workers_keeps_the_last_registered_auth_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A last case that fails before it registers a user leaves the earlier context in place.

    A sequential run leaves it so (`create_ephemeral_client` sets the context only after the
    registration); the UI case that follows the cases reuses it.
    """
    from tests.benchmarks import run_financial_scenario_benchmark as scen_mod
    from tests.benchmarks.case_types import CaseResult

    def _registers(runner) -> CaseResult:
        runner.last_auth_context = {"case": "case_1"}
        return CaseResult("case_1", "C1", "PASS", 1.0, {})

    def _fails_before_registering(runner) -> CaseResult:
        return CaseResult("case_2", "C2", "FAIL", 1.0, {})

    monkeypatch.setattr(scen_mod, "execute_case_1", _registers)
    monkeypatch.setattr(scen_mod, "execute_case_2", _fails_before_registering)
    runner = scen_mod.ScenarioBenchmarkRunner(base_url="http://localhost:8000")
    scen_mod._dispatch_cases(runner, "1,2", max_workers=2)
    assert runner.last_auth_context == {"case": "case_1"}


def test_scenario_dispatch_on_workers_starts_no_queued_case_after_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An error that escapes a case cancels the cases still queued, as the sequential loop stops.

    Cases 1 and 3 hold both workers while case 2 raises; case 4 is still queued and must not run.
    """
    import threading

    from tests.benchmarks import run_financial_scenario_benchmark as scen_mod
    from tests.benchmarks.case_types import CaseResult

    started: list[str] = []
    hold = threading.Event()

    def _holds(case_id: str):
        def _run(runner) -> CaseResult:
            started.append(case_id)
            hold.wait(2)
            return CaseResult(case_id, case_id.upper(), "PASS", 1.0, {})

        return _run

    def _raises(runner) -> CaseResult:
        started.append("case_2")
        raise RuntimeError("escaped the case")

    monkeypatch.setattr(scen_mod, "execute_case_1", _holds("case_1"))
    monkeypatch.setattr(scen_mod, "execute_case_2", _raises)
    monkeypatch.setattr(scen_mod, "execute_case_3", _holds("case_3"))
    monkeypatch.setattr(scen_mod, "execute_case_4", _holds("case_4"))
    runner = scen_mod.ScenarioBenchmarkRunner(base_url="http://localhost:8000")
    with pytest.raises(RuntimeError, match="escaped the case"):
        scen_mod._dispatch_cases(runner, "1,2,3,4", max_workers=2)
    assert "case_4" not in started


def test_scenario_dispatch_runs_in_sequence_on_the_given_runner_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.benchmarks import run_financial_scenario_benchmark as scen_mod
    from tests.benchmarks.case_types import CaseResult

    seen: list[object] = []

    def _run(runner) -> CaseResult:
        seen.append(runner)
        return CaseResult("case_1", "C1", "PASS", 1.0, {})

    monkeypatch.setattr(scen_mod, "execute_case_1", _run)
    monkeypatch.setattr(scen_mod, "execute_case_2", _run)
    runner = scen_mod.ScenarioBenchmarkRunner(base_url="http://localhost:8000")
    scen_mod._dispatch_cases(runner, "1,2")
    assert seen == [runner, runner]
    assert scen_mod._parse_args([]).max_workers == 1
    assert scen_mod._parse_args(["--max-workers", "2"]).max_workers == 2
    with pytest.raises(SystemExit):
        scen_mod._parse_args(["--max-workers", "0"])


def test_brokerage_pdf_fixtures_contain_holdings_table() -> None:
    import fitz

    generated_dir = REPO_ROOT / "tests/fixtures/pdf/generated"
    for stem in ("futu_statement_fixture", "moomoo_statement_fixture"):
        pdf_path = generated_dir / f"{stem}.pdf"
        expected_path = generated_dir / f"{stem}_expected.json"
        with fitz.open(pdf_path) as doc:
            full_text = "\n".join(page.get_text("text") for page in doc)
        assert "Holdings / Positions" in full_text, (
            f"{pdf_path.name} missing Holdings / Positions table"
        )
        expected = json.loads(expected_path.read_text(encoding="utf-8"))
        assert expected.get("positions"), (
            f"{expected_path.name} missing non-empty positions"
        )


def test_bench_sdk_version_mismatch_and_unknown_tag_diagnostics(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.benchmarks.run_financial_scenario_benchmark import _check_sdk_version
    from tests.e2e.deployment_pin import assert_pinned_deployment

    monkeypatch.setattr(
        "tests.benchmarks.run_financial_scenario_benchmark.read_sdk_pin",
        lambda _r: (
            "https://x/infra2_sdk-4.0.0-py3-none-any.whl",
            "0" * 64,
            "infra2_sdk-4.0.0-py3-none-any.whl",
        ),
    )
    monkeypatch.setattr("importlib.metadata.version", lambda _pkg: "3.8.0")
    warning = _check_sdk_version()
    assert (
        warning is not None
        and "4.0.0" in warning
        and "3.8.0" in warning
        and "4.0.0" in capsys.readouterr().err
    )

    with pytest.raises(AssertionError, match=r"unknown to local git.*COMMIT_REF"):
        assert_pinned_deployment(
            {"version": "024cc16", "git_sha": "024cc16"}, "v0.2.50", None
        )


def _approval_api(
    digest: str | None, approvals: list[dict], *, approve_status: int = 200
) -> httpx.Client:
    """Return a client for a fake API that records each approval body (#3025)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/review"):
            return httpx.Response(200, json={"source_result_digest": digest})
        if request.url.path.endswith("/approvals"):
            approvals.append(json.loads(request.content))
            return httpx.Response(
                approve_status,
                json={"status": "approved", "detail": "balance mismatch"},
            )
        return httpx.Response(200, json={"status": "parsed"})

    return httpx.Client(
        base_url="http://api.test", transport=httpx.MockTransport(handler)
    )


def test_benchmark_approvals_name_the_reviewed_extraction_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.benchmarks import run_financial_scenario_benchmark as runner_module

    monkeypatch.setattr(
        runner_module, "wait_for_statement_runs_sync", lambda *_args: None
    )
    runner = runner_module.ScenarioBenchmarkRunner("http://api.test")
    digest = "a" * 64
    sent: list[dict] = []
    runner.approve_statement(_approval_api(digest, sent), "stmt-1")
    runner.assert_approval_blocked_by_balance_mismatch(
        _approval_api(digest, sent, approve_status=400), "stmt-2"
    )
    assert sent == [
        {"create_account_if_missing": True, "expected_source_result_digest": digest},
        {"expected_source_result_digest": digest},
    ]

    sent_without_result: list[dict] = []
    runner.approve_statement(_approval_api(None, sent_without_result), "stmt-3")
    assert sent_without_result == [{"create_account_if_missing": True}]


def test_benchmark_block_check_rejects_a_missing_digest_refusal() -> None:
    """A 422 that asks for the digest is not a balance block (#3025)."""
    from tests.benchmarks.run_financial_scenario_benchmark import (
        ScenarioBenchmarkRunner,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/review"):
            return httpx.Response(200, json={"source_result_digest": None})
        return httpx.Response(
            422, json={"detail": "Send expected_source_result_digest."}
        )

    client = httpx.Client(
        base_url="http://api.test", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(RuntimeError, match="Expected balance mismatch approval block"):
        ScenarioBenchmarkRunner(
            "http://api.test"
        ).assert_approval_blocked_by_balance_mismatch(client, "stmt-1")


def test_financial_scenario_hook_emits_structured_json_and_summary(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace
    from tests.benchmarks.run_financial_scenario_benchmark import (
        _build_report_data,
        _save_reports,
    )
    from tests.benchmarks.case_types import CaseResult

    manifest = RuntimeHooksManifest.from_file(REPO_ROOT / "runtime-hooks.manifest.json")
    audit_text = hook_text(manifest, "scheduled_audit")
    assert "financial_scenario_benchmark.json" in audit_text
    assert "financial_scenario_benchmark_summary.json" in audit_text

    json_report = tmp_path / "bench.json"
    summary_report = tmp_path / "bench_summary.json"
    args = SimpleNamespace(
        version_ref="v0.2.99",
        app_url="https://report-staging.zitian.party",
        json_report=json_report,
        output_summary=summary_report,
    )
    results = [
        CaseResult(
            case_id="case_1",
            case_name="Case 1",
            status="PASS",
            duration_seconds=1.25,
            details={"equation_delta": "0.00"},
        )
    ]
    report = _build_report_data(args, results, True)
    _save_reports(args, report)
    assert json.loads(json_report.read_text(encoding="utf-8"))["summary"]["passed"] == 1
    assert json.loads(summary_report.read_text(encoding="utf-8"))["status"] == "PASS"


def test_ensure_corpus_pdf_fetches_and_verifies_sha256(tmp_path: Path) -> None:
    """Missing external PDFs fetch from download_url with strict sha256 verification (#3255)."""
    import hashlib
    from tests.benchmarks.pdf_corpus_oracle import (
        CorpusStatementSpec,
        ensure_corpus_pdf,
    )

    pdf_bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
    expected_sha = hashlib.sha256(pdf_bytes).hexdigest()
    spec = CorpusStatementSpec(
        fixture_id="ext_001",
        dimension="dimension_1_sg_retail_digital_sgd",
        source_platform="github",
        local_path="tests/fixtures/benchmarks/bankstatemently/ext_001.pdf",
        sha256=expected_sha,
        institution="TestBank",
        account_key="TestBank:0001",
        doc_type="bank_statement",
        currency="SGD",
        period_start="2025-01-01",
        period_end="2025-01-31",
        opening_balance=Decimal("100.00"),
        closing_balance=Decimal("100.00"),
        expected_txn_count=0,
        expected_inflows=Decimal("0.00"),
        expected_outflows=Decimal("0.00"),
        net_movement=Decimal("0.00"),
        download_url="https://example.invalid/ext_001.pdf",
    )

    class _FakeResp:
        def __init__(self, content: bytes) -> None:
            self.content = content

        def raise_for_status(self) -> None:
            return None

    fetched_path = ensure_corpus_pdf(
        spec, root_dir=tmp_path, getter=lambda _url: _FakeResp(pdf_bytes)
    )
    assert fetched_path.exists() and fetched_path.read_bytes() == pdf_bytes

    tampered = CorpusStatementSpec(**{**spec.__dict__, "local_path": "bad/ext_002.pdf"})
    with pytest.raises(ValueError, match="sha256"):
        ensure_corpus_pdf(
            tampered, root_dir=tmp_path, getter=lambda _url: _FakeResp(b"%PDF-tampered")
        )
    assert not (tmp_path / "bad/ext_002.pdf").exists()

    no_url = CorpusStatementSpec(
        **{**spec.__dict__, "local_path": "missing/none.pdf", "download_url": None}
    )
    with pytest.raises(FileNotFoundError):
        ensure_corpus_pdf(no_url, root_dir=tmp_path)


def test_pdf_corpus_oracle_and_scenario_ratchet_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ratchet gate passes >= floor when hard invariants hold, and hard-fails on equation breaks."""
    from tests.benchmarks import pdf_corpus_oracle as oracle_mod
    from tests.benchmarks.case_types import CaseResult
    from tests.benchmarks.run_financial_scenario_benchmark import (
        evaluate_scenario_ratchet,
        ScenarioBenchmarkRunner,
    )

    policy_file = tmp_path / "ratchet.json"
    policy_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "pdf_corpus_oracle": {
                    "floor_passed": 2,
                    "total_expected": 3,
                    "hard_invariants": ["fundamental_accounting_equation"],
                },
                "financial_scenario_benchmark": {
                    "floor_passed": 3,
                    "total_expected": 6,
                    "max_equation_delta": "0.00",
                },
            }
        ),
        encoding="utf-8",
    )
    policy = json.loads(policy_file.read_text(encoding="utf-8"))

    # 2/3 pass with hard invariants intact => ratchet gate passes, with P50/P95 & error_code_counts
    res_ok_ratchet = [
        {
            "fixture_id": "f1",
            "status": "PASS",
            "duration_seconds": 1.0,
            "comparison": {
                "passed": True,
                "invariants": [
                    {"invariant_id": "fundamental_accounting_equation", "passed": True}
                ],
                "failures": [],
            },
            "failures": [],
        },
        {
            "fixture_id": "f2",
            "status": "PASS",
            "duration_seconds": 2.0,
            "comparison": {
                "passed": True,
                "invariants": [
                    {"invariant_id": "fundamental_accounting_equation", "passed": True}
                ],
                "failures": [],
            },
            "failures": [],
        },
        {
            "fixture_id": "f3",
            "status": "FAIL",
            "duration_seconds": 3.0,
            "comparison": {
                "passed": False,
                "invariants": [
                    {"invariant_id": "fundamental_accounting_equation", "passed": True},
                    {
                        "invariant_id": "cash_flow_to_balance_sheet_cash",
                        "passed": False,
                    },
                ],
                "failures": ["cash_flow_to_balance_sheet_cash: delta"],
            },
            "failures": ["cash_flow_to_balance_sheet_cash: delta"],
        },
    ]
    report = oracle_mod._build_oracle_report_data(
        res_ok_ratchet,
        manifest_version="2.2",
        app_url="https://report-staging.zitian.party",
        ratchet_policy=policy["pdf_corpus_oracle"],
    )
    assert report["summary"]["all_passed"] is False
    assert report["summary"]["success"] is True
    assert report["summary"]["ratchet"]["gate_passed"] is True
    assert report["summary"]["ratchet"]["floor_passed"] == 2
    assert report["summary"]["p50_seconds"] == 2.0
    assert report["summary"]["p95_seconds"] >= 2.0
    assert report["summary"]["error_code_counts"]["THREE_STATEMENT_MISMATCH"] == 1
    assert report["summary"]["confidence_curve"] == {
        "pass_at_1": 2,
        "pass_at_2": 2,
        "pass_at_3": 2,
        "monotonic_non_decreasing": True,
    }
    curved = oracle_mod.compute_confidence_curve(
        [
            {"status": "PASS", "caliber_count": 1},
            {"status": "PASS", "caliber_count": 2},
            {"status": "PASS", "pass_attempt": 3},
        ]
    )
    assert curved == {
        "pass_at_1": 1,
        "pass_at_2": 2,
        "pass_at_3": 3,
        "monotonic_non_decreasing": True,
    }

    # Any fundamental_accounting_equation break hard-fails even if floor is met
    res_hard_break = [
        res_ok_ratchet[0],
        res_ok_ratchet[1],
        {
            **res_ok_ratchet[2],
            "comparison": {
                "passed": False,
                "invariants": [
                    {"invariant_id": "fundamental_accounting_equation", "passed": False}
                ],
                "failures": ["fundamental_accounting_equation: delta 5.00"],
            },
        },
    ]
    hard_report = oracle_mod._build_oracle_report_data(
        res_hard_break,
        manifest_version="2.2",
        app_url="https://report-staging.zitian.party",
        ratchet_policy=policy["pdf_corpus_oracle"],
    )
    assert hard_report["summary"]["success"] is False
    assert hard_report["summary"]["ratchet"]["hard_invariant_ok"] is False

    # Below floor fails ratchet
    res_below = [res_ok_ratchet[0], res_ok_ratchet[2], res_ok_ratchet[2]]
    low_report = oracle_mod._build_oracle_report_data(
        res_below,
        manifest_version="2.2",
        app_url="https://report-staging.zitian.party",
        ratchet_policy=policy["pdf_corpus_oracle"],
    )
    assert low_report["summary"]["success"] is False

    # Scenario ratchet: 4/6 pass with 0.00 equation_delta passes floor 3
    case_results = [
        CaseResult(
            case_id=f"case_{i}",
            case_name=f"Case {i}",
            status="PASS" if i <= 4 else "FAIL",
            duration_seconds=float(i),
            details={"equation_delta": "0.00"} if i <= 4 else {},
            error_message=None if i <= 4 else "Timeout awaiting parse",
        )
        for i in range(1, 7)
    ]
    scen_ratchet = evaluate_scenario_ratchet(
        case_results, policy["financial_scenario_benchmark"]
    )
    assert (
        scen_ratchet["gate_passed"] is True
        and scen_ratchet["hard_invariant_ok"] is True
    )

    # Equation exception raised before details population still triggers hard-invariant fail
    eq_break_cases = [
        *case_results[:5],
        CaseResult(
            case_id="case_6",
            case_name="Case 6",
            status="FAIL",
            duration_seconds=1.0,
            details={},
            error_message="AssertionError: Balance Sheet not balanced: equation_delta=1.00",
        ),
    ]
    eq_ratchet = evaluate_scenario_ratchet(
        eq_break_cases, policy["financial_scenario_benchmark"]
    )
    assert (
        eq_ratchet["hard_invariant_ok"] is False and eq_ratchet["gate_passed"] is False
    )

    # End-to-end main(["--case", "1,2,3,4,5,6", ...]) activates ratchet & emits summary PASS at 4/6
    from tests.benchmarks import run_financial_scenario_benchmark as scen_mod

    scen_json = tmp_path / "scen.json"
    scen_sum = tmp_path / "scen_summary.json"
    with monkeypatch.context() as mp:
        mp.setattr(scen_mod, "_dispatch_cases", lambda *_a, **_kw: case_results)
        mp.setattr(
            scen_mod,
            "_load_scenario_ratchet_policy",
            lambda *_a: policy["financial_scenario_benchmark"],
        )
        rc_scen = scen_mod.main(
            [
                "--case",
                "1,2,3,4,5,6",
                "--json-report",
                str(scen_json),
                "--output-summary",
                str(scen_sum),
            ]
        )
    assert rc_scen == 0
    assert json.loads(scen_sum.read_text(encoding="utf-8"))["status"] == "PASS"
    assert (
        json.loads(scen_sum.read_text(encoding="utf-8"))["ratchet"]["floor_passed"] == 3
    )

    # Runner distinguishes retire_statement (DELETE 204) vs reject_statement (POST /rejections -> parsing)
    seen_calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_calls.append((request.method, request.url.path))
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.url.path.endswith("/rejections"):
            return httpx.Response(200, json={"id": "stmt-9", "status": "parsing"})
        return httpx.Response(404)

    api = httpx.Client(
        base_url="http://api.test", transport=httpx.MockTransport(handler)
    )
    runner = ScenarioBenchmarkRunner("http://api.test")
    assert runner.reject_statement(api, "stmt-9")["status"] == "parsing"
    runner.retire_statement(api, "stmt-9")
    assert seen_calls == [
        ("POST", "/api/statements/stmt-9/rejections"),
        ("DELETE", "/api/statements/stmt-9"),
    ]


def test_checked_in_ratchet_policy_monotonic_floors() -> None:
    """Checked-in ratchet_policy.json maintains monotonic floor and zero equation delta."""
    policy_path = REPO_ROOT / "tests/fixtures/benchmarks/ratchet_policy.json"
    assert policy_path.is_file(), f"Missing {policy_path}"
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    pdf_policy = policy["pdf_corpus_oracle"]
    scen_policy = policy["financial_scenario_benchmark"]
    assert int(pdf_policy["floor_passed"]) >= 16
    assert "fundamental_accounting_equation" in pdf_policy["hard_invariants"]
    assert int(scen_policy["floor_passed"]) >= 5
    assert scen_policy["max_equation_delta"] == "0.00"


def test_benchmark_enables_ai_by_default_and_oracle_never_backfills_spec() -> None:
    """BenchmarkRunner keeps AI classification enabled by default; oracle never fabricates missing facts."""
    from types import SimpleNamespace

    from tests.benchmarks import pdf_corpus_oracle as oracle_mod
    from tests.benchmarks.run_financial_scenario_benchmark import (
        ScenarioBenchmarkRunner,
    )

    runner = ScenarioBenchmarkRunner("http://api.test")
    assert runner.enable_ai is True

    fake_spec = SimpleNamespace(
        fixture_id="dbs_001",
        currency="SGD",
        period_start="2025-01-01",
        period_end="2025-01-31",
        opening_balance=Decimal("1000.00"),
        closing_balance=Decimal("1500.00"),
    )
    sparse_rev = {
        "source_result_digest": "digest-1",
        "currency": None,
        "period_start": None,
        "period_end": None,
        "opening_balance": None,
        "closing_balance": None,
    }
    envelope = oracle_mod.build_review_envelope_payload(sparse_rev, fake_spec, "acc-1")
    assert envelope["currency"] is None
    assert envelope["opening_balance"] is None
    assert envelope["closing_balance"] is None
    assert envelope["period_start"] is None
    assert envelope["period_end"] is None
    assert envelope["account_id"] == "acc-1"


def test_query_ai_advisor_parses_sse_delta_text_frames() -> None:
    """UC-50 benchmark helper extracts `data: {\"text\": ...}` SSE chunks across meta/done frames."""
    from types import SimpleNamespace

    import httpx

    from tests.benchmarks.run_financial_scenario_benchmark import (
        ScenarioBenchmarkRunner,
    )

    sse_body = (
        'event: meta\ndata: {"session_id": "s-1", "model_name": "glm-5.3-flash"}\n\n'
        'event: delta\ndata: {"text": "Net worth is "}\n\n'
        'event: delta\ndata: {"text": "SGD 24,200.00."}\n\n'
        "event: done\ndata: {}\n\n"
    )
    fake_resp = httpx.Response(
        200,
        text=sse_body,
        headers={"X-Session-Id": "s-1", "X-Model-Name": "glm-5.3-flash"},
    )
    fake_client = SimpleNamespace(post=lambda *_a, **_kw: fake_resp)
    reply = ScenarioBenchmarkRunner("http://api.test").query_ai_advisor(
        fake_client,  # type: ignore[arg-type]
        "What is my net worth?",
    )
    assert reply["reply_text"] == "Net worth is SGD 24,200.00."
    assert reply["session_id"] == "s-1"
    assert reply["model_name"] == "glm-5.3-flash"


def test_financial_scenario_benchmark_main_uses_uc_without_flow_attr(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """main() handles default all-case, on_progress flush, and --uc runs without removed args.flow."""
    from types import SimpleNamespace

    from tests.benchmarks import run_financial_scenario_benchmark as scen_mod

    monkeypatch.setattr(scen_mod, "_check_sdk_version", lambda: None)
    dispatched: list[tuple[str, str | None]] = []

    def _fake_dispatch(
        _runner,
        case_arg,
        *,
        domain_arg=None,
        uc_arg=None,
        on_progress=None,
        max_workers=1,
    ):
        dispatched.append((case_arg, uc_arg))
        res = [SimpleNamespace(case_id="case_1")]
        if on_progress is not None:
            on_progress(res)
        return res

    monkeypatch.setattr(scen_mod, "_dispatch_cases", _fake_dispatch)
    monkeypatch.setattr(scen_mod, "_run_succeeded", lambda *_a, **_kw: True)
    monkeypatch.setattr(scen_mod, "_load_scenario_ratchet_policy", lambda: None)
    monkeypatch.setattr(scen_mod, "evaluate_scenario_ratchet", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        scen_mod,
        "_build_report_data",
        lambda _args, _res, _ok, ratchet=None: {
            "summary": {
                "total": 1,
                "passed": 1,
                "failed": 0,
                "skipped": 0,
                "status": "PASS",
            }
        },
    )
    monkeypatch.setattr(scen_mod, "_print_summary", lambda *_a, **_kw: None)

    report_path = tmp_path / "bench.json"
    assert (
        scen_mod.main(
            ["--app-url", "http://api.test", "--json-report", str(report_path)]
        )
        == 0
    )
    assert scen_mod.main(["--app-url", "http://api.test", "--uc", "UC-05"]) == 0
    assert dispatched == [("all", None), ("", "UC-05")]
    assert report_path.is_file()


def test_strict_oracle_rejects_http500_plugs_multi_account_bypass_and_delete_residue() -> (
    None
):
    """#3192: Zero silent fallbacks on HTTP 500, 0.02 delta, missing equity, multi-account 3199, IS mismatch, and DELETE residue."""
    from tests.benchmarks import pdf_corpus_oracle as oracle_mod

    specs = oracle_mod.load_pdf_benchmark_corpus()
    by_id = {s.fixture_id: s for s in specs}
    bsb4 = by_id["bsb_004_silk_road"]
    assert (
        bsb4.secondary_account_currency,
        bsb4.secondary_opening_balance,
        bsb4.secondary_closing_balance,
        bsb4.secondary_txn_count,
    ) == ("USD", Decimal("150000.00"), Decimal("170150.85"), 10)

    spec = oracle_mod.CorpusStatementSpec(
        fixture_id="strict_bank_001",
        dimension="dimension_1_sg_retail_digital_sgd",
        source_platform="local_generator",
        local_path="tests/fixtures/pdf/generated/dbs_posb_sgd.pdf",
        sha256="0" * 64,
        institution="DBS",
        account_key="DBS:0001",
        doc_type="bank_statement",
        currency="SGD",
        period_start="2025-01-01",
        period_end="2025-01-31",
        opening_balance=Decimal("1000.00"),
        closing_balance=Decimal("1500.00"),
        expected_txn_count=2,
        expected_inflows=Decimal("700.00"),
        expected_outflows=Decimal("200.00"),
        net_movement=Decimal("500.00"),
        has_expected_json=True,
    )
    oracle = oracle_mod.compute_independent_three_statement_oracle(
        [spec], treat_transfers_as_clearing_asset=True
    )

    good_bs = {
        "total_assets": "1500.00",
        "total_liabilities": "0.00",
        "total_equity": "1000.00",
        "net_income": "500.00",
        "unrealized_fx_gain_loss": "0.00",
        "cta_adjustment": "0.00",
        "net_worth_adjustment_gain_loss": "0.00",
        "equation_delta": "0.00",
        "is_balanced": True,
        "assets": [{"code": "1110", "name": "DBS", "amount": "1500.00"}],
        "liabilities": [],
        "equity": [
            {"code": "3199", "name": "Opening Balance Equity", "amount": "1000.00"}
        ],
    }
    good_inc = {
        "total_income": "700.00",
        "total_expenses": "200.00",
        "net_income": "500.00",
    }
    good_cf = {
        "summary": {
            "beginning_cash": "0.00",
            "operating_activities": "500.00",
            "investing_activities": "0.00",
            "financing_activities": "0.00",
            "net_cash_flow": "500.00",
            "ending_cash": "1500.00",
        },
        "cash_bridge": {
            "discrepancy": "0.00",
            "opening_stock_adjustment": "1000.00",
            "reconciles": True,
        },
        "proof_state": "proven",
    }
    zero_bs = {
        **good_bs,
        "total_assets": "0.00",
        "total_equity": "0.00",
        "net_income": "0.00",
        "assets": [],
        "equity": [],
    }
    zero_inc = {"total_income": "0.00", "total_expenses": "0.00", "net_income": "0.00"}
    zero_cf = {
        "summary": {
            "beginning_cash": "0.00",
            "net_cash_flow": "0.00",
            "ending_cash": "0.00",
        },
        "proof_state": "proven",
    }
    clean_post_delete = {
        "balance_sheet": zero_bs,
        "income_statement": zero_inc,
        "cash_flow": zero_cf,
    }

    ok_comp = oracle_mod.compare_oracle_with_platform_reports(
        oracle,
        balance_sheet=good_bs,
        income_statement=good_inc,
        cash_flow=good_cf,
        translated_balance_sheet=good_bs,
        retirement_cleanup_statuses=[204],
        post_delete_reports=clean_post_delete,
        compare_income_statement_totals=True,
    )
    assert ok_comp.passed is True, ok_comp.failures

    # 1. Mocked HTTP 500 CF body must FAIL loudly (no oracle.ending_cash / 'proven' fallback)
    cf_500 = oracle_mod.compare_oracle_with_platform_reports(
        oracle,
        balance_sheet=good_bs,
        income_statement=good_inc,
        cash_flow={"detail": "Internal Server Error"},
        retirement_cleanup_statuses=[204],
    )
    assert not cf_500.passed and any(
        f.startswith("cash_flow_to_balance_sheet_cash:") for f in cf_500.failures
    )

    # 2. 0.02 CF/BS discrepancy must FAIL under tightened 0.01 tolerance (even when total_assets matches)
    bad_cf_gap = oracle_mod.compare_oracle_with_platform_reports(
        oracle,
        balance_sheet=good_bs,
        income_statement=good_inc,
        cash_flow={
            **good_cf,
            "summary": {**good_cf["summary"], "ending_cash": "1499.98"},
        },
        retirement_cleanup_statuses=[204],
    )
    assert not bad_cf_gap.passed and any(
        f.startswith("cash_flow_to_balance_sheet_cash:") for f in bad_cf_gap.failures
    )

    # 3. Missing equity list must FAIL both 3198 and 3199 checks instead of canceling out algebraically
    bs_no_equity = {k: v for k, v in good_bs.items() if k != "equity"}
    no_eq = oracle_mod.compare_oracle_with_platform_reports(
        oracle,
        balance_sheet=bs_no_equity,
        income_statement=good_inc,
        cash_flow=good_cf,
        retirement_cleanup_statuses=[204],
    )
    assert not no_eq.passed
    assert any(f.startswith("gap_equity_3198_convergence:") for f in no_eq.failures)
    assert any(
        f.startswith("native_vs_translated_fx_consistency:") for f in no_eq.failures
    )

    # 4. Inflated 3199 on single-account multi-custody-row BS is NOT bypassed anymore
    bs_inflated_3199 = {
        **good_bs,
        "total_equity": "2000.00",
        "total_assets": "2500.00",
        "assets": [
            {"code": "1110", "name": "DBS 1", "amount": "1500.00"},
            {"code": "1111", "name": "DBS 2", "amount": "1000.00"},
        ],
        "equity": [
            {"code": "3199", "name": "Opening Balance Equity", "amount": "2000.00"}
        ],
    }
    bypass_check = oracle_mod.compare_oracle_with_platform_reports(
        oracle,
        balance_sheet=bs_inflated_3199,
        income_statement=good_inc,
        cash_flow=good_cf,
        retirement_cleanup_statuses=[204],
    )
    assert not bypass_check.passed and any(
        f.startswith("native_vs_translated_fx_consistency:")
        for f in bypass_check.failures
    )

    # 5. Income Statement total_income/total_expenses oracle mismatch fails
    is_mismatch = oracle_mod.compare_oracle_with_platform_reports(
        oracle,
        balance_sheet=good_bs,
        income_statement={
            "total_income": "600.00",
            "total_expenses": "100.00",
            "net_income": "500.00",
        },
        cash_flow=good_cf,
        retirement_cleanup_statuses=[204],
        compare_income_statement_totals=True,
    )
    assert not is_mismatch.passed and any(
        f.startswith("retained_earnings_to_net_income:") for f in is_mismatch.failures
    )

    # 6. Post-DELETE non-zero residual or missing delete statuses fails cleanup invariant
    dirty_delete = oracle_mod.compare_oracle_with_platform_reports(
        oracle,
        balance_sheet=good_bs,
        income_statement=good_inc,
        cash_flow=good_cf,
        retirement_cleanup_statuses=[204],
        post_delete_reports={
            "balance_sheet": {**zero_bs, "total_assets": "10.00"},
            "income_statement": zero_inc,
            "cash_flow": zero_cf,
        },
    )
    assert not dirty_delete.passed and any(
        f.startswith("statement_retirement_cleanup:") for f in dirty_delete.failures
    )
    missing_statuses = oracle_mod.compare_oracle_with_platform_reports(
        oracle,
        balance_sheet=good_bs,
        income_statement=good_inc,
        cash_flow=good_cf,
        retirement_cleanup_statuses=None,
    )
    assert not missing_statuses.passed and any(
        f.startswith("statement_retirement_cleanup:") for f in missing_statuses.failures
    )

    # 7. run_live_pdf_statement_verification checks HTTP status codes and post-DELETE reports end-to-end
    class _Http500CfClient:
        def post(self, path: str, **_kw: Any) -> Any:
            if path == "/api/statements":
                return type(
                    "_R",
                    (),
                    {
                        "status_code": 202,
                        "text": "",
                        "json": lambda self: {"id": "s-1"},
                    },
                )()
            return type(
                "_R",
                (),
                {
                    "status_code": 200,
                    "text": "",
                    "json": lambda self: {"status": "approved"},
                },
            )()

        def get(self, path: str, **_kw: Any) -> Any:
            if path.endswith("/runs"):
                return type(
                    "_R", (), {"status_code": 200, "json": lambda self: {"runs": []}}
                )()
            if path.endswith("/review"):
                return type(
                    "_R",
                    (),
                    {
                        "status_code": 200,
                        "json": lambda self: {
                            "status": "parsed",
                            "account_id": "acc-1",
                            "transactions": [{"id": "t1"}, {"id": "t2"}],
                        },
                    },
                )()
            if path == "/api/reports/cash-flow":
                return type(
                    "_R",
                    (),
                    {"status_code": 500, "json": lambda self: {"detail": "boom"}},
                )()
            if path == "/api/reports/balance-sheet":
                return type(
                    "_R", (), {"status_code": 200, "json": lambda self: good_bs}
                )()
            if path == "/api/reports/income-statement":
                return type(
                    "_R", (), {"status_code": 200, "json": lambda self: good_inc}
                )()
            return type("_R", (), {"status_code": 404, "json": lambda self: {}})()

        def delete(self, _path: str) -> Any:
            return type("_R", (), {"status_code": 204})()

    local_spec = next(
        s for s in specs if (oracle_mod.REPO_ROOT / s.local_path).is_file()
    )
    live_500 = oracle_mod.run_live_pdf_statement_verification(
        _Http500CfClient(), local_spec
    )
    assert live_500["comparison"]["passed"] is False
    assert any(
        f.startswith("cash_flow_to_balance_sheet_cash:")
        for f in live_500["comparison"]["failures"]
    )

    # 8. assert_triple_accounting_articulation enforces 0.01 tolerance & Cash Flow tie-out
    assert_triple_accounting_articulation(good_bs, good_inc, cf_stmt=good_cf)
    with pytest.raises(AssertionError, match="proof_state"):
        assert_triple_accounting_articulation(
            good_bs, good_inc, cf_stmt={**good_cf, "proof_state": "unproven"}
        )
    with pytest.raises(AssertionError, match="discrepancy"):
        assert_triple_accounting_articulation(
            good_bs,
            good_inc,
            cf_stmt={
                **good_cf,
                "cash_bridge": {**good_cf["cash_bridge"], "discrepancy": "0.02"},
            },
        )
    with pytest.raises(AssertionError, match="rollforward mismatch"):
        assert_triple_accounting_articulation(
            good_bs,
            good_inc,
            cf_stmt={
                **good_cf,
                "summary": {**good_cf["summary"], "ending_cash": "1499.98"},
            },
        )


def test_build_review_envelope_payload_derives_balances_from_extracted_rows_only() -> (
    None
):
    """Missing header opening/closing derives from extracted row balances cleanly without spec fallback."""
    from types import SimpleNamespace

    from tests.benchmarks.pdf_corpus_oracle import build_review_envelope_payload

    spec = SimpleNamespace(
        fixture_id="cmb_statement_fixture",
        opening_balance=Decimal("999999.00"),
        closing_balance=Decimal("888888.00"),
    )
    extracted = {
        "source_result_digest": "a" * 64,
        "currency": "CNY",
        "period_start": "2025-02-01",
        "period_end": "2025-02-28",
        "opening_balance": None,
        "closing_balance": None,
        "transactions": [
            {
                "source_row": 2,
                "txn_date": "2025-02-02",
                "amount": "6800.00",
                "direction": "OUT",
                "balance_after": "49700.00",
            },
            {
                "source_row": 1,
                "txn_date": "2025-02-01",
                "amount": "18000.00",
                "direction": "IN",
                "balance_after": "56500.00",
            },
            {
                "source_row": 3,
                "txn_date": "2025-02-01",
                "amount": "35.88",
                "direction": "IN",
                "balance_after": "151773.16",
            },
        ],
    }
    payload = build_review_envelope_payload(extracted, spec, "acc-1")
    assert payload["opening_balance"] == "38500.00"
    assert payload["closing_balance"] == "151773.16"

    # Never fall back to spec ground truth when extracted rows lack running balance_after.
    no_bal_payload = build_review_envelope_payload(
        {
            **extracted,
            "transactions": [
                {
                    "source_row": 1,
                    "txn_date": "2025-02-01",
                    "amount": "100.00",
                    "direction": "IN",
                }
            ],
        },
        spec,
        "acc-1",
    )
    assert no_bal_payload["opening_balance"] is None
    assert no_bal_payload["closing_balance"] is None


def test_ambiguous_transfer_bounds_rejects_pnl_dumping_to_1199_and_allows_single_account_transfers() -> (
    None
):
    """Dumping unambiguous P&L into 1199 must fail even with allow_ambiguous_transfer_bounds=True."""
    from tests.benchmarks.pdf_corpus_oracle import (
        CorpusStatementSpec,
        CorpusTransaction,
        compare_oracle_with_platform_reports,
        compute_independent_three_statement_oracle,
    )

    spec = CorpusStatementSpec(
        fixture_id="gxs_bound_test",
        dimension="dimension_1_sg_retail_digital_sgd",
        source_platform="generated",
        local_path="tests/fixtures/pdf/generated/gxs_statement_fixture.pdf",
        sha256="0" * 64,
        institution="GXS",
        account_key="GXS:9912",
        doc_type="bank_statement",
        currency="SGD",
        period_start="2025-03-01",
        period_end="2025-03-31",
        opening_balance=Decimal("8500.00"),
        closing_balance=Decimal("13550.00"),
        expected_txn_count=5,
        expected_inflows=Decimal("5650.00"),
        expected_outflows=Decimal("600.00"),
        net_movement=Decimal("5050.00"),
        transactions=(
            CorpusTransaction(
                "2025-03-02", "Payroll", Decimal("5200.00"), "IN", "Salary"
            ),
            CorpusTransaction(
                "2025-03-03",
                "PayNow from ALVIN GOH",
                Decimal("450.00"),
                "IN",
                "Transfer",
            ),
            CorpusTransaction(
                "2025-03-05",
                "Payment to GrabPay Wallet",
                Decimal("200.00"),
                "OUT",
                "Transport",
            ),
            CorpusTransaction(
                "2025-03-14",
                "Merchant Hawker",
                Decimal("100.00"),
                "OUT",
                "Food & Dining",
            ),
            CorpusTransaction(
                "2025-03-20", "PayNow to JOHN TAN", Decimal("300.00"), "OUT", "Transfer"
            ),
        ),
        has_expected_json=True,
    )
    oracle = compute_independent_three_statement_oracle(
        [spec],
        report_currency="SGD",
        treat_transfers_as_clearing_asset=True,
    )
    # Valid live classification shift: PayNow IN (+450) -> Income, GrabPay Wallet OUT (200) -> 1199 Transit.
    bs_valid = {
        "total_assets": "14050.00",
        "total_liabilities": "0.00",
        "total_equity": "8500.00",
        "net_income": "5550.00",
        "is_balanced": True,
        "equation_delta": "0.00",
        "assets": [
            {"code": "AUTO-BANK", "name": "GXS", "amount": "13550.00"},
            {"code": "1199", "name": "Processing", "amount": "500.00"},
        ],
        "equity": [
            {"code": "3199", "name": "Opening Balance Equity", "amount": "8500.00"}
        ],
    }
    res_valid = compare_oracle_with_platform_reports(
        oracle,
        balance_sheet=bs_valid,
        income_statement={
            "total_income": "5650.00",
            "total_expenses": "100.00",
            "net_income": "5550.00",
        },
        cash_flow={
            "summary": {"ending_cash": "14050.00"},
            "cash_bridge": {"discrepancy": "0.00"},
            "proof_state": "proven",
        },
        retirement_cleanup_statuses=[204],
        compare_income_statement_totals=True,
        allow_ambiguous_transfer_bounds=True,
    )
    assert res_valid.passed, res_valid.failures

    # Loophole attack: dump unambiguous Payroll (5200) & Dining (100) into 1199 so P&L shows 0/0/0.
    bs_dump = {
        "total_assets": "13550.00",
        "total_liabilities": "0.00",
        "total_equity": "13550.00",
        "net_income": "0.00",
        "is_balanced": True,
        "equation_delta": "0.00",
        "assets": [
            {"code": "AUTO-BANK", "name": "GXS", "amount": "13550.00"},
        ],
        "equity": [
            {"code": "3199", "name": "Opening Balance Equity", "amount": "13550.00"}
        ],
    }
    res_dump = compare_oracle_with_platform_reports(
        oracle,
        balance_sheet=bs_dump,
        income_statement={
            "total_income": "0.00",
            "total_expenses": "0.00",
            "net_income": "0.00",
        },
        cash_flow={
            "summary": {"ending_cash": "13550.00"},
            "cash_bridge": {"discrepancy": "0.00"},
            "proof_state": "proven",
        },
        retirement_cleanup_statuses=[204],
        compare_income_statement_totals=True,
        allow_ambiguous_transfer_bounds=True,
    )
    assert not res_dump.passed
    ni_verdict = next(
        v
        for v in res_dump.invariants
        if v.invariant_id == "retained_earnings_to_net_income"
    )
    assert not ni_verdict.passed
    assert ni_verdict.recorded_delta >= Decimal("5200.00")


async def test_wait_for_auto_approved_statement_handles_atomic_transition_race() -> (
    None
):
    """A statement transitioning parsed -> approved while classify ends triggers a re-check instead of false failure."""
    import asyncio
    from dataclasses import dataclass

    import pytest

    from tests.e2e.auto_accept_poll import wait_for_auto_approved_statement

    @dataclass
    class _FakeResp:
        status_code: int
        _payload: dict

        def json(self) -> dict:
            return self._payload

        @property
        def text(self) -> str:
            return str(self._payload)

    class _RaceClient:
        def __init__(self, statuses: list[str]) -> None:
            self._statuses = list(statuses)

        async def get(self, url: str) -> _FakeResp:
            if url.endswith("/runs"):
                return _FakeResp(
                    200,
                    {
                        "items": [
                            {"id": "run-1", "kind": "classify", "state": "succeeded"}
                        ]
                    },
                )
            next_status = self._statuses.pop(0)
            return _FakeResp(
                200,
                {
                    "id": "stmt-1",
                    "status": next_status,
                    "confidence_score": 98,
                    "balance_validated": True,
                    "validation_error": None,
                },
            )

    async def _fetch_entries(_stmt: dict) -> tuple[bool, list[dict]]:
        return True, [{"id": "je-1"}]

    # Race case: first GET sees parsed before commit, recheck sees approved, next poll succeeds.
    race_client = _RaceClient(["parsed", "approved", "approved"])
    stmt, entries = await wait_for_auto_approved_statement(
        race_client,  # type: ignore[arg-type]
        api_url=lambda p: f"/api{p}",
        statement_id="stmt-1",
        timeout_ms=5000,
        poll_seconds=0.0,
        fetch_entries=_fetch_entries,
    )
    assert stmt["status"] == "approved"
    assert len(entries) == 1

    # Genuine non-auto-approve case: recheck still sees parsed -> fails deterministically.
    stuck_client = _RaceClient(["parsed", "parsed"])
    with pytest.raises(pytest.fail.Exception, match="status=parsed"):
        await wait_for_auto_approved_statement(
            stuck_client,  # type: ignore[arg-type]
            api_url=lambda p: f"/api{p}",
            statement_id="stmt-2",
            timeout_ms=5000,
            poll_seconds=0.0,
            fetch_entries=_fetch_entries,
        )
    await asyncio.sleep(0)


def test_scenario_heartbeat_emits_lines_and_stops(capsys) -> None:
    """Periodic scenario heartbeat emits output to keep stall detectors alive and exits cleanly."""
    import time

    from tests.benchmarks.run_financial_scenario_benchmark import _scenario_heartbeat

    with _scenario_heartbeat(interval_seconds=0.02):
        time.sleep(0.08)
    out = capsys.readouterr().out
    assert "[scenario-bench] heartbeat " in out


def test_retrying_oracle_client_retries_idempotent_get_and_delete(monkeypatch) -> None:
    """_RetryingOracleClient retries transient socket disconnects on GET/DELETE with Connection: close."""
    import tests.benchmarks.pdf_corpus_oracle as oracle_mod

    monkeypatch.setattr(oracle_mod, "_ORACLE_RETRY_BACKOFFS", (0.0, 0.0))
    get_headers: list[dict[str, Any]] = []
    get_calls = 0

    class _FakeInner:
        headers = httpx.Headers({})

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get(self, url: str, **kwargs: Any) -> httpx.Response:
            nonlocal get_calls
            get_calls += 1
            get_headers.append(dict(kwargs.get("headers") or {}))
            if get_calls == 1:
                raise httpx.RemoteProtocolError(
                    "Server disconnected without sending a response."
                )
            return httpx.Response(200, json={"ok": True})

        def delete(self, url: str, **kwargs: Any) -> httpx.Response:
            if not kwargs.get("headers", {}).get("Connection"):
                raise httpx.ReadError("reset")
            return httpx.Response(204)

        def post(self, url: str, **kwargs: Any) -> httpx.Response:
            raise httpx.RemoteProtocolError("non-idempotent")

    with oracle_mod._RetryingOracleClient(_FakeInner()) as client:  # type: ignore[arg-type]
        resp = client.get("/api/statements/1")
        assert resp.status_code == 200 and get_calls == 2
        assert get_headers == [{}, {"Connection": "close"}]
        assert client.delete("/api/statements/1").status_code == 204
        with pytest.raises(httpx.RemoteProtocolError):
            client.post("/api/statements")


def test_execute_fixtures_prefetches_and_runs_longest_pdfs_first(
    monkeypatch, tmp_path
) -> None:
    """_execute_fixtures prefetches missing PDFs before LPT ranking and preserves manifest return order."""
    from concurrent.futures import ThreadPoolExecutor
    from decimal import Decimal

    import tests.benchmarks.pdf_corpus_oracle as oracle_mod

    small_rel = "small.pdf"
    large_rel = "large.pdf"
    (tmp_path / small_rel).write_bytes(b"s" * 100)

    def _spec(fid: str, rel: str) -> oracle_mod.CorpusStatementSpec:
        return oracle_mod.CorpusStatementSpec(
            fixture_id=fid,
            dimension="dim",
            source_platform="test",
            local_path=rel,
            sha256="0" * 64,
            institution="TestBank",
            account_key=f"test:{fid}",
            doc_type="bank_statement",
            currency="SGD",
            period_start="2025-01-01",
            period_end="2025-01-31",
            opening_balance=Decimal("0.00"),
            closing_balance=Decimal("0.00"),
            expected_txn_count=0,
            expected_inflows=Decimal("0.00"),
            expected_outflows=Decimal("0.00"),
            net_movement=Decimal("0.00"),
        )

    small_spec = _spec("small", small_rel)
    large_spec = _spec("large", large_rel)

    def fake_ensure(spec: oracle_mod.CorpusStatementSpec, root_dir=None) -> Any:
        target = tmp_path / spec.local_path
        if not target.exists():
            target.write_bytes(b"L" * 5000)
        return target

    submitted_order: list[str] = []

    class _SpyPool(ThreadPoolExecutor):
        def submit(self, fn, *args, **kwargs):
            submitted_order.append(args[0].fixture_id)
            return super().submit(fn, *args, **kwargs)

    monkeypatch.setattr(oracle_mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(oracle_mod, "ensure_corpus_pdf", fake_ensure)
    monkeypatch.setattr(oracle_mod, "ThreadPoolExecutor", _SpyPool)
    monkeypatch.setattr(
        oracle_mod,
        "_run_live_fixture",
        lambda _app_url, spec: {"fixture_id": spec.fixture_id, "status": "PASS"},
    )

    results = oracle_mod._execute_fixtures(
        [small_spec, large_spec],
        app_url="https://example.invalid",
        max_workers=2,
    )
    assert submitted_order == ["large", "small"]
    assert [r["fixture_id"] for r in results] == ["small", "large"]


def test_ci_scenario_gate_requires_one_pass_of_every_case() -> None:
    from tests.benchmarks import ci_scenario_gate as gate

    cases = (REPO_ROOT / "tests/benchmarks/cases").glob("case_*.py")
    assert sorted(gate.REQUIRED_CASES) == sorted(
        [path.stem for path in cases] + ["case_ui"]
    ), "a case file that the CI gate does not require"

    passed = [{"case_id": case, "status": "PASS"} for case in gate.REQUIRED_CASES]
    assert gate.problems_of(passed) == []
    for index, result in enumerate(passed):
        case_id = result["case_id"]
        rest = passed[:index] + passed[index + 1 :]
        assert gate.problems_of(rest), f"{case_id} missing"
        for status in ("FAIL", "SKIPPED"):
            assert gate.problems_of([*rest, {**result, "status": status}]), case_id
    assert gate.problems_of([])
    assert gate.problems_of([*passed, passed[0]])


def test_ci_scenario_gate_judges_the_report_and_not_the_runner_exit_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tests.benchmarks import ci_scenario_gate as gate
    from tests.benchmarks.case_types import CaseResult

    seeded: list[str] = []

    async def fake_seed(database_url: str) -> None:
        seeded.append(database_url)

    monkeypatch.setattr(gate, "seed_fx_rates", fake_seed)
    report = tmp_path / "report.json"
    argv = [
        "--app-url=http://127.0.0.1:1",
        "--database-url=postgresql+asyncpg://u:p@127.0.0.1:1/db",
        f"--json-report={report}",
    ]

    def run(statuses: dict[str, str], unbalanced: str = "") -> int:
        results = [
            CaseResult(
                case_id=case,
                case_name=case,
                status=status,
                duration_seconds=0,
                details={"is_balanced": False} if case == unbalanced else {},
            )
            for case, status in statuses.items()
        ]
        monkeypatch.setattr(gate.runner, "_dispatch_cases", lambda *_a, **_kw: results)
        return gate.main(argv)

    every_pass = dict.fromkeys(gate.REQUIRED_CASES, "PASS")
    assert run(every_pass) == 0
    # A broken accounting invariant fails the run although every case says PASS.
    assert run(every_pass, unbalanced="case_2") == 1
    # The runner's ratchet accepts this run: six of seven pass.
    assert run({**every_pass, "case_ui": "SKIPPED"}) == 1
    assert run({**every_pass, "case_4": "FAIL"}) == 1
    # No case ran: the report of the earlier run must not count.
    report.write_text(json.dumps({"results": []}), encoding="utf-8")
    assert run({}) == 1
    assert len(seeded) == 5


async def test_ci_scenario_gate_seeds_only_a_local_database() -> None:
    from tests.benchmarks import ci_scenario_gate as gate

    for url in (
        "postgresql+asyncpg://u:p@db.example.com:5432/finance_report",
        "postgresql+asyncpg://u:p@127.0.0.1:5432/finance_report?host=db.example.com",
    ):
        with pytest.raises(ValueError, match="non-local host"):
            await gate.seed_fx_rates(url)
