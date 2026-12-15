"""Observability, CI timing summary, CI post-telemetry, live quality board, and OpenPanel CLI."""

from __future__ import annotations

import argparse
import http.server
import io
import json
import re
import sys
import threading
import urllib.error
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from infra2_sdk.delivery import RuntimeHooksManifest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.observability import openpanel_query as op_cli  # noqa: E402
from common.testing import quality_board as qb  # noqa: E402

BOARD_NOW = datetime(2026, 11, 25, 12, 0, 0, tzinfo=UTC)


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
        output_dir=out_dir,
        repo_root=ROOT,
        infra2_repo="wangzitian0/infra2",
        opener=fake_opener,
        now=BOARD_NOW,
    )
    # Default write_dashboard does not scrape cross-repo infra2 artifacts.
    local_only = qb.build_dashboard_data(
        repo_root=ROOT, opener=fake_opener, now=BOARD_NOW
    )
    assert local_only["scheduled_audit"]["runs"] == []
    assert local_only["stage_records"] == {"staging": None, "production": None}
    assert data["freshness"]["status"] == "FRESH"
    assert data["capability_verdict"]["status"] == "PASS"
    assert data["freshness"]["completeness"] == {
        "completed": len(expected_audit_checks),
        "expected": len(expected_audit_checks),
    }
    # Current ratchet_policy.json floors override stale artifact floors (12 -> 20, 3 -> 6)
    assert data["benchmark_ratchet"]["pdf_corpus_oracle"]["floor_passed"] == 20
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
    assert ratchet["pdf_corpus_oracle"]["floor_passed"] == 20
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
                        "invariant_core": {"status": "pass", "ok": True, **ic_summary},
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
    bytes_summary = qb.summarize_junit_xml_bytes(
        {
            "ok.xml": good_xml.read_bytes(),
            "bad.xml": b"<not-valid",
        },
        repo_root=ROOT,
    )
    assert bytes_summary[qb.CORRUPT_XML_SENTINEL]["status"] == "fail"
    assert bytes_summary[qb.CORRUPT_XML_SENTINEL]["errors"] == 1
    assert bytes_summary["tests/e2e/test_gxs_browser_journey.py"]["status"] == "pass"

    bytes_nodes = qb.summarize_junit_xml_bytes_nodes(
        {
            "ok.xml": good_xml.read_bytes(),
            "bad.xml": b"<not-valid",
        },
        repo_root=ROOT,
    )
    assert bytes_nodes[qb.CORRUPT_XML_SENTINEL]["status"] == "fail"
    assert (
        bytes_nodes[
            "tests/e2e/test_gxs_browser_journey.py::test_gxs_browser_upload_to_saved_package"
        ]["status"]
        == "pass"
    )
    assert (
        bytes_nodes["tests/e2e/test_gxs_browser_journey.py::test_param"]["status"]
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


def test_quality_board_fetch_bytes_uses_sdk_http_and_strips_auth_on_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default _fetch_bytes delegates to infra2_sdk.http.create_http_client without forwarding Authorization."""
    seen: list[tuple[str, dict[str, str]]] = []

    class _FakeResp:
        def __init__(
            self, status_code: int, headers: dict[str, str], content: bytes
        ) -> None:
            self.status_code = status_code
            self.headers = headers
            self.content = content

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class _FakeClient:
        def __init__(self, *, timeout: float, follow_redirects: bool) -> None:
            assert timeout == 7.5 and follow_redirects is False

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def get(
            self, url: str, headers: dict[str, str] | None = None
        ) -> _FakeResp:
            seen.append((url, dict(headers or {})))
            if len(seen) == 1:
                return _FakeResp(
                    302,
                    {"Location": "https://blob.example/artifact.zip"},
                    b"",
                )
            return _FakeResp(200, {"Content-Type": "application/zip"}, b"PK-data")

    monkeypatch.setattr(qb, "create_http_client", _FakeClient)
    status, resp_headers, body = qb._fetch_bytes(
        "https://api.github.com/repos/o/r/actions/artifacts/1/zip",
        headers={"Authorization": "Bearer secret", "User-Agent": "ua"},
        timeout=7.5,
    )
    assert status == 200 and body == b"PK-data"
    assert resp_headers["content-type"] == "application/zip"
    assert seen == [
        (
            "https://api.github.com/repos/o/r/actions/artifacts/1/zip",
            {"Authorization": "Bearer secret", "User-Agent": "ua"},
        ),
        ("https://blob.example/artifact.zip", {"User-Agent": "ua"}),
    ]
