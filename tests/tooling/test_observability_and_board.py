"""Observability, CI timing summary, CI post-telemetry, live quality board, and OpenPanel CLI."""

from __future__ import annotations

import argparse
import http.server
import io
import json
import re
import subprocess
import sys
import threading
import urllib.error
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from infra2_sdk.delivery import CELL_POLICIES, RuntimeHooksManifest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.observability import openpanel_query as op_cli  # noqa: E402
from common.testing import ci_telemetry  # noqa: E402
from common.testing import github_workflow_timing_summary as timing_summary  # noqa: E402
from common.testing import quality_board as qb  # noqa: E402

format_duration = timing_summary.format_duration
format_timing_summary = timing_summary.format_timing_summary
load_run = timing_summary.load_run
parse_github_time = timing_summary.parse_github_time

T0 = datetime(2026, 10, 26, 8, 0, 0, tzinfo=UTC)
BOARD_NOW = datetime(2026, 11, 25, 12, 0, 0, tzinfo=UTC)


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _expected_budgets() -> dict[str, int]:
    return {
        "pr": CELL_POLICIES["ci.pre"].budget_seconds,
        "main": CELL_POLICIES["ci.post"].budget_seconds,
        "release": (
            CELL_POLICIES["staging.pre"].budget_seconds
            + CELL_POLICIES["staging.operation"].budget_seconds
            + CELL_POLICIES["staging.post"].budget_seconds
        ),
    }


def _run_taking(execution_seconds: int, *, queue_seconds: int = 0) -> dict:
    start = T0 + timedelta(seconds=queue_seconds)
    end = start + timedelta(seconds=execution_seconds)
    middle = start + timedelta(seconds=execution_seconds // 2)

    def _job(name: str, began: datetime, ended: datetime) -> dict:
        return {
            "name": name,
            "status": "completed",
            "conclusion": "success",
            "startedAt": _iso(began),
            "completedAt": _iso(ended),
        }

    return {
        "url": "https://github.example/actions/runs/9",
        "status": "completed",
        "conclusion": "success",
        "createdAt": _iso(T0),
        "updatedAt": _iso(end),
        "jobs": [
            _job("Fast", start, middle),
            _job("Backend Tests (Shard 1/6)", start, end),
            _job("Lint", start, start + timedelta(seconds=5)),
            _job("Tooling", start, start + timedelta(seconds=9)),
        ],
    }


def _timing_main_with(
    monkeypatch,
    tmp_path: Path,
    run: dict,
    *flags: str,
    existing_comments: str = "",
    open_issue: str = "",
) -> tuple[int, list[list[str]], Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    summary_path = tmp_path / "summary.md"
    gh_calls: list[list[str]] = []

    def fake_run(args, *, check, text, capture_output):
        if args[:3] == ["gh", "issue", "view"]:
            return subprocess.CompletedProcess(
                args, 0, stdout=existing_comments, stderr=""
            )
        if args[:3] == ["gh", "issue", "list"]:
            gh_calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout=open_issue, stderr="")
        gh_calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(timing_summary, "load_run", lambda repo, run_id: run)
    monkeypatch.setattr(timing_summary.subprocess, "run", fake_run)
    code = timing_summary.main(
        [
            "--repo",
            "owner/repo",
            "--run-id",
            "9",
            "--title",
            "Main CI Budget",
            "--summary-path",
            str(summary_path),
            *flags,
        ]
    )
    return code, gh_calls, summary_path


def test_timing_summary_parsing_formatting_and_budgets(
    monkeypatch, tmp_path: Path
) -> None:
    """"""
    assert parse_github_time(None) is None
    assert parse_github_time("") is None
    parsed = parse_github_time("2026-05-20T10:02:00Z")
    assert parsed is not None and parsed.isoformat() == "2026-05-20T10:02:00+00:00"

    assert format_duration(None) == "n/a"
    assert format_duration(42) == "42s"
    assert format_duration(367) == "6m 7s"

    m1_run = {
        "url": "https://github.example/actions/runs/1",
        "createdAt": "2026-05-20T10:00:00Z",
        "updatedAt": "2026-05-20T10:08:30Z",
        "jobs": [
            {
                "name": "Classify Changes",
                "status": "completed",
                "conclusion": "success",
                "startedAt": "2026-05-20T10:02:00Z",
                "completedAt": "2026-05-20T10:02:04Z",
            },
            {
                "name": "Backend Tests (Shard 1/5)",
                "status": "completed",
                "conclusion": "success",
                "startedAt": "2026-05-20T10:02:10Z",
                "completedAt": "2026-05-20T10:07:20Z",
            },
        ],
    }
    m1_summary = format_timing_summary(m1_run, title="CI Timing Summary")
    assert "## CI Timing Summary" in m1_summary
    assert "- Queue delay: `2m 0s`" in m1_summary
    assert "- Execution window: `5m 20s`" in m1_summary
    assert "- Run wall time: `7m 20s`" in m1_summary
    assert (
        "- Longest completed job: `Backend Tests (Shard 1/5)` at `5m 10s`" in m1_summary
    )
    assert "| `Classify Changes` | `success` | `4s` |" in m1_summary

    m2_run = {
        "url": "https://github.example/actions/runs/2",
        "createdAt": "2026-05-20T10:00:00Z",
        "updatedAt": "2026-05-20T10:02:00Z",
        "jobs": [
            {
                "name": "Pending Backend",
                "status": "in_progress",
                "conclusion": None,
                "startedAt": "2026-05-20T10:01:00Z",
                "completedAt": None,
            },
            {
                "name": "Queued Backend",
                "status": "queued",
                "conclusion": None,
                "startedAt": None,
                "completedAt": None,
            },
        ],
    }
    m2_summary = format_timing_summary(m2_run, title="Partial Timing Summary")
    assert "- Queue delay: `1m 0s`" in m2_summary
    assert "- Execution window: `1m 0s`" in m2_summary
    assert "Longest completed job" not in m2_summary
    assert (
        "| `Pending Backend` | `in_progress` | `n/a` | `2026-05-20T10:01:00Z` | `n/a` |"
        in m2_summary
    )
    assert "| `Queued Backend` | `queued` | `n/a` | `n/a` | `n/a` |" in m2_summary

    assert timing_summary.PIPELINE_BUDGET_SECONDS == _expected_budgets()
    m4_verdict = timing_summary.budget_verdict(
        _run_taking(180, queue_seconds=20 * 60), "pr"
    )
    assert m4_verdict.execution_seconds == 180 and m4_verdict.exceeded is False

    main_budget = timing_summary.PIPELINE_BUDGET_SECONDS["main"]
    assert (
        f"execution window `{format_duration(main_budget + 60)}` of `{format_duration(main_budget)}` (OVER)"
        in format_timing_summary(
            _run_taking(main_budget + 60), title="Main CI Budget", budget_kind="main"
        )
    )
    assert (
        f"execution window `{format_duration(main_budget - 60)}` of `{format_duration(main_budget)}` (within)"
        in format_timing_summary(
            _run_taking(main_budget - 60), title="Main CI Budget", budget_kind="main"
        )
    )
    assert "- Budget `" not in format_timing_summary(
        _run_taking(main_budget + 60), title="Main CI Budget"
    )

    calls = []

    class _RunResult:
        stdout = json.dumps(
            {"url": "https://github.example/actions/runs/3", "jobs": []}
        )

    def _fake_load(args, *, check, text, capture_output):
        calls.append((args, check, text, capture_output))
        return _RunResult()

    monkeypatch.setattr(timing_summary.subprocess, "run", _fake_load)
    assert (
        load_run("owner/repo", "123")["url"] == "https://github.example/actions/runs/3"
    )
    assert calls == [
        (
            [
                "gh",
                "run",
                "view",
                "123",
                "--repo",
                "owner/repo",
                "--json",
                "createdAt,updatedAt,jobs,url,status,conclusion",
            ],
            True,
            True,
            True,
        )
    ]

    summary_path = tmp_path / "summary.md"
    json_out = tmp_path / "nested" / "timing.json"
    monkeypatch.setattr(
        timing_summary,
        "load_run",
        lambda repo, run_id: {
            "url": f"https://github.example/{repo}/{run_id}",
            "status": "completed",
            "conclusion": "success",
            "createdAt": "2026-05-20T10:00:00Z",
            "updatedAt": "2026-05-20T10:00:05Z",
            "jobs": [
                {
                    "name": "Lint",
                    "status": "completed",
                    "conclusion": "success",
                    "startedAt": "2026-05-20T10:00:01Z",
                    "completedAt": "2026-05-20T10:00:05Z",
                }
            ],
        },
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "github_workflow_timing_summary.py",
            "--repo",
            "owner/repo",
            "--run-id",
            "456",
            "--title",
            "Post-merge Timing Summary",
            "--summary-path",
            str(summary_path),
            "--budget",
            "main",
            "--json-out",
            str(json_out),
        ],
    )
    assert timing_summary.main() == 0
    assert "## Post-merge Timing Summary" in summary_path.read_text(encoding="utf-8")
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert (
        payload["schema_version"] == 1
        and payload["execution_seconds"] == 4
        and payload["queue_seconds"] == 1
    )
    assert payload["budget"]["kind"] == "main"
    assert (
        payload["budget"]["budget_seconds"] == CELL_POLICIES["ci.post"].budget_seconds
    )
    assert payload["budget"]["state"] == "within"
    assert len(payload["jobs"]) == 1 and payload["jobs"][0]["name"] == "Lint"


@pytest.mark.parametrize("kind", ("pr", "main", "release"))
def test_budget_verdict_is_over_only_above_the_budget(kind: str) -> None:
    expected = _expected_budgets()[kind]
    assert timing_summary.budget_verdict(_run_taking(expected), kind).exceeded is False
    over = timing_summary.budget_verdict(_run_taking(expected + 1), kind)
    assert over.exceeded is True and over.budget_seconds == expected


