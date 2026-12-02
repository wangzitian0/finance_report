"""Unit tests for shared `/api/chat` SSE parsing, oracle resilience, and 2-worker bounds."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from common.testing import matrix
from common.testing.sse_chat import ParsedChatStream, parse_chat_sse_stream
from tests.benchmarks import pdf_corpus_oracle as oracle_mod


def test_parse_chat_sse_stream_accumulates_deltas_and_metadata() -> None:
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


def test_parse_chat_sse_stream_raises_on_error_frame_and_supports_plain_fallback() -> (
    None
):
    with pytest.raises(RuntimeError, match="AI service temporarily unavailable"):
        parse_chat_sse_stream(
            'event: meta\ndata: {"session_id": "s-2"}\n\n'
            'event: error\ndata: {"error": "AI service temporarily unavailable."}\n\n'
        )
    plain = parse_chat_sse_stream("Plain text response", {"x-model-name": "m1"})
    assert plain.text == "Plain text response"
    assert plain.model_name == "m1"


def test_oracle_excludes_1199_processing_and_does_not_fallback_to_total_assets() -> (
    None
):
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


def test_oracle_handles_rejected_statement_without_comparing_approved_totals() -> None:
    class _FakeClient:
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
    res = oracle_mod.run_live_pdf_statement_verification(_FakeClient(), spec)
    assert res["statement_status"] == "rejected"
    assert res["issue_codes"] == ["balance_mismatch"]
    assert res["quarantined_row_count"] == 1
    assert res["comparison"]["passed"] is False
    assert oracle_mod._classify_oracle_error(res) == "STATEMENT_REJECTED"


def test_oracle_incremental_progress_flushes_summary_and_matrix_caps_stage_at_2(
    tmp_path: Path,
) -> None:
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


def test_oracle_deletes_statement_on_timeout_and_records_wall_duration() -> None:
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

    spec = oracle_mod.load_pdf_benchmark_corpus()[0]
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