def test_budget_numbers_have_one_machine_copy_and_reporting_behavior(
    monkeypatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    docs = (ROOT / "common/testing/ci-cd.md").read_text(encoding="utf-8") + (
        ROOT / "common/runtime/ci-cd.md"
    ).read_text(encoding="utf-8")
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert timing_summary.PIPELINE_BUDGET_SECONDS == _expected_budgets()
    for text in (docs, workflow):
        assert not re.search(
            r"\b(240|480|780|900)\b|\b4 minutes?\b|\b8 minutes?\b", text
        )
    assert "Pipeline time contract" in docs and "pipeline-budget" not in workflow + docs

    main_budget = timing_summary.PIPELINE_BUDGET_SECONDS["main"]
    over = main_budget + 60
    code, gh_calls, summary_path = _timing_main_with(
        monkeypatch,
        tmp_path / "create",
        _run_taking(over),
        "--budget",
        "main",
        "--comment",
    )
    assert code == 0
    create = [c for c in gh_calls if c[:3] == ["gh", "issue", "create"]]
    assert len(create) == 1 and create[0][create[0].index("--label") + 1] == "ci-budget"
    body = create[0][-1]
    assert format_duration(over) in body and format_duration(main_budget) in body
    assert (
        body.index("Backend Tests (Shard 1/6)")
        < body.index("Fast")
        < body.index("Tooling")
    )
    assert "Lint" not in body and "(OVER)" in summary_path.read_text(encoding="utf-8")

    code2, gh_calls2, _ = _timing_main_with(
        monkeypatch,
        tmp_path / "upd",
        _run_taking(over),
        "--budget",
        "main",
        "--comment",
        open_issue="77\n",
    )
    assert code2 == 0
    assert [c for c in gh_calls2 if c[:3] == ["gh", "issue", "create"]] == []
    assert [c[:6] for c in gh_calls2 if c[:3] == ["gh", "issue", "comment"]] == [
        ["gh", "issue", "comment", "77", "--repo", "owner/repo"]
    ]

    pr_over = timing_summary.PIPELINE_BUDGET_SECONDS["pr"] + 60
    code3, gh_calls3, _ = _timing_main_with(
        monkeypatch,
        tmp_path / "pr",
        _run_taking(pr_over),
        "--budget",
        "pr",
        "--comment",
        "--pr",
        "12",
    )
    assert code3 == 0 and [c[:6] for c in gh_calls3] == [
        ["gh", "issue", "comment", "12", "--repo", "owner/repo"]
    ]

    code4, gh_calls4, _ = _timing_main_with(
        monkeypatch,
        tmp_path / "within",
        _run_taking(main_budget - 60),
        "--budget",
        "main",
        "--comment",
    )
    assert code4 == 0 and gh_calls4 == []

    empty = {"url": "u", "createdAt": _iso(T0), "updatedAt": _iso(T0), "jobs": []}
    assert (
        _timing_main_with(
            monkeypatch, tmp_path / "empty_b", empty, "--budget", "release"
        )[0]
        == 1
    )
    assert _timing_main_with(monkeypatch, tmp_path / "empty_p", empty)[0] == 0

    def _failing_gh(args, *, check, text, capture_output):
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(
        timing_summary,
        "load_run",
        lambda repo, run_id: _run_taking(
            timing_summary.PIPELINE_BUDGET_SECONDS["release"] + 60
        ),
    )
    monkeypatch.setattr(timing_summary.subprocess, "run", _failing_gh)
    assert (
        timing_summary.main(
            [
                "--repo",
                "owner/repo",
                "--run-id",
                "9",
                "--summary-path",
                str(tmp_path / "fail_sum.md"),
                "--budget",
                "release",
                "--comment",
            ]
        )
        == 0
    )
    assert "::warning::Could not report the overrun" in capsys.readouterr().out

    for flags in (["--enforce"], ["--comment"]):
        with pytest.raises(SystemExit) as raised:
            timing_summary.main(
                [
                    "--repo",
                    "owner/repo",
                    "--run-id",
                    "9",
                    "--summary-path",
                    str(tmp_path / "s.md"),
                    *flags,
                ]
            )
        assert raised.value.code == 2

    run = _run_taking(over)
    flags = ("--budget", "main", "--comment", "--pr", "5")
    assert len(_timing_main_with(monkeypatch, tmp_path / "r1", run, *flags)[1]) == 1
    assert (
        _timing_main_with(
            monkeypatch,
            tmp_path / "r2",
            run,
            *flags,
            existing_comments="Run: " + run["url"],
        )[1]
        == []
    )
    assert (
        len(
            _timing_main_with(
                monkeypatch,
                tmp_path / "r3",
                run,
                *flags,
                existing_comments="Run: https://github.example/actions/runs/1",
            )[1]
        )
        == 1
    )
    assert (
        len(
            _timing_main_with(
                monkeypatch,
                tmp_path / "r4",
                run,
                *flags,
                existing_comments="Run: https://github.example/actions/runs/90",
            )[1]
        )
        == 1
    )


def test_ci_telemetry_payload_cli_and_non_blocking_coverage_metrics(
    monkeypatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = ci_telemetry.build_ci_telemetry_payload(
        sha="deadbeef" * 5,
        ref="refs/heads/main",
        event_name="push",
        run_id="999",
        run_url="https://github.com/o/r/actions/runs/999",
        timing={
            "execution_seconds": 310,
            "budget": {"kind": "main", "state": "within"},
        },
        backend_coverage={
            "totals": {
                "percent_covered": 96.4321,
                "covered_lines": 9643,
                "num_statements": 10000,
                "missing_lines": 357,
            }
        },
        frontend_coverage={
            "total": {
                "lines": {"pct": 98.12},
                "statements": {"pct": 98.05},
                "functions": {"pct": 98.5},
                "branches": {"pct": 85.4},
            }
        },
        needs={
            "lint": {"result": "success"},
            "backend": {"result": "success"},
            "frontend-vitest": {"result": "skipped"},
        },
        invariant_core={"status": "pass", "passed": 12, "total": 12, "failed": 0},
        generated_at_utc="2026-11-25T05:00:00Z",
    )
    assert (
        payload["schema_version"] == 1 and payload["timing"]["execution_seconds"] == 310
    )
    assert payload["coverage"]["backend"] == {
        "percent_covered": 96.43,
        "covered_lines": 9643,
        "num_statements": 10000,
        "missing_lines": 357,
    }
    assert payload["jobs"] == {
        "backend": "success",
        "frontend-vitest": "skipped",
        "lint": "success",
    }
    assert payload["invariant_core"] == {
        "status": "pass",
        "ok": True,
        "passed": 12,
        "total": 12,
        "failed": 0,
    }

    corrupt_be = tmp_path / "be.json"
    corrupt_be.write_text("{bad json", encoding="utf-8")
    fe_summary = tmp_path / "fe.json"
    fe_summary.write_text(
        json.dumps(
            {
                "total": {
                    "lines": {"pct": 98.2},
                    "statements": {"pct": 98.1},
                    "functions": {"pct": 98.3},
                    "branches": {"pct": 84.9},
                }
            }
        ),
        encoding="utf-8",
    )
    ic_summary = tmp_path / "ic.json"
    ic_summary.write_text(
        json.dumps({"ok": False, "passed": 10, "total": 11, "failed": 1}),
        encoding="utf-8",
    )
    junit_dir = tmp_path / "junit"
    junit_dir.mkdir()
    (junit_dir / "backend-shard-1.xml").write_text(
        (
            "<testsuite tests='2' failures='0' errors='0' skipped='0'>"
            "<testcase classname='tests.ledger.test_accounting_equation' name='test_eq'/>"
            "<testcase classname='src/__tests__/routeMap.test.ts' file='src/__tests__/routeMap.test.ts' name='nav'/>"
            "</testsuite>"
        ),
        encoding="utf-8",
    )
    (junit_dir / "playwright-junit.xml").write_text(
        "<testsuite name='ui-visual-smoke.spec.ts' tests='1'><testcase classname='ui-visual-smoke.spec.ts' name='smoke'/></testsuite>",
        encoding="utf-8",
    )
    out_file = tmp_path / "out/ci-post-telemetry.json"
    monkeypatch.setenv("TEST_NEEDS", json.dumps({"lint": {"result": "success"}}))
    assert (
        ci_telemetry.main(
            [
                "--timing-json",
                str(tmp_path / "missing.json"),
                "--backend-coverage-json",
                str(corrupt_be),
                "--frontend-coverage-json",
                str(fe_summary),
                "--invariant-core-json",
                str(ic_summary),
                "--junit-dir",
                str(junit_dir),
                "--needs-json-env",
                "TEST_NEEDS",
                "--sha",
                "abc1234",
                "--ref",
                "refs/heads/main",
                "--event-name",
                "push",
                "--run-id",
                "42",
                "--run-url",
                "https://github.com/o/r/actions/runs/42",
                "--output",
                str(out_file),
            ]
        )
        == 0
    )
    assert "ignoring unreadable telemetry JSON" in capsys.readouterr().err
    written = json.loads(out_file.read_text(encoding="utf-8"))
    assert written["timing"] is None and written["coverage"]["backend"] is None
    assert written["coverage"]["frontend"]["lines_pct"] == 98.2
    assert written["invariant_core"] == {
        "status": "fail",
        "ok": False,
        "passed": 10,
        "total": 11,
        "failed": 1,
    }
    assert written["test_files"] == {
        "apps/backend/tests/ledger/test_accounting_equation.py": {
            "passed": 1,
            "failed": 0,
            "skipped": 0,
            "errors": 0,
            "total": 1,
            "status": "pass",
        },
        "apps/frontend/playwright/ui-visual-smoke.spec.ts": {
            "passed": 1,
            "failed": 0,
            "skipped": 0,
            "errors": 0,
            "total": 1,
            "status": "pass",
        },
        "apps/frontend/src/__tests__/routeMap.test.ts": {
            "passed": 1,
            "failed": 0,
            "skipped": 0,
            "errors": 0,
            "total": 1,
            "status": "pass",
        },
    }

    ci_yml = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "--fail-under=" not in ci_yml
    assert (
        "coverage-backend-summary.json" in ci_yml
        and "name: ci-coverage-backend" in ci_yml
    )
    vitest_cfg = (ROOT / "apps/frontend/vitest.config.ts").read_text(encoding="utf-8")
    assert "thresholds:" not in vitest_cfg and "'json-summary'" in vitest_cfg
    assert not (ROOT / "apps/frontend/src/__tests__/coverageBaseline.test.ts").exists()


def _zip_bytes(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


class _FakeResp:
    def __init__(self, payload: bytes, *, status: int = 200) -> None:
        self._payload = payload
        self.status = status
        self.headers: dict[str, str] = {}

    def read(self) -> bytes:
        return self._payload

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *_a: object) -> bool:
        return False


def test_quality_board_freshness_security_hardening_and_rendering(
    tmp_path: Path,
) -> None:
    manifest_path = ROOT / "runtime-hooks.manifest.json"
    sdk_ids = [
        c.id
        for c in RuntimeHooksManifest.from_file(manifest_path).checks
        if "scheduled_audit" in c.resolve_cells()
    ]
    assert list(qb.expected_scheduled_audit_checks(manifest_path)) == sdk_ids

    healthy_pair = {
        "staging": {"reachable": True, "status": "healthy"},
        "production": {"reachable": True, "status": "healthy"},
    }
    fresh_ci = {
        "artifacts_count": 1,
        "latest_at_utc": qb.format_utc(BOARD_NOW - timedelta(hours=2)),
    }
    fresh_audit = {
        "artifacts_count": 1,
        "latest_at_utc": qb.format_utc(BOARD_NOW - timedelta(hours=4)),
        "completeness": {"completed": 4, "expected": 4},
        "latest": {"status": "pass"},
    }
    assert (
        qb.compute_freshness(
            now=BOARD_NOW,
            ci_post=fresh_ci,
            scheduled_audit=fresh_audit,
            runtime_health=healthy_pair,
        )["status"]
        == "FRESH"
    )
    assert (
        qb.compute_freshness(
            now=BOARD_NOW,
            ci_post=fresh_ci,
            scheduled_audit={
                **fresh_audit,
                "completeness": {"completed": 2, "expected": 4},
            },
            runtime_health=healthy_pair,
        )["status"]
        == "STALE_WARN"
    )
    assert (
        qb.compute_freshness(
            now=BOARD_NOW,
            ci_post=fresh_ci,
            scheduled_audit={
                "artifacts_count": 0,
                "latest_at_utc": None,
                "completeness": {"completed": 0, "expected": 4},
                "latest": None,
            },
            runtime_health=healthy_pair,
        )["status"]
        == "STALE_CRITICAL"
    )
    assert (
        qb.compute_freshness(
            now=BOARD_NOW,
            ci_post=fresh_ci,
            scheduled_audit={
                **fresh_audit,
                "latest_at_utc": qb.format_utc(BOARD_NOW - timedelta(hours=73)),
            },
            runtime_health=healthy_pair,
        )["status"]
        == "STALE_CRITICAL"
    )
    assert (
        qb.compute_freshness(
            now=BOARD_NOW,
            ci_post=fresh_ci,
            scheduled_audit=fresh_audit,
            runtime_health={
                "staging": {"reachable": False, "status": "error"},
                "production": {"reachable": False, "status": "error"},
            },
        )["status"]
        == "STALE_CRITICAL"
    )
    # Production outage or unhealthy status is STALE_CRITICAL (even when staging is healthy)
    assert (
        qb.compute_freshness(
            now=BOARD_NOW,
            ci_post=fresh_ci,
            scheduled_audit=fresh_audit,
            runtime_health={
                "staging": {"reachable": True, "status": "healthy"},
                "production": {"reachable": False, "status": "error"},
            },
        )["status"]
        == "STALE_CRITICAL"
    )
    # Version mismatch between scheduled_audit and staging triggers STALE_WARN
    assert (
        qb.compute_freshness(
            now=BOARD_NOW,
            ci_post=fresh_ci,
            scheduled_audit={
                **fresh_audit,
                "latest": {"status": "pass", "version_ref": "v0.3.12"},
            },
            runtime_health={
                "staging": {
                    "reachable": True,
                    "status": "healthy",
                    "version": "v0.3.14",
                },
                "production": {"reachable": True, "status": "healthy"},
            },
        )["status"]
        == "STALE_WARN"
    )
    # Non-fresh benchmark ratchet triggers STALE_WARN
    assert (
        qb.compute_freshness(
            now=BOARD_NOW,
            ci_post=fresh_ci,
            scheduled_audit=fresh_audit,
            runtime_health=healthy_pair,
            benchmark_ratchet={
                "pdf_corpus_oracle": {"measurement_state": "measured_stale"}
            },
        )["status"]
        == "STALE_WARN"
    )

    # Hardening check: ci_count > 0 with unparseable/missing latest_at_utc warns instead of silently staying FRESH
    unparseable_ci = qb.compute_freshness(
        now=BOARD_NOW,
        ci_post={"artifacts_count": 2, "latest_at_utc": "not-a-timestamp"},
        scheduled_audit=fresh_audit,
        runtime_health=healthy_pair,
    )
    assert unparseable_ci["status"] == "STALE_WARN"
    assert any("missing or unparseable" in r for r in unparseable_ci["reasons"])

    # Hardening checks on render_html: safe HTTP URLs, pre-escape slicing of oracle_summaries, numeric duration guard
    long_oracle = {"note": ("a" * 165) + "<<<<>>>>&&&&"}
    rendered = qb.render_html(
        {
            "generated_at_utc": "2026-11-25T12:00:00Z",
            "generated_at_utc8": "2026-11-25 20:00:00 UTC+8",
            "freshness": {"status": "FRESH", "reasons": []},
            "runtime_health": healthy_pair,
            "scheduled_audit": {
                "completeness": {"completed": 1, "expected": 1},
                "runs": [
                    {
                        "run_url": "javascript:alert(1)",
                        "run_id": "10",
                        "created_at": "2026-11-25T10:00:00Z",
                        "version_ref": "main",
                        "status": "pass",
                        "completed_checks": 1,
                        "expected_checks": 1,
                        "checks": [],
                        "oracle_summaries": long_oracle,
                    }
                ],
                "fallback_audit_runs": [
                    {
                        "run_url": "data:text/html,xss",
                        "run_id": "11",
                        "conclusion": "success",
                    }
                ],
            },
            "ci_post": {
                "runs": [
                    {
                        "run_url": "javascript:evil()",
                        "sha": "abc",
                        "execution_seconds": "bad",
                        "budget_seconds": 480,
                        "budget_state": "within",
                    },
                    {
                        "run_url": "https://github.com/o/r/actions/runs/4",
                        "sha": "bools",
                        "execution_seconds": True,
                        "budget_seconds": True,
                        "budget_state": "within",
                    },
                    {
                        "run_url": "https://github.com/o/r/actions/runs/5",
                        "sha": "def",
                        "execution_seconds": 100,
                        "budget_seconds": 0,
                        "budget_state": "within",
                    },
                ]
            },
            "user_cases": {"domains": []},
        }
    )
    assert "javascript:" not in rendered
    assert "data:text/html" not in rendered
    assert (
        'href="#"' in rendered
        and 'href="https://github.com/o/r/actions/runs/5"' in rendered
    )
    assert rendered.count('<td class="num">n/a</td>') >= 3
    assert "Trues" not in rendered
    # Pre-escape slicing preserves well-formed entities even when truncation cuts across '&' / '<'
    mono_match = re.search(r'<td class="mono">(.*?)</td>', rendered)
    assert mono_match and not re.search(r"&[a-z]+$", mono_match.group(1))

    # Auth header stripped on HTTP redirect when downloading artifact zip
    seen_headers: list[tuple[str, str | None]] = []
    zip_payload = _zip_bytes({"hello.json": b'{"ok": true}'})

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_headers.append((self.path, self.headers.get("Authorization")))
            if self.path == "/artifact.zip":
                self.send_response(302)
                self.send_header(
                    "Location", f"http://127.0.0.1:{self.server.server_port}/signed.zip"
                )
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(zip_payload)))
            self.end_headers()
            self.wfile.write(zip_payload)

        def log_message(self, *_args: object) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        files = qb.download_artifact_files(
            f"http://127.0.0.1:{server.server_port}/artifact.zip",
            token="ghp_secret_token",
        )
    finally:
        server.shutdown()
        server.server_close()
    assert files == {"hello.json": b'{"ok": true}'}
    assert seen_headers == [
        ("/artifact.zip", "Bearer ghp_secret_token"),
        ("/signed.zip", None),
    ]


def test_quality_board_write_dashboard_end_to_end(tmp_path: Path) -> None:
    from common.meta.base.user_case_proof import (
        summarize_domain_contracts,
        summarize_registry_contracts,
    )

    ci_zip = _zip_bytes(
        {
            "ci-post-telemetry.json": json.dumps(
                {
                    "run_id": "101",
                    "run_url": "https://github.com/o/f/actions/runs/101",
                    "sha": "1234567890",
                    "ref": "refs/heads/main",
                    "generated_at_utc": qb.format_utc(BOARD_NOW - timedelta(hours=1)),
                    "timing": {
                        "execution_seconds": 210,
                        "budget": {"budget_seconds": 480, "state": "within"},
                    },
                    "coverage": {
                        "backend": {"percent_covered": 96.8},
                        "frontend": {"lines_pct": 98.4, "branches_pct": 84.5},
                    },
                    "jobs": {"lint": "success"},
                    "invariant_core": {
                        "status": "pass",
                        "ok": True,
                        "files_covered": [
                            "apps/backend/tests/identity/test_auth_router.py",
                        ],
                    },
                    "test_files": {
                        "apps/backend/tests/identity/test_auth_router.py": {
                            "passed": 5,
                            "failed": 0,
                            "skipped": 0,
                            "errors": 0,
                            "total": 5,
                            "status": "pass",
                        },
                        "apps/frontend/src/__tests__/loginPage.test.tsx": {
                            "passed": 4,
                            "failed": 0,
                            "skipped": 0,
                            "errors": 0,
                            "total": 4,
                            "status": "pass",
                        },
                    },
                }
            ).encode("utf-8")
        }
    )
    expected_audit_checks = qb.expected_scheduled_audit_checks(
        ROOT / "runtime-hooks.manifest.json"
    )
    audit_zip = _zip_bytes(
        {
            "scheduled-audit-result.json": json.dumps(
                {
                    "scheduled_audit_results": [
                        {
                            "service": "finance_report/app",
                            "version_ref": "v0.2.98",
                            "status": "pass",
                            "summary": f"all {len(expected_audit_checks)} passed",
                            "duration_seconds": 320.0,
                            "checks": [
                                {"name": name, "ok": True, "seconds": 45}
                                for name in expected_audit_checks
                            ],
                            "oracle_summaries": {
                                "pdf_corpus_oracle_summary": {
                                    "fixtures_passed": 20,
                                    "fixtures_total": 20,
                                    "ratchet": {
                                        "floor_passed": 12,
                                        "hard_invariant_ok": True,
                                    },
                                },
                                "financial_scenario_benchmark_summary": {
                                    "cases_passed": 6,
                                    "cases_total": 6,
                                    "case_verdicts": {"1": "PASS", "2": "FAIL"},
                                    "uc_coverage": "27/27",
                                    "ratchet": {
                                        "floor_passed": 3,
                                        "hard_invariant_ok": True,
                                    },
                                },
                            },
                        }
                    ]
                }
            ).encode("utf-8"),
            "finance_report_app/staging_ai_ocr_core_journey.junit.xml": (
                "<testsuite tests='2' failures='0' errors='0' skipped='0'>"
                "<testcase classname='tests.e2e.test_auth_flows' name='test_login'/>"
                "<testcase classname='tests.e2e.test_stage1_routing_journey' name='test_stage1'/>"
                "</testsuite>"
            ).encode("utf-8"),
        }
    )
    stage_zip = _zip_bytes(
        {
            "stage.json": json.dumps(
                {"env": "staging.provider_regression", "verdict": "pass"}
            ).encode("utf-8")
        }
    )

    def fake_opener(request: Any, _timeout: float) -> _FakeResp:
        url = request.full_url
        if "name=ci-post-telemetry" in url:
            return _FakeResp(
                json.dumps(
                    {
                        "artifacts": [
                            {
                                "id": 11,
                                "expired": False,
                                "created_at": qb.format_utc(
                                    BOARD_NOW - timedelta(hours=1)
                                ),
                                "archive_download_url": "https://api.github.com/ci.zip",
                                "workflow_run": {"id": 101, "head_branch": "main"},
                            }
                        ]
                    }
                ).encode("utf-8")
            )
        if url == "https://api.github.com/ci.zip":
            return _FakeResp(ci_zip)
        if "workflows/ci.yml/runs" in url or "reconcile-iac-inputs.yml/runs" in url:
            return _FakeResp(b'{"workflow_runs": []}')
        if "name=scheduled-audit-results" in url:
            return _FakeResp(
                json.dumps(
                    {
                        "artifacts": [
                            {
                                "id": 22,
                                "expired": False,
                                "created_at": qb.format_utc(
                                    BOARD_NOW - timedelta(hours=2)
                                ),
                                "archive_download_url": "https://api.github.com/audit.zip",
                                "workflow_run": {"id": 202},
                            }
                        ]
                    }
                ).encode("utf-8")
            )
        if url == "https://api.github.com/audit.zip":
            return _FakeResp(audit_zip)
        if "/actions/runs/202/artifacts" in url:
            return _FakeResp(
                json.dumps(
                    {
                        "artifacts": [
                            {
                                "id": 23,
                                "name": "stage-staging.provider_regression-post-sha-abc",
                                "expired": False,
                                "archive_download_url": "https://api.github.com/stage.zip",
                            }
                        ]
                    }
                ).encode("utf-8")
            )
        if url == "https://api.github.com/stage.zip":
            return _FakeResp(stage_zip)
        if "report-staging" in url:
            return _FakeResp(
                json.dumps(
                    {
                        "status": "healthy",
                        "version": "v0.2.98",
                        "checks": {
                            "database": {
                                "status": "present",
                                "detail": "ok",
                                "duration_ms": 5,
                            }
                        },
                    }
                ).encode("utf-8")
            )
        if "report.zitian" in url:
            return _FakeResp(
                json.dumps(
                    {
                        "status": "healthy",
                        "version": "<script>alert(1)</script>",
                        "checks": {
                            "market_data": {
                                "status": "present",
                                "detail": "ok",
                                "duration_ms": 9,
                            }
                        },
                    }
                ).encode("utf-8")
            )
        raise AssertionError(f"unexpected URL in fake_opener: {url}")

    out_dir = tmp_path / "board"
    data = qb.write_dashboard(
        output_dir=out_dir, repo_root=ROOT, opener=fake_opener, now=BOARD_NOW
    )
    assert data["freshness"]["status"] == "FRESH"
    assert data["capability_verdict"]["status"] == "PASS"
    assert data["freshness"]["completeness"] == {
        "completed": len(expected_audit_checks),
        "expected": len(expected_audit_checks),
    }
    # Current ratchet_policy.json floors override stale artifact floors (12 -> 17, 3 -> 6)
    assert data["benchmark_ratchet"]["pdf_corpus_oracle"]["floor_passed"] == 17
    assert data["benchmark_ratchet"]["pdf_corpus_oracle"]["artifact_floor_passed"] == 12
    assert (
        data["benchmark_ratchet"]["financial_scenario_benchmark"]["floor_passed"] == 6
    )

    ssot = json.loads(
        (ROOT / "common/meta/flows/user_cases_ssot.json").read_text(encoding="utf-8")
    )
    expected_domains = summarize_domain_contracts(ssot["domains"])
    expected_totals = summarize_registry_contracts(ssot["domains"])
    assert data["user_cases"]["total"] == expected_totals["total"]
    for got_dom, exp_dom in zip(
        data["user_cases"]["domains"], expected_domains, strict=True
    ):
        for k, v in exp_dom.items():
            if k in {"READY", "PARTIAL", "GAP"}:
                assert got_dom["contract_statuses"][k] == v
            else:
                assert got_dom[k] == v

    by_uc = {c["uc_id"]: c for c in data["user_cases"]["cases"]}
    assert by_uc["UC-01"]["verdict"] == "PASS"
    assert by_uc["UC-02"]["verdict"] == "GAP"
    assert by_uc["UC-14"]["verdict"] == "FAIL"
    assert by_uc["UC-04"]["verdict"] == "STALE"

    assert data["domain_health"]["total_domains"] == 11
    dh_ids = [d["id"] for d in data["domain_health"]["domains"]]
    assert "security" in dh_ids and "platform" in dh_ids

    from common.testing.invariant_core import ALL_INVARIANT_CORE_FILES

    ssot_path = ROOT / "common/meta/flows/user_cases_ssot.json"
    stale_dh = qb.build_domain_health_matrix(
        ssot_path,
        user_cases=data["user_cases"],
        ci_post={
            "latest": {
                "invariant_core": {
                    "ok": True,
                    "files_covered": sorted(ALL_INVARIANT_CORE_FILES),
                },
                "test_files": {},
            }
        },
        freshness={"ci_age_hours": 100.0},
    )
    stale_by_id = {d["id"]: d for d in stale_dh["domains"]}
    assert stale_by_id["security"]["health"] == "DEGRADED"
    assert stale_by_id["platform"]["health"] == "DEGRADED"

    fail_dh = qb.build_domain_health_matrix(
        ssot_path,
        user_cases=data["user_cases"],
        ci_post={
            "latest": {
                "invariant_core": {
                    "ok": False,
                    "failed": 1,
                    "files_covered": sorted(ALL_INVARIANT_CORE_FILES),
                },
                "test_files": {},
            }
        },
        freshness={"ci_age_hours": 1.0},
    )
    fail_by_id = {d["id"]: d for d in fail_dh["domains"]}
    assert fail_by_id["security"]["health"] == "FAIL"
    assert fail_by_id["platform"]["health"] == "FAIL"

    assert data["scheduled_audit"]["runs"][0]["stage_record_verdict"] == "pass"

    html_text = (out_dir / "index.html").read_text(encoding="utf-8")
    assert "4. Domain Health Matrix (11 Canonical Domains)" in html_text
    assert "4b. Live User Case Truth by Domain" in html_text
    assert "4c. Live User Case Execution Ledger (UC-01–UC-50)" in html_text
    assert 'class="banner banner-fresh"' in html_text
    assert 'data-freshness="FRESH"' in html_text
    assert 'data-capability="PASS"' in html_text
    assert "Freshness Heartbeat: FRESH" in html_text
    assert "Capability Verdict: PASS" in html_text
    assert "84.50%" in html_text
    assert "2026-11-25 20:00:00 UTC+8" in html_text
    assert "2026-11-25T12:00:00Z" in html_text
    assert (
        f"Nightly Completeness: <strong>{len(expected_audit_checks)}/{len(expected_audit_checks)}</strong>"
        in html_text
    )
    assert "<script>alert(1)</script>" not in html_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text


def test_openpanel_query_cli_payloads_security_and_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = op_cli.build_parser()
    assert isinstance(parser, argparse.ArgumentParser)
    with pytest.raises(SystemExit) as help_exc:
        parser.parse_args(["--help"])
    assert help_exc.value.code == 0
    assert "--api-key" not in parser.format_help()

    assert op_cli.resolve_api_key({"OPENPANEL_API_KEY": "abc"}) == "abc"
    with pytest.raises(SystemExit):
        op_cli.resolve_api_key({})

    events_ns = argparse.Namespace(
        command="events", env="staging", limit=50, event="upload_clicked", api_url=None
    )
    assert op_cli.build_payload(events_ns) == {
        "event": "upload_clicked",
        "limit": 50,
        "filters": [{"name": "environment", "operator": "is", "value": ["staging"]}],
    }
    funnel_ns = argparse.Namespace(
        command="funnel", env=None, limit=10, steps="a, b , ,c", api_url=None
    )
    funnel_payload = op_cli.build_payload(funnel_ns)
    assert (
        funnel_payload["steps"] == ["a", "b", "c"] and "filters" not in funnel_payload
    )

    monkeypatch.setenv("OPENPANEL_API_KEY", "secret-key")
    captured: dict[str, object] = {}

    def _fake_transport(
        url: str, key: str, payload: dict[str, object]
    ) -> dict[str, object]:
        captured.update({"url": url, "key": key, "payload": payload})
        return {"ok": True}

    run_ns = argparse.Namespace(
        command="events",
        env="production",
        limit=5,
        event=None,
        api_url="https://op.example/api/",
    )
    assert op_cli.run(run_ns, transport=_fake_transport) == {"ok": True}
    assert (
        captured["url"] == "https://op.example/api/events"
        and captured["key"] == "secret-key"
    )

    monkeypatch.delenv("OPENPANEL_API_URL", raising=False)
    assert op_cli.resolve_api_url(None) == op_cli.DEFAULT_API_URL
    monkeypatch.setenv("OPENPANEL_API_URL", "https://env.example/api")
    assert op_cli.resolve_api_url(None) == "https://env.example/api"
    assert (
        op_cli.resolve_api_url("https://flag.example/api") == "https://flag.example/api"
    )
    assert (
        op_cli.resolve_api_url("http://localhost:3000/api")
        == "http://localhost:3000/api"
    )
    assert op_cli.resolve_api_url("http://127.0.0.1/api") == "http://127.0.0.1/api"
    for bad_url in ("http://op.example.com/api", "ftp://op.example.com/api"):
        with pytest.raises(SystemExit):
            op_cli.resolve_api_url(bad_url)

    monkeypatch.setattr(
        op_cli, "post_json", lambda url, key, payload: {"events": [], "url": url}
    )
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert op_cli.main(["--env", "staging", "events"]) == 0
    assert json.loads(out.getvalue())["url"].endswith("/events")

    def _boom(url: str, key: str, payload: dict[str, object]) -> dict[str, object]:
        raise urllib.error.URLError("down")

    monkeypatch.setattr(op_cli, "post_json", _boom)
    err = io.StringIO()
    monkeypatch.setattr("sys.stderr", err)
    assert op_cli.main(["funnel", "--steps", "a,b"]) == 1 and "failed" in err.getvalue()

    preset_ns = argparse.Namespace(
        command="funnel",
        env="production",
        limit=100,
        steps=None,
        preset="core-funnel",
        api_url=None,
    )
    assert op_cli.build_payload(preset_ns)["steps"] == [
        "upload_started",
        "upload_succeeded",
        "review_approved",
        "report_generated",
    ]
    with pytest.raises(SystemExit):
        op_cli.resolve_funnel_steps(argparse.Namespace(steps="only_one", preset=None))
    with pytest.raises(SystemExit):
        op_cli.resolve_funnel_steps(
            argparse.Namespace(steps=None, preset="unknown-preset")
        )

    monkeypatch.setattr(
        op_cli,
        "post_json",
        lambda url, key, payload: {
            "steps": [
                {"event": "upload_started", "count": 20},
                {"event": "upload_succeeded", "count": 15},
                {"event": "review_approved", "count": 12},
                {"event": "report_generated", "count": 10},
            ]
        },
    )
    out_md = io.StringIO()
    monkeypatch.setattr("sys.stdout", out_md)
    assert (
        op_cli.main(
            [
                "--env",
                "production",
                "--format",
                "markdown",
                "funnel",
                "--preset",
                "core-funnel",
            ]
        )
        == 0
    )
    md = out_md.getvalue()
    assert "### OpenPanel Funnel Summary (production)" in md
    assert "| 1 | `upload_started` | 20 | 100.0% |" in md
    assert "| 4 | `report_generated` | 10 | 50.0% |" in md

    out_events = io.StringIO()
    monkeypatch.setattr("sys.stdout", out_events)
    monkeypatch.setattr(
        op_cli,
        "post_json",
        lambda url, key, payload: {"events": [{"id": 1}, {"id": 2}]},
    )
    assert op_cli.main(["--env", "staging", "--format", "markdown", "events"]) == 0
    assert "Total returned: 2" in out_events.getvalue()
    assert "| 1 |" not in op_cli.format_markdown_summary(
        {"steps": ["not-a-dict"]}, command="funnel"
    )
    assert "(no funnel steps returned)" in op_cli.format_markdown_summary(
        {"steps": []}, command="funnel"
    )


def test_quality_board_decouples_freshness_from_capability_pass_and_renders_ratchet() -> (
    None
):
    """Freshness and capability are tracked separately; failed/below-floor/stale never yield green."""
    healthy_pair = {
        "staging": {"reachable": True, "status": "healthy"},
        "production": {"reachable": True, "status": "healthy"},
    }
    fresh_ci = {
        "artifacts_count": 1,
        "latest_at_utc": qb.format_utc(BOARD_NOW - timedelta(hours=2)),
    }
    fresh_but_capability_gap = {
        "artifacts_count": 1,
        "latest_at_utc": qb.format_utc(BOARD_NOW - timedelta(hours=4)),
        "completeness": {"completed": 4, "expected": 4},
        "latest": {"status": "fail"},
    }
    verdict = qb.compute_freshness(
        now=BOARD_NOW,
        ci_post=fresh_ci,
        scheduled_audit=fresh_but_capability_gap,
        runtime_health=healthy_pair,
    )
    assert verdict["status"] == "FRESH"
    cap_fail = qb.compute_capability_verdict(
        scheduled_audit=fresh_but_capability_gap,
        benchmark_ratchet={
            "pdf_corpus_oracle": {
                "passed": 14,
                "total": 20,
                "floor_passed": 16,
                "hard_invariant_ok": True,
                "measurement_state": "measured_fresh",
            },
            "financial_scenario_benchmark": {
                "passed": 6,
                "total": 6,
                "floor_passed": 5,
                "hard_invariant_ok": True,
                "measurement_state": "measured_fresh",
            },
        },
    )
    assert cap_fail["status"] == "FAIL"

    rendered = qb.render_html(
        {
            "generated_at_utc": "2026-11-25T12:00:00Z",
            "generated_at_utc8": "2026-11-25 20:00:00 UTC+8",
            "freshness": verdict,
            "capability_verdict": cap_fail,
            "runtime_health": healthy_pair,
            "scheduled_audit": {
                "completeness": {"completed": 4, "expected": 4},
                "runs": [],
            },
            "ci_post": {"runs": []},
            "user_cases": {"total": 50, "domains": []},
            "benchmark_ratchet": {
                "pdf_corpus_oracle": {
                    "passed": 14,
                    "total": 20,
                    "floor_passed": 16,
                    "hard_invariant_ok": True,
                    "measurement_state": "measured_fresh",
                    "p50_seconds": 18.4,
                    "p95_seconds": 95.2,
                    "error_code_counts": {"THREE_STATEMENT_MISMATCH": 6},
                },
                "financial_scenario_benchmark": {
                    "passed": 5,
                    "total": 6,
                    "floor_passed": 5,
                    "hard_invariant_ok": True,
                    "measurement_state": "measured_fresh",
                    "p50_seconds": 6.1,
                    "p95_seconds": 21.0,
                    "error_code_counts": {"ENVELOPE_CONFIRMATION_FAILED": 1},
                },
            },
        }
    )
    assert "Benchmark Capability &amp; Ratchet Gate" in rendered
    assert 'class="banner banner-critical"' in rendered
    assert '<span class="badge badge-bad">14 / 20</span>' in rendered
    assert '<span class="badge badge-warn">5 / 6</span>' in rendered
    assert "14 / 20" in rendered and "Floor: 16" in rendered
    assert "THREE_STATEMENT_MISMATCH: 6" in rendered

    # Passing audit with below-100% ratchet >= floor yields DEGRADED + amber banner-warn
    degraded_cap = qb.compute_capability_verdict(
        scheduled_audit={
            "completeness": {"completed": 4, "expected": 4},
            "latest": {"status": "pass"},
        },
        benchmark_ratchet={
            "pdf_corpus_oracle": {
                "passed": 16,
                "total": 20,
                "floor_passed": 16,
                "hard_invariant_ok": True,
                "measurement_state": "measured_fresh",
            },
            "financial_scenario_benchmark": {
                "passed": 6,
                "total": 6,
                "floor_passed": 5,
                "hard_invariant_ok": True,
                "measurement_state": "measured_fresh",
            },
        },
    )
    assert degraded_cap["status"] == "DEGRADED"
    degraded_html = qb.render_html(
        {
            "generated_at_utc": "2026-11-25T12:00:00Z",
            "generated_at_utc8": "2026-11-25 20:00:00 UTC+8",
            "freshness": verdict,
            "capability_verdict": degraded_cap,
            "runtime_health": healthy_pair,
            "scheduled_audit": {
                "completeness": {"completed": 4, "expected": 4},
                "runs": [],
            },
            "ci_post": {"runs": []},
            "user_cases": {"total": 50, "domains": []},
            "benchmark_ratchet": {
                "pdf_corpus_oracle": {
                    "passed": 16,
                    "total": 20,
                    "floor_passed": 16,
                    "hard_invariant_ok": True,
                    "measurement_state": "measured_fresh",
                },
                "financial_scenario_benchmark": {
                    "passed": 6,
                    "total": 6,
                    "floor_passed": 5,
                    "hard_invariant_ok": True,
                    "measurement_state": "measured_fresh",
                },
            },
        }
    )
    assert 'class="banner banner-warn"' in degraded_html
    assert '<span class="badge badge-warn">16 / 20</span>' in degraded_html
    assert '<span class="badge badge-ok">6 / 6</span>' in degraded_html

    bad_rendered = qb.render_html(
        {
            "generated_at_utc": "2026-11-25T12:00:00Z",
            "generated_at_utc8": "2026-11-25 20:00:00 UTC+8",
            "freshness": verdict,
            "runtime_health": healthy_pair,
            "scheduled_audit": {
                "completeness": {"completed": 4, "expected": 4},
                "runs": [],
            },
            "ci_post": {"runs": []},
            "user_cases": {"total": 50, "domains": []},
            "benchmark_ratchet": {
                "pdf_corpus_oracle": {
                    "passed": 12,
                    "total": 20,
                    "floor_passed": 16,
                    "hard_invariant_ok": False,
                    "measurement_state": "measured_fresh",
                    "error_code_counts": {},
                },
                "financial_scenario_benchmark": {
                    "passed": 3,
                    "total": 6,
                    "floor_passed": 5,
                    "hard_invariant_ok": True,
                    "measurement_state": "measured_fresh",
                    "error_code_counts": {},
                },
            },
        }
    )
    assert '<span class="badge badge-bad">12 / 20</span>' in bad_rendered
    assert '<span class="badge badge-bad">3 / 6</span>' in bad_rendered


def test_quality_board_preserves_last_completed_and_4_state_measurement() -> None:
    """Incomplete/stale/missing ratchets fail closed and never fabricate hard_invariant_ok or measured_fresh."""
    audit_missing_latest = {
        "latest": {
            "created_at": qb.format_utc(BOARD_NOW - timedelta(hours=1)),
            "status": "fail",
            "oracle_summaries": {},
        },
        "runs": [
            {
                "created_at": qb.format_utc(BOARD_NOW - timedelta(hours=1)),
                "status": "fail",
                "oracle_summaries": {},
            },
            {
                "created_at": qb.format_utc(BOARD_NOW - timedelta(hours=25)),
                "status": "pass",
                "oracle_summaries": {
                    "pdf_corpus_oracle_summary": {
                        "fixtures_passed": 18,
                        "fixtures_total": 20,
                        "p50_seconds": 12.0,
                        "p95_seconds": 80.0,
                        "ratchet": {"floor_passed": 12, "hard_invariant_ok": True},
                    },
                    "financial_scenario_benchmark_summary": {
                        "cases_passed": 6,
                        "cases_total": 6,
                    },
                },
            },
        ],
    }
    ratchet = qb._extract_benchmark_ratchet(ROOT, audit_missing_latest, now=BOARD_NOW)
    assert ratchet["pdf_corpus_oracle"]["measurement_state"] == "measured_stale"
    assert ratchet["pdf_corpus_oracle"]["passed"] == 18
    assert ratchet["pdf_corpus_oracle"]["total"] == 20
    assert ratchet["pdf_corpus_oracle"]["floor_passed"] == 17
    assert ratchet["pdf_corpus_oracle"]["hard_invariant_ok"] is True
    assert ratchet["pdf_corpus_oracle"]["last_completed_at_utc"] is not None
    assert (
        ratchet["financial_scenario_benchmark"]["measurement_state"] == "measured_stale"
    )
    assert ratchet["financial_scenario_benchmark"]["passed"] == 6
    # Missing ratchet metadata fails closed!
    assert ratchet["financial_scenario_benchmark"]["hard_invariant_ok"] is False

    # Zero obs_total or unparseable timestamp never becomes measured_fresh
    bad_ts_audit = {
        "latest": {
            "created_at": "not-a-timestamp",
            "status": "pass",
            "oracle_summaries": {
                "pdf_corpus_oracle_summary": {
                    "fixtures_passed": 0,
                    "fixtures_total": 0,
                    "ratchet": {"hard_invariant_ok": True},
                },
                "financial_scenario_benchmark_summary": {
                    "cases_passed": 6,
                    "cases_total": 6,
                    "ratchet": {"hard_invariant_ok": True},
                },
            },
        },
        "runs": [],
    }
    bad_ratchet = qb._extract_benchmark_ratchet(ROOT, bad_ts_audit, now=BOARD_NOW)
    assert bad_ratchet["pdf_corpus_oracle"]["measurement_state"] == "unmeasured"
    assert bad_ratchet["pdf_corpus_oracle"]["hard_invariant_ok"] is False
    assert (
        bad_ratchet["financial_scenario_benchmark"]["measurement_state"]
        == "measured_stale"
    )

    unmeasured = qb._extract_benchmark_ratchet(
        ROOT, {"latest": {}, "runs": []}, now=BOARD_NOW
    )
    assert unmeasured["pdf_corpus_oracle"]["measurement_state"] == "unmeasured"
    assert unmeasured["pdf_corpus_oracle"]["hard_invariant_ok"] is False
    html_text = qb.render_html(
        {
            "generated_at_utc": "2026-11-25T12:00:00Z",
            "generated_at_utc8": "2026-11-25 20:00:00 UTC+8",
            "freshness": {"status": "STALE_WARN", "reasons": []},
            "runtime_health": {
                "staging": {"reachable": True, "status": "healthy"},
                "production": {"reachable": True, "status": "healthy"},
            },
            "scheduled_audit": {
                "completeness": {"completed": 0, "expected": 4},
                "runs": [],
            },
            "ci_post": {"runs": []},
            "user_cases": {"total": 50, "domains": []},
            "benchmark_ratchet": unmeasured,
        }
    )
    assert "unmeasured" in html_text
    assert '<span class="badge badge-bad">unmeasured</span>' in html_text


def test_quality_board_audit_completed_checks_stage_filter_and_ci_pagination() -> None:
    """Failed/timed-out checks do not count as completed; stage records filter to finance_report; CI paginates."""
    audit_zip = _zip_bytes(
        {
            "scheduled-audit-result.json": json.dumps(
                {
                    "scheduled_audit_results": [
                        {
                            "service": "finance_report/app",
                            "version_ref": "v0.3.12",
                            "status": "fail",
                            "summary": "run exited with code 1",
                            "checks": [
                                {"name": "audit_replay", "ok": False, "skipped": False},
                                {"name": "core_journey", "ok": True, "skipped": False},
                                {
                                    "name": "pdf_corpus_oracle",
                                    "ok": False,
                                    "skipped": False,
                                },
                                {
                                    "name": "financial_scenario_benchmark",
                                    "ok": False,
                                    "skipped": False,
                                },
                            ],
                        }
                    ]
                }
            ).encode("utf-8")
        }
    )
    other_stage_zip = _zip_bytes(
        {
            "stage-prod.release_integrity-post-tag-v3.2.79.json": json.dumps(
                {
                    "env": "prod.release_integrity",
                    "subject": "tag:v3.2.79",
                    "verdict": "pass",
                    "checks": [
                        {
                            "name": "platform/todo:prod_gate",
                            "ok": True,
                            "detail": "[v3.2.79] passed",
                        }
                    ],
                }
            ).encode("utf-8")
        }
    )
    fr_stage_zip = _zip_bytes(
        {
            "stage-prod.release_integrity-operation-tag-v3.2.77.json": json.dumps(
                {
                    "env": "prod.release_integrity",
                    "subject": "tag:v3.2.77",
                    "verdict": "fail",
                    "finished_at": "2026-11-30T09:05:27Z",
                    "run_url": "https://github.com/wangzitian0/infra2/actions/runs/46381700400",
                    "units": ["app:finance_report/app", "app:truealpha/app"],
                    "checks": [
                        {
                            "name": "finance_report/app:prod_gate",
                            "ok": True,
                            "detail": "[v0.3.13] prod_gate passed",
                        },
                        {
                            "name": "truealpha/app:prod_gate",
                            "ok": False,
                            "detail": "[v0.3.28] failed",
                        },
                    ],
                }
            ).encode("utf-8")
        }
    )
    ci_zip = _zip_bytes(
        {
            "ci-post-telemetry.json": json.dumps(
                {
                    "run_id": "902",
                    "run_url": "https://github.com/o/f/actions/runs/902",
                    "sha": "abcdef1234",
                    "ref": "refs/heads/main",
                    "generated_at_utc": qb.format_utc(
                        BOARD_NOW - timedelta(minutes=30)
                    ),
                    "timing": {
                        "execution_seconds": 180,
                        "budget": {"budget_seconds": 480, "state": "within"},
                    },
                    "coverage": {
                        "backend": {"percent_covered": 95.0},
                        "frontend": {"lines_pct": 81.0, "branches_pct": 70.0},
                    },
                }
            ).encode("utf-8")
        }
    )

    seen_urls: list[str] = []

    def fake_opener(request: Any, _timeout: float) -> _FakeResp:
        url = request.full_url
        seen_urls.append(url)
        if "name=scheduled-audit-results" in url:
            return _FakeResp(
                json.dumps(
                    {
                        "artifacts": [
                            {
                                "id": 1,
                                "expired": False,
                                "created_at": qb.format_utc(
                                    BOARD_NOW - timedelta(hours=1)
                                ),
                                "archive_download_url": "https://api.github.com/audit-fail.zip",
                                "workflow_run": {"id": 46342462543},
                            }
                        ]
                    }
                ).encode("utf-8")
            )
        if url == "https://api.github.com/audit-fail.zip":
            return _FakeResp(audit_zip)
        if "/actions/runs/46342462543/artifacts" in url:
            return _FakeResp(b'{"artifacts": []}')
        if "workflows/reconcile-iac-inputs.yml/runs" in url:
            assert "event=push" not in url
            return _FakeResp(
                json.dumps(
                    {
                        "workflow_runs": [
                            {"id": 9001, "event": "push"},
                            {"id": 9002, "event": "workflow_dispatch"},
                        ]
                    }
                ).encode("utf-8")
            )
        if "/actions/runs/9001/artifacts" in url:
            return _FakeResp(
                json.dumps(
                    {
                        "artifacts": [
                            {
                                "id": 501,
                                "name": "stage-prod.release_integrity-post-tag-v3.2.79",
                                "expired": False,
                                "archive_download_url": "https://api.github.com/other-stage.zip",
                            }
                        ]
                    }
                ).encode("utf-8")
            )
        if url == "https://api.github.com/other-stage.zip":
            return _FakeResp(other_stage_zip)
        if "/actions/runs/9002/artifacts" in url:
            return _FakeResp(
                json.dumps(
                    {
                        "artifacts": [
                            {
                                "id": 502,
                                "name": "stage-prod.release_integrity-operation-tag-v3.2.77",
                                "expired": False,
                                "archive_download_url": "https://api.github.com/fr-stage.zip",
                            }
                        ]
                    }
                ).encode("utf-8")
            )
        if url == "https://api.github.com/fr-stage.zip":
            return _FakeResp(fr_stage_zip)
        if "name=ci-post-telemetry" in url and "&page=1" in url:
            pr_burst = [
                {
                    "id": 1000 + i,
                    "expired": False,
                    "created_at": qb.format_utc(BOARD_NOW - timedelta(hours=2)),
                    "archive_download_url": "https://api.github.com/pr.zip",
                    "workflow_run": {"id": 2000 + i, "head_branch": f"pr-{i}"},
                }
                for i in range(100)
            ]
            return _FakeResp(json.dumps({"artifacts": pr_burst}).encode("utf-8"))
        if "name=ci-post-telemetry" in url and "&page=2" in url:
            return _FakeResp(
                json.dumps(
                    {
                        "artifacts": [
                            {
                                "id": 2001,
                                "expired": False,
                                "created_at": qb.format_utc(
                                    BOARD_NOW - timedelta(minutes=30)
                                ),
                                "archive_download_url": "https://api.github.com/ci-page2.zip",
                                "workflow_run": {"id": 902, "head_branch": "main"},
                            }
                        ]
                    }
                ).encode("utf-8")
            )
        if url == "https://api.github.com/ci-page2.zip":
            return _FakeResp(ci_zip)
        if "workflows/ci.yml/runs" in url:
            return _FakeResp(b'{"workflow_runs": []}')
        raise AssertionError(f"unexpected URL: {url}")

    expected = (
        "audit_replay",
        "core_journey",
        "pdf_corpus_oracle",
        "financial_scenario_benchmark",
    )
    audit = qb.collect_scheduled_audit(
        "wangzitian0/infra2", expected_checks=expected, opener=fake_opener
    )
    assert audit["completeness"] == {"completed": 1, "expected": 4, "ratio": 0.25}

    prod_rec = qb._latest_stage_record_for(
        "wangzitian0/infra2",
        prefix=(
            "stage-prod.release_integrity-post-",
            "stage-prod.release_integrity-operation-",
        ),
        token="",
        opener=fake_opener,
    )
    assert prod_rec is not None
    assert prod_rec["subject"] == "tag:v0.3.13"
    assert prod_rec["verdict"] == "pass"

    ci_data = qb.collect_ci_post("wangzitian0/finance_report", opener=fake_opener)
    assert ci_data["artifacts_count"] == 1
    assert ci_data["latest"]["sha"] == "abcdef1"
    assert any("page=2" in u for u in seen_urls)


def test_render_html_shows_stage_records_ratchet_fields_and_invariant_core_junit(
    tmp_path: Path,
) -> None:
    """render_html displays stage_records, artifact_floor_passed, uc_coverage, and fail-closed invariant_core."""
    from common.testing import invariant_core

    junit_dir = tmp_path / "junit"
    junit_dir.mkdir()
    (junit_dir / "backend-shard-1.xml").write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" tests="4" failures="0" errors="0" skipped="0">
    <testcase classname="tests.ledger.test_accounting_equation" name="test_a" time="0.1" />
    <testcase classname="tests.ledger.test_accounting_equation.Suite" name="test_b" time="0.1" />
    <testcase classname="tests.reporting.test_report_integrity" name="test_c" time="0.1" />
    <testcase classname="tests.api.test_unrelated" name="test_d" time="0.1"><failure message="boom" /></testcase>
  </testsuite>
</testsuites>
""",
        encoding="utf-8",
    )
    (junit_dir / "vitest-junit.xml").write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="src/__tests__/auth.test.ts" tests="2" failures="0" errors="0" skipped="0">
    <testcase classname="src/__tests__/auth.test.ts" name="auth" time="0.01" />
    <testcase classname="src/__tests__/unrelated.test.ts" name="other" time="0.01"><failure message="ignored" /></testcase>
  </testsuite>
</testsuites>
""",
        encoding="utf-8",
    )
    ic_json = tmp_path / "invariant-core-summary.json"
    assert (
        invariant_core.main(
            ["--junit-dir", str(junit_dir), "--output", str(ic_json), "--fail-on-error"]
        )
        == 0
    )
    ic_summary = json.loads(ic_json.read_text(encoding="utf-8"))
    assert ic_summary["passed"] == 4
    assert ic_summary["failed"] == 0
    assert ic_summary["skipped"] == 0
    assert ic_summary["errors"] == 0
    assert ic_summary["files_covered"] == [
        "src/__tests__/auth.test.ts",
        "tests/ledger/test_accounting_equation.py",
        "tests/reporting/test_report_integrity.py",
    ]
    # Missing expected lane fails closed with missing_files populated
    assert (
        invariant_core.main(
            [
                "--junit-dir",
                str(junit_dir),
                "--output",
                str(tmp_path / "ic-missing-lane.json"),
                "--expect-lane",
                "schema-migrations",
                "--fail-on-error",
            ]
        )
        == 1
    )
    missing_sum = json.loads(
        (tmp_path / "ic-missing-lane.json").read_text(encoding="utf-8")
    )
    assert missing_sum["missing_files"] == [
        "tests/schema_migrations/test_trigger_function_drift.py"
    ]

    # Adding schema-migrations JUnit XML satisfies --expect-lane schema-migrations
    (junit_dir / "schema-migrations.xml").write_text(
        '<testsuite tests="1"><testcase classname="tests.schema_migrations.test_trigger_function_drift" name="test_trig"/></testsuite>',
        encoding="utf-8",
    )
    assert (
        invariant_core.main(
            [
                "--junit-dir",
                str(junit_dir),
                "--output",
                str(tmp_path / "ic-lane-ok.json"),
                "--expect-lane",
                "schema-migrations",
                "--fail-on-error",
            ]
        )
        == 0
    )

    # Skipped invariant_core test fails closed
    (junit_dir / "vitest-skip.xml").write_text(
        '<testsuites><testsuite name="src/__tests__/middleware.test.ts" tests="1" skipped="1"><testcase classname="src/__tests__/middleware.test.ts" name="mw"><skipped message="skip"/></testcase></testsuite></testsuites>',
        encoding="utf-8",
    )
    assert (
        invariant_core.main(
            [
                "--junit-dir",
                str(junit_dir),
                "--output",
                str(tmp_path / "ic-skip.json"),
                "--fail-on-error",
            ]
        )
        == 1
    )
    assert (
        json.loads((tmp_path / "ic-skip.json").read_text(encoding="utf-8"))["ok"]
        is False
    )

    # Corrupt XML fails closed
    (junit_dir / "corrupt.xml").write_text("<not-closed", encoding="utf-8")
    assert (
        invariant_core.main(
            [
                "--junit-dir",
                str(junit_dir),
                "--output",
                str(tmp_path / "ic-corrupt.json"),
                "--fail-on-error",
            ]
        )
        == 1
    )
    (junit_dir / "vitest-skip.xml").unlink()
    (junit_dir / "corrupt.xml").unlink()

    (junit_dir / "vitest-fail.xml").write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="src/lib/audit/money/money.conformance.test.ts" tests="1" failures="1">
    <testcase classname="src/lib/audit/money/money.conformance.test.ts" name="money" time="0.01"><failure message="drift" /></testcase>
  </testsuite>
</testsuites>
""",
        encoding="utf-8",
    )
    assert (
        invariant_core.main(
            [
                "--junit-dir",
                str(junit_dir),
                "--output",
                str(tmp_path / "invariant-core-fail.json"),
                "--fail-on-error",
            ]
        )
        == 1
    )

    telemetry_out = tmp_path / "ci-post-telemetry.json"
    assert (
        ci_telemetry.main(
            [
                "--invariant-core-json",
                str(ic_json),
                "--sha",
                "1234567",
                "--ref",
                "refs/heads/main",
                "--event-name",
                "push",
                "--run-id",
                "42",
                "--run-url",
                "https://github.example/runs/42",
                "--output",
                str(telemetry_out),
            ]
        )
        == 0
    )
    telemetry_payload = json.loads(telemetry_out.read_text(encoding="utf-8"))
    assert telemetry_payload["invariant_core"]["status"] == "pass"
    assert telemetry_payload["invariant_core"]["ok"] is True

    # _resolve_suite_ratchet must mark prior_sum with obs_total <= 0 as unmeasured.
    zero_prior = qb._resolve_suite_ratchet(
        runs=[
            {
                "created_at": "2026-11-24T12:00:00Z",
                "oracle_summaries": {
                    "pdf_corpus_oracle_summary": {
                        "fixtures_total": 0,
                        "fixtures_passed": 0,
                    }
                },
            }
        ],
        latest={"created_at": "2026-11-25T12:00:00Z", "oracle_summaries": {}},
        summary_key="pdf_corpus_oracle_summary",
        passed_key="fixtures_passed",
        total_key="fixtures_total",
        policy={"total_expected": 20, "floor_passed": 18},
        default_expected=20,
        current_now=BOARD_NOW,
    )
    assert zero_prior["measurement_state"] == "unmeasured"

    rendered = qb.render_html(
        {
            "generated_at_utc": "2026-11-25T12:00:00Z",
            "generated_at_utc8": "2026-11-25 20:00:00 UTC+8",
            "freshness": {"status": "FRESH", "reasons": []},
            "capability_verdict": {"status": "PASS", "reasons": []},
            "runtime_health": {
                "staging": {"env": "staging", "status": "healthy"},
                "production": {"env": "production", "status": "healthy"},
            },
            "stage_records": {
                "staging": {
                    "env": "staging",
                    "subject": "tag:v0.3.16",
                    "verdict": "pass",
                    "finished_at": "2026-11-25T04:00:00Z",
                    "run_url": "https://github.com/wangzitian0/infra2/actions/runs/1001",
                },
                "production": {
                    "env": "production",
                    "subject": "tag:v0.3.15",
                    "verdict": "pass",
                    "finished_at": "2026-11-25T03:00:00Z",
                    "run_url": "https://github.com/wangzitian0/infra2/actions/runs/1000",
                },
            },
            "scheduled_audit": {
                "completeness": {"completed": 4, "expected": 4},
                "latest": {"status": "pass"},
                "runs": [],
            },
            "benchmark_ratchet": {
                "pdf_corpus_oracle": {
                    "passed": 20,
                    "total": 20,
                    "floor_passed": 19,
                    "artifact_floor_passed": 18,
                    "hard_invariant_ok": True,
                    "measurement_state": "measured_fresh",
                    "last_completed_at_utc": "2026-11-25T10:00:00Z",
                },
                "financial_scenario_benchmark": {
                    "passed": 6,
                    "total": 6,
                    "floor_passed": 6,
                    "hard_invariant_ok": True,
                    "measurement_state": "measured_fresh",
                    "uc_coverage": "27/27",
                    "last_completed_at_utc": "2026-11-25T10:00:00Z",
                },
            },
            "ci_post": {
                "runs": [
                    {
                        "sha": "abc1234",
                        "run_url": "https://github.com/wangzitian0/finance_report/actions/runs/99",
                        "generated_at_utc": "2026-11-25T11:00:00Z",
                        "execution_seconds": 200,
                        "budget_seconds": 900,
                        "budget_state": "within",
                        "backend": {"percent_covered": 95.0},
                        "frontend": {"lines_pct": 94.0, "branches_pct": 88.0},
                        "invariant_core": telemetry_payload["invariant_core"],
                    }
                ]
            },
            "user_cases": {"total": 50, "domains": [], "tiers": {}, "refs": {}},
        }
    )
    assert "Freshness Heartbeat: FRESH" in rendered
    assert "Capability Verdict: PASS" in rendered
    assert "tag:v0.3.16" in rendered and "tag:v0.3.15" in rendered
    assert "2026-11-25 12:00:00 UTC+8" in rendered
    assert "https://github.com/wangzitian0/infra2/actions/runs/1001" in rendered
    assert "artifact floor: 18" in rendered
    assert "UC coverage: 27/27" in rendered
    assert '<span class="badge badge-ok">pass</span>' in rendered


def test_probe_runtime_health_and_collect_scheduled_audit_support_nested_and_sdk415() -> (
    None
):
    """probe_runtime_health handles ok=bool (v4.15+); collect_scheduled_audit reads nested result JSON."""
    health = qb.probe_runtime_health(
        "https://staging.example/api/health",
        label="staging",
        opener=lambda _req, _timeout=None: _FakeResp(
            json.dumps(
                {
                    "status": "healthy",
                    "version": "v0.3.99",
                    "timestamp": "2026-12-08T04:00:00Z",
                    "checks": {
                        "postgres": {"ok": True, "detail": "ok", "duration_ms": 1.2},
                        "redis": {"ok": False, "detail": "down", "duration_ms": 2.0},
                    },
                }
            ).encode("utf-8")
        ),
    )
    assert health["checks"]["postgres"]["status"] == "present"
    assert health["checks"]["redis"]["status"] == "absent"

    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "scheduled-audit-artifacts/scheduled-audit-result.json",
            json.dumps(
                {
                    "scheduled_audit_results": [
                        {
                            "service": "finance_report/app",
                            "status": "pass",
                            "version_ref": "v0.3.99",
                            "checks": [
                                {
                                    "name": "ai_provider_connectivity",
                                    "ok": True,
                                    "skipped": False,
                                    "seconds": 5.0,
                                },
                                {
                                    "name": "market_data_e2e",
                                    "ok": True,
                                    "skipped": False,
                                    "seconds": 9.0,
                                },
                            ],
                        }
                    ]
                }
            ),
        )
    nested_zip = buf.getvalue()

    def _opener(req, _timeout=None):
        url = req.full_url
        if "artifacts?name=scheduled-audit-results" in url:
            return _FakeResp(
                json.dumps(
                    {
                        "artifacts": [
                            {
                                "id": 1,
                                "expired": False,
                                "created_at": qb.format_utc(
                                    BOARD_NOW - timedelta(minutes=10)
                                ),
                                "archive_download_url": "https://api.github.com/nested.zip",
                                "workflow_run": {"id": 555},
                            }
                        ]
                    }
                ).encode("utf-8")
            )
        if url == "https://api.github.com/nested.zip":
            return _FakeResp(nested_zip)
        if "/actions/runs/555/artifacts" in url:
            return _FakeResp(b'{"artifacts": []}')
        raise AssertionError(f"unexpected URL: {url}")

    audit = qb.collect_scheduled_audit(
        "wangzitian0/infra2",
        expected_checks=("ai_provider_connectivity", "market_data_e2e"),
        opener=_opener,
    )
    assert audit["completeness"] == {"completed": 2, "expected": 2, "ratio": 1.0}
    assert audit["latest"]["version_ref"] == "v0.3.99"


def test_corrupt_junit_xml_node_extraction_and_board_fail_closed_verdicts(
    tmp_path: Path,
) -> None:
    """Malicious/corrupt XML, failed main runs, nested benchmark paths, and bad audit metadata fail closed."""
    bad_xml = tmp_path / "broken.xml"
    bad_xml.write_text("<testsuite><testcase", encoding="utf-8")
    good_xml = tmp_path / "good.xml"
    good_xml.write_text(
        "<testsuite tests='2'>"
        "<testcase classname='tests.e2e.test_gxs_browser_journey' name='test_gxs_browser_upload_to_saved_package'/>"
        "<testcase classname='tests.e2e.test_gxs_browser_journey' name='test_param[a]'/>"
        "</testsuite>",
        encoding="utf-8",
    )
    file_summary = ci_telemetry.summarize_junit_files(
        [good_xml, bad_xml], repo_root=ROOT
    )
    assert file_summary[ci_telemetry.CORRUPT_XML_SENTINEL]["status"] == "fail"
    assert file_summary[ci_telemetry.CORRUPT_XML_SENTINEL]["errors"] == 1
    assert file_summary["tests/e2e/test_gxs_browser_journey.py"]["status"] == "pass"

    node_summary = ci_telemetry.summarize_junit_nodes(
        [good_xml, bad_xml], repo_root=ROOT
    )
    assert node_summary[ci_telemetry.CORRUPT_XML_SENTINEL]["status"] == "fail"
    assert (
        node_summary[
            "tests/e2e/test_gxs_browser_journey.py::test_gxs_browser_upload_to_saved_package"
        ]["status"]
        == "pass"
    )
    assert (
        node_summary["tests/e2e/test_gxs_browser_journey.py::test_param"]["status"]
        == "pass"
    )

    bytes_nodes = ci_telemetry.summarize_junit_xml_bytes_nodes(
        {
            "ok.xml": good_xml.read_bytes(),
            "bad.xml": b"<not-valid",
        },
        repo_root=ROOT,
    )
    assert bytes_nodes[ci_telemetry.CORRUPT_XML_SENTINEL]["status"] == "fail"
    assert (
        bytes_nodes[
            "tests/e2e/test_gxs_browser_journey.py::test_gxs_browser_upload_to_saved_package"
        ]["status"]
        == "pass"
    )

    # collect_ci_post strips passing test_files/test_nodes from failed main runs while keeping failing entries.
    failed_ci_zip = _zip_bytes(
        {
            "ci-post-telemetry.json": json.dumps(
                {
                    "run_id": "701",
                    "sha": "deadbeef1234",
                    "ref": "refs/heads/main",
                    "generated_at_utc": qb.format_utc(
                        BOARD_NOW - timedelta(minutes=20)
                    ),
                    "jobs": {"backend": "failure", "frontend-vitest": "success"},
                    "test_files": {
                        "apps/backend/tests/identity/test_auth_router.py": {
                            "passed": 1,
                            "failed": 0,
                            "skipped": 0,
                            "errors": 0,
                            "total": 1,
                            "status": "pass",
                        },
                        "apps/backend/tests/ledger/test_accounting_equation.py": {
                            "passed": 0,
                            "failed": 1,
                            "skipped": 0,
                            "errors": 0,
                            "total": 1,
                            "status": "fail",
                        },
                    },
                    "test_nodes": {
                        "apps/backend/tests/identity/test_auth_router.py::test_login": {
                            "passed": 1,
                            "failed": 0,
                            "skipped": 0,
                            "errors": 0,
                            "total": 1,
                            "status": "pass",
                        },
                        "apps/backend/tests/ledger/test_accounting_equation.py::test_eq": {
                            "passed": 0,
                            "failed": 1,
                            "skipped": 0,
                            "errors": 0,
                            "total": 1,
                            "status": "fail",
                        },
                    },
                }
            ).encode("utf-8")
        }
    )
    nested_audit_zip = _zip_bytes(
        {
            "scheduled-audit-artifacts/scheduled-audit-result.json": json.dumps(
                {
                    "scheduled_audit_results": [
                        {
                            "service": "finance_report/app",
                            "status": "pass",
                            "version_ref": "v0.3.99",
                            "checks": [],
                        }
                    ]
                }
            ).encode("utf-8"),
            "scheduled-audit-artifacts/finance_report_app/financial_scenario_benchmark.json": json.dumps(
                {
                    "results": [
                        {"case_id": "case_1", "status": "PASSED"},
                        {"case_id": "case_2", "status": "SKIPPED"},
                    ]
                }
            ).encode("utf-8"),
        }
    )

    def _board_opener(req, _timeout=None):
        url = req.full_url
        if "name=ci-post-telemetry" in url:
            return _FakeResp(
                json.dumps(
                    {
                        "artifacts": [
                            {
                                "id": 7011,
                                "expired": False,
                                "created_at": qb.format_utc(
                                    BOARD_NOW - timedelta(minutes=20)
                                ),
                                "archive_download_url": "https://api.github.com/failed-ci.zip",
                                "workflow_run": {"id": 701, "head_branch": "main"},
                            }
                        ]
                    }
                ).encode("utf-8")
            )
        if url == "https://api.github.com/failed-ci.zip":
            return _FakeResp(failed_ci_zip)
        if "workflows/ci.yml/runs" in url:
            return _FakeResp(
                json.dumps(
                    {"workflow_runs": [{"id": 701, "conclusion": "failure"}]}
                ).encode("utf-8")
            )
        if "name=scheduled-audit-results" in url:
            return _FakeResp(
                json.dumps(
                    {
                        "artifacts": [
                            {
                                "id": 7022,
                                "expired": False,
                                "created_at": qb.format_utc(
                                    BOARD_NOW - timedelta(minutes=10)
                                ),
                                "archive_download_url": "https://api.github.com/nested-audit.zip",
                                "workflow_run": {"id": 702},
                            }
                        ]
                    }
                ).encode("utf-8")
            )
        if url == "https://api.github.com/nested-audit.zip":
            return _FakeResp(nested_audit_zip)
        if "/actions/runs/702/artifacts" in url:
            return _FakeResp(b'{"artifacts": []}')
        raise AssertionError(f"unexpected URL: {url}")

    failed_ci = qb.collect_ci_post("wangzitian0/finance_report", opener=_board_opener)
    assert failed_ci["latest"]["run_failed"] is True
    assert (
        "apps/backend/tests/identity/test_auth_router.py"
        not in failed_ci["latest"]["test_files"]
    )
    assert (
        "apps/backend/tests/ledger/test_accounting_equation.py"
        in failed_ci["latest"]["test_files"]
    )
    assert (
        "apps/backend/tests/identity/test_auth_router.py::test_login"
        not in failed_ci["latest"]["test_nodes"]
    )

    nested_audit = qb.collect_scheduled_audit(
        "wangzitian0/infra2", expected_checks=(), opener=_board_opener
    )
    assert nested_audit["latest"]["benchmark_case_verdicts"] == {
        "1": "PASS",
        "2": "FAIL",
    }

    ssot_path = ROOT / "common/meta/flows/user_cases_ssot.json"
    mini_ssot = tmp_path / "ssot.json"
    mini_ssot.write_text(
        json.dumps(
            {
                "version": "3.0.0",
                "domains": [
                    {
                        "id": "identity",
                        "name": "Identity",
                        "kind": "business",
                        "summary": "Identity",
                        "user_cases": [
                            {
                                "uc_id": "UC-01",
                                "level": "core",
                                "required_proof_mode": "deterministic_e2e",
                                "driving_domain": "identity",
                                "supporting_domains": [],
                                "name": "Register",
                                "title": "注册",
                                "ui_surface": "/login",
                                "component": "LoginPage",
                                "backend_endpoint": "POST /auth/register",
                                "invariant": "ok",
                                "backend_test_ref": "apps/backend/tests/identity/test_auth_router.py",
                                "frontend_test_ref": "apps/frontend/src/__tests__/loginPage.test.tsx",
                                "e2e_test_ref": "tests/e2e/test_auth_flows.py",
                                "benchmark_cases": [],
                                "gap_issue": None,
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    pass_rec = {
        "passed": 1,
        "failed": 0,
        "skipped": 0,
        "errors": 0,
        "total": 1,
        "status": "pass",
    }
    base_ci = {
        "latest": {
            "run_failed": False,
            "jobs": {"backend": "success"},
            "test_files": {
                "apps/backend/tests/identity/test_auth_router.py": pass_rec,
                "apps/frontend/src/__tests__/loginPage.test.tsx": pass_rec,
            },
            "test_nodes": {},
        }
    }
    base_audit = {
        "latest": {
            "status": "pass",
            "version_ref": "v0.3.26",
            "e2e_test_files": {"tests/e2e/test_auth_flows.py": pass_rec},
            "e2e_test_nodes": {},
            "benchmark_case_verdicts": {},
        }
    }
    healthy_rt = {"staging": {"status": "healthy", "version": "v0.3.26"}}
    fresh_meta = {"ci_age_hours": 1.0, "audit_age_hours": 1.0}
    good_ratchet = {"financial_scenario_benchmark": {"hard_invariant_ok": True}}

    # Baseline valid state -> PASS
    assert (
        qb.collect_user_cases(
            mini_ssot,
            ci_post=base_ci,
            scheduled_audit=base_audit,
            freshness=fresh_meta,
            runtime_health=healthy_rt,
            benchmark_ratchet=good_ratchet,
        )["cases"][0]["verdict"]
        == "PASS"
    )
    # Failed scheduled_audit -> STALE
    assert (
        qb.collect_user_cases(
            mini_ssot,
            ci_post=base_ci,
            scheduled_audit={"latest": {**base_audit["latest"], "status": "fail"}},
            freshness=fresh_meta,
            runtime_health=healthy_rt,
            benchmark_ratchet=good_ratchet,
        )["cases"][0]["verdict"]
        == "STALE"
    )
    # Version drift between scheduled_audit and staging -> STALE
    assert (
        qb.collect_user_cases(
            mini_ssot,
            ci_post=base_ci,
            scheduled_audit={
                "latest": {**base_audit["latest"], "version_ref": "v0.3.25"}
            },
            freshness=fresh_meta,
            runtime_health=healthy_rt,
            benchmark_ratchet=good_ratchet,
        )["cases"][0]["verdict"]
        == "STALE"
    )
    # hard_invariant_ok=False -> STALE
    assert (
        qb.collect_user_cases(
            mini_ssot,
            ci_post=base_ci,
            scheduled_audit=base_audit,
            freshness=fresh_meta,
            runtime_health=healthy_rt,
            benchmark_ratchet={
                "financial_scenario_benchmark": {"hard_invariant_ok": False}
            },
        )["cases"][0]["verdict"]
        == "STALE"
    )
    # Failed main CI run -> STALE (passing entries stripped)
    assert (
        qb.collect_user_cases(
            mini_ssot,
            ci_post={"latest": {**base_ci["latest"], "run_failed": True}},
            scheduled_audit=base_audit,
            freshness=fresh_meta,
            runtime_health=healthy_rt,
            benchmark_ratchet=good_ratchet,
        )["cases"][0]["verdict"]
        == "STALE"
    )
    assert ssot_path.is_file()
