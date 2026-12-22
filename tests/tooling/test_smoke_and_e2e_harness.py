"""Smoke script, test DB reaper, E2E auto-accept poller, version check pin, PDF oracle, and FX seeding."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

import httpx
import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[2]
_BACKEND_DIR = str(ROOT / "apps/backend")
for _p in (str(ROOT), _BACKEND_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from common.testing import db_isolation as rtd  # noqa: E402
from src.identity.base.types.auth import LoginRequest  # noqa: E402
from tests.e2e.deployment_pin import assert_pinned_deployment, expected_version_from_env  # noqa: E402

from tests.e2e.test_runtime_surface_smoke import (  # noqa: E402
    SURFACE_SSR_ROUTES,
    verify_health_dependencies_and_cors,
    verify_routes_and_auth_contract,
)

VERSION_CHECK_COMMIT = "962a038f0629ad1db0860f2e9a2cb6a063cd97c1"


class _SmokeStubServer:
    def __init__(
        self,
        health_payload: dict[str, Any],
        *,
        statements_status: int = 401,
        include_cors_header: bool = True,
    ) -> None:
        self.cases: dict[str, dict[str, Any]] = {
            "default": {
                "health_payload": health_payload,
                "statements_status": statements_status,
                "include_cors_header": include_cors_header,
                "requests": [],
            }
        }
        parent = self

        def _resolve_case(raw_path: str) -> tuple[dict[str, Any], str]:
            if raw_path.startswith("/_case/"):
                rest = raw_path[len("/_case/") :]
                case_id, _, sub_path = rest.partition("/")
                cfg = parent.cases[case_id]
                return cfg, "/" + sub_path
            return parent.cases["default"], raw_path

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_OPTIONS(self) -> None:
                cfg, rel_path = _resolve_case(self.path)
                cfg["requests"].append(("OPTIONS", rel_path))
                self.send_response(200)
                if cfg["include_cors_header"]:
                    self.send_header(
                        "Access-Control-Allow-Origin", self.headers.get("Origin", "*")
                    )
                self.end_headers()

            def do_GET(self) -> None:
                cfg, rel_path = _resolve_case(self.path)
                cfg["requests"].append(("GET", rel_path))
                parsed = urlparse(rel_path)
                if parsed.path == "/api/health":
                    body = json.dumps(cfg["health_payload"]).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if parsed.path == "/api/statements":
                    st = cfg["statements_status"]
                    body = (
                        b'{"status":"unexpected-public"}'
                        if st == 200
                        else b'{"detail":"Not authenticated"}'
                    )
                    self.send_response(st)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = b"ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                cfg, rel_path = _resolve_case(self.path)
                cfg["requests"].append(("POST", rel_path))
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length)
                if rel_path == "/api/auth/login":
                    try:
                        payload = json.loads(raw_body.decode("utf-8"))
                        LoginRequest.model_validate(payload)
                    except (UnicodeDecodeError, json.JSONDecodeError, ValidationError):
                        body = b'{"detail":"Validation error"}'
                        self.send_response(422)
                    else:
                        body = b'{"detail":"Invalid email or password"}'
                        self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def add_case(
        self,
        case_id: str,
        health_payload: dict[str, Any],
        *,
        statements_status: int = 401,
        include_cors_header: bool = True,
    ) -> str:
        self.cases[case_id] = {
            "health_payload": health_payload,
            "statements_status": statements_status,
            "include_cors_header": include_cors_header,
            "requests": [],
        }
        return f"{self.base_url}/_case/{case_id}"

    def __enter__(self) -> _SmokeStubServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _head_sha(*, short: bool = False) -> str:
    args = ["git", "rev-parse", *(["--short=7"] if short else []), "HEAD"]
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def _healthy_payload(sha: str) -> dict[str, Any]:
    return {
        "status": "healthy",
        "git_sha": sha,
        "checks": {
            "database": {"ok": True, "detail": "ok"},
            "object_storage": {"ok": True, "detail": "ok"},
            "llm": {"ok": True, "detail": "ok"},
            "market_data": {"ok": True, "detail": "ok"},
        },
    }


async def test_runtime_surface_smoke_dependencies_cors_routes_and_failure_gates() -> (
    None
):
    sha = _head_sha()

    no_md = _healthy_payload(sha)
    del no_md["checks"]["market_data"]
    bad_dep = _healthy_payload(sha)
    bad_dep["checks"]["llm"] = {"ok": False, "detail": "failed"}
    missing_db = _healthy_payload(sha)
    del missing_db["checks"]["database"]
    degraded_200 = _healthy_payload(sha)
    degraded_200["status"] = "degraded"
    degraded_200["checks"]["database"] = {"ok": False, "detail": "failed"}

    with _SmokeStubServer(_healthy_payload(sha)) as srv:
        prod_url = srv.add_case("prod", _healthy_payload(sha))
        stg_url = srv.add_case("stg", _healthy_payload(sha))
        no_md_url = srv.add_case("no_md", no_md)
        bad_dep_url = srv.add_case("bad_dep", bad_dep)
        missing_db_url = srv.add_case("missing_db", missing_db)
        degraded_url = srv.add_case("degraded_200", degraded_200)
        unprotected_url = srv.add_case(
            "unprotected", _healthy_payload(sha), statements_status=200
        )
        no_cors_url = srv.add_case(
            "no_cors", _healthy_payload(sha), include_cors_header=False
        )

        async with httpx.AsyncClient(timeout=10.0) as client:
            await verify_health_dependencies_and_cors(
                client, prod_url, environment="production"
            )
            await verify_routes_and_auth_contract(
                client, prod_url, environment="production"
            )
            assert not any(
                method == "POST" for method, _ in srv.cases["prod"]["requests"]
            )
            visited_gets = {
                path
                for method, path in srv.cases["prod"]["requests"]
                if method == "GET"
            }
            assert set(SURFACE_SSR_ROUTES) <= visited_gets

            await verify_health_dependencies_and_cors(
                client, stg_url, environment="staging"
            )
            await verify_routes_and_auth_contract(
                client, stg_url, environment="staging"
            )
            assert ("POST", "/api/auth/login") in srv.cases["stg"]["requests"]

            with pytest.raises(AssertionError, match="market_data"):
                await verify_health_dependencies_and_cors(
                    client, no_md_url, environment="staging"
                )
            with pytest.raises(AssertionError, match="llm"):
                await verify_health_dependencies_and_cors(
                    client, bad_dep_url, environment="production"
                )
            with pytest.raises(AssertionError, match="database"):
                await verify_health_dependencies_and_cors(
                    client, missing_db_url, environment="production"
                )
            with pytest.raises(AssertionError, match="degraded"):
                await verify_health_dependencies_and_cors(
                    client, degraded_url, environment="production"
                )
            with pytest.raises(AssertionError, match="Access-Control-Allow-Origin"):
                await verify_health_dependencies_and_cors(
                    client, no_cors_url, environment="production"
                )
            with pytest.raises(AssertionError, match="/api/statements"):
                await verify_routes_and_auth_contract(
                    client, unprotected_url, environment="production"
                )


def test_reap_orphaned_test_databases_and_lease_lifecycle(
    monkeypatch, tmp_path: Path
) -> None:
    ti = rtd

    monkeypatch.setattr(
        rtd,
        "list_test_databases",
        lambda **_kw: [
            "finance_report_test_preflight_111_gw0",
            "finance_report_test_preflight_222_gw0",
            "finance_report_test_mutation_333",
            "finance_report_test_planner_seq_abcd1234",
            "finance_report_test_busy_ns",
            "finance_report_test_active_ns",
        ],
    )
    monkeypatch.setattr(
        rtd, "list_active_databases", lambda **_kw: {"finance_report_test_busy_ns"}
    )
    monkeypatch.setattr(rtd, "load_active_namespaces", lambda: ["active_ns"])
    monkeypatch.setattr(
        rtd.os,
        "kill",
        lambda pid, _sig: (
            None if pid == 111 else (_ for _ in ()).throw(ProcessLookupError())
        ),
    )
    dropped: list[str] = []
    monkeypatch.setattr(
        rtd, "drop_database", lambda db_name, **_kw: dropped.append(db_name) or True
    )
    reaped, total = rtd.reap_orphaned_test_databases()
    assert (total, reaped) == (6, 3)
    assert dropped == [
        "finance_report_test_preflight_222_gw0",
        "finance_report_test_mutation_333",
        "finance_report_test_planner_seq_abcd1234",
    ]

    sqls: list[str] = []
    monkeypatch.undo()

    def _fake_drop_psql(sql: str, **_kw):
        sqls.append(sql)
        return SimpleNamespace(returncode=0, stdout="DROP DATABASE\n")

    monkeypatch.setattr(rtd, "_run_psql", _fake_drop_psql)
    assert rtd.drop_database("postgres") is False
    assert rtd.drop_database("finance_report_test_bad;DROP") is False
    assert rtd.drop_database("finance_report_test_preflight_999") is True
    assert sqls == [
        'DROP DATABASE IF EXISTS "finance_report_test_preflight_999" WITH (FORCE);'
    ]

    lease_file = tmp_path / "active_namespaces.json"
    live_pid = os.getpid()
    ti.register_namespace("dead_ns", lease_file, tmp_path, pid=999_999_999)
    ti.register_namespace("live_ns", lease_file, tmp_path, pid=live_pid)
    assert rtd.load_active_namespaces(lease_file) == ["live_ns"]
    ti.unregister_namespace("live_ns", lease_file, tmp_path, pid=live_pid)
    assert rtd.load_active_namespaces(lease_file) == []

    wt_backend = tmp_path / "wt_active" / "apps" / "backend"
    wt_backend.mkdir(parents=True)
    wt_hash = hashlib.sha256(str(wt_backend.resolve()).encode()).hexdigest()[:8]
    active_wt_db = f"finance_report_test_feat_open_{wt_hash}"
    gone_wt_db = "finance_report_test_feat_merged_deadbeef"
    dead_ephem_db = "finance_report_test_preflight_999999999"

    monkeypatch.setattr(
        rtd,
        "list_test_databases",
        lambda **_kw: [active_wt_db, gone_wt_db, dead_ephem_db],
    )
    monkeypatch.setattr(rtd, "list_active_databases", lambda **_kw: set())
    monkeypatch.setattr(rtd, "load_active_namespaces", lambda: [])
    monkeypatch.setattr(rtd, "active_worktree_db_names", lambda _r=None: {active_wt_db})
    monkeypatch.setattr(rtd, "is_live_ephemeral_pid", lambda _ns: False)
    ephem_dropped: list[str] = []
    monkeypatch.setattr(
        rtd, "drop_database", lambda db, **_kw: ephem_dropped.append(db) or True
    )
    reaped_all, total_wt = rtd.reap_orphaned_test_databases()
    assert (total_wt, reaped_all) == (3, 2)
    assert ephem_dropped == [gone_wt_db, dead_ephem_db]
    monkeypatch.undo()

    assert ti.is_droppable_test_db("finance_report_test")
    assert ti.is_droppable_test_db("finance_report_test_gw3")
    assert ti.is_droppable_test_db(ti.get_test_db_name("feat_x_1a2b3c4d"))
    for name in ("finance_report", "postgres", "finance_report_gw0", "", None):
        assert not ti.is_droppable_test_db(name), name

    conftest_lines = (
        (ROOT / "apps/backend/tests/conftest.py")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    drop_calls = [
        line for line in conftest_lines if "await _drop_test_database(" in line
    ]
    assert len(drop_calls) == 1
    assert (
        "is_droppable_test_db(db_name)"
        in conftest_lines[conftest_lines.index(drop_calls[0]) - 1]
    )

    assert ti.sanitize_namespace("release/v1.2.3") == "release_v1_2_3"
    dotted_wt = tmp_path / "wt_dotted"
    (dotted_wt / "apps" / "backend").mkdir(parents=True)
    dotted_hash = hashlib.sha256(str(dotted_wt.resolve()).encode()).hexdigest()[:8]
    expected_wt_db = ti.get_test_db_name(f"release_v1_2_3_{dotted_hash}")
    fake_git = SimpleNamespace(
        returncode=0,
        stdout=f"worktree {dotted_wt}\nbranch refs/heads/release/v1.2.3\n\n",
    )
    monkeypatch.setattr(ti.subprocess, "run", lambda *_a, **_kw: fake_git)
    monkeypatch.setattr(Path, "exists", lambda _self: True)
    assert expected_wt_db in ti.active_worktree_db_names(tmp_path)
    monkeypatch.undo()

    # Concurrent register_namespace calls under fcntl.flock must preserve every live PID lease.
    concurrent_lease_file = tmp_path / "concurrent_active_namespaces.json"
    barrier = threading.Barrier(6)
    errors: list[BaseException] = []

    def _register_worker(idx: int) -> None:
        try:
            barrier.wait(timeout=5)
            ti.register_namespace(
                f"ns_{idx}", concurrent_lease_file, tmp_path, pid=live_pid
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    workers = [threading.Thread(target=_register_worker, args=(i,)) for i in range(6)]
    for t in workers:
        t.start()
    for t in workers:
        t.join(timeout=10)
    assert errors == []
    assert ti.load_active_namespaces(concurrent_lease_file) == [
        f"ns_{i}" for i in range(6)
    ]

    # Legacy duplicate isolation modules and dead 0-caller exports must remain deleted.
    assert not (ROOT / "apps/backend/tests/_support/db_isolation.py").exists()
    assert not (ROOT / "common/testing/reap_test_dbs.py").exists()
    for dead_symbol in ("get_s3_bucket", "get_env_suffix", "save_active_namespaces"):
        assert not hasattr(ti, dead_symbol), dead_symbol


def test_version_check_pin_matches_tag_or_short_sha(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert_pinned_deployment(
        {"git_sha": "v0.2.92", "version": "v0.2.92"},
        "v0.2.92",
        VERSION_CHECK_COMMIT,
    )
    assert_pinned_deployment(
        {"git_sha": VERSION_CHECK_COMMIT[:7], "version": VERSION_CHECK_COMMIT[:7]},
        "v0.2.92",
        VERSION_CHECK_COMMIT,
    )
    for served in ("v0.2.91", "0000000"):
        with pytest.raises(
            AssertionError, match="does not match pinned target v0.2.92"
        ):
            assert_pinned_deployment(
                {"git_sha": served, "version": served},
                "v0.2.92",
                VERSION_CHECK_COMMIT,
            )

    monkeypatch.delenv("APP_VERSION_REF", raising=False)
    monkeypatch.setenv("EXPECTED_SHA", "abc1234")
    assert expected_version_from_env() is None
    monkeypatch.setenv("APP_VERSION_REF", "v0.2.94")
    assert expected_version_from_env() == "v0.2.94"


def test_verify_session_target_prefix_sha_and_rejects_unknown_or_unhealthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from io import BytesIO
    from tests.e2e import _journey_helpers as jh

    class _Resp(BytesIO):
        headers: dict[str, str] = {}

        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    session = SimpleNamespace(
        config=SimpleNamespace(
            pluginmanager=SimpleNamespace(get_plugin=lambda _n: None)
        )
    )
    monkeypatch.setattr(jh, "report_path_quality", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        jh,
        "resolve_expected_commit",
        lambda ref: "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
    )
    monkeypatch.setattr(
        jh.urllib.request,
        "urlopen",
        lambda *_a, **_kw: _Resp(b'{"status": "healthy", "git_sha": "a1b2c3d"}'),
    )
    jh.verify_session_target(
        session, app_url="https://report-staging.example", expected_sha="v0.3.51"
    )

    from _pytest.outcomes import Exit as PytestExit

    for bad_body in (
        b'{"status": "unhealthy", "git_sha": "a1b2c3d"}',
        b'{"status": "healthy", "git_sha": "unknown"}',
        b'{"status": "healthy", "git_sha": ""}',
    ):
        monkeypatch.setattr(
            jh.urllib.request,
            "urlopen",
            lambda *_a, _b=bad_body, **_kw: _Resp(_b),
        )
        with pytest.raises(PytestExit) as exc_info:
            jh.verify_session_target(
                session,
                app_url="https://report-staging.example",
                expected_sha="v0.3.51",
            )
        assert exc_info.value.returncode == 1


def test_ai_off_settings_cover_every_ai_flag_of_the_backend() -> None:
    """A new AI flag must also be off for deterministic E2E users (finance_report#3454)."""
    from dataclasses import fields

    from src.extraction.base.ai_settings import AiSettingsDefaults
    from tests.benchmarks.run_financial_scenario_benchmark import AI_OFF_SETTINGS

    assert set(AI_OFF_SETTINGS) == {f.name for f in fields(AiSettingsDefaults)}
    assert set(AI_OFF_SETTINGS.values()) == {False}


def test_e2e_and_benchmark_generated_emails_are_reclaimable_by_account_purge() -> None:
    """Every generated E2E and benchmark email must match DEFAULT_TEST_EMAIL_PATTERN or PERSISTENT_TEST_EMAILS."""
    import re

    backend_dir = str(ROOT / "apps" / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    from src.identity.extension.account_purge import (  # noqa: E402
        DEFAULT_TEST_EMAIL_PATTERN,
        PERSISTENT_TEST_EMAILS,
    )

    purge_re = re.compile(DEFAULT_TEST_EMAIL_PATTERN)
    candidate_emails: list[tuple[str, str]] = []

    for root_dir in (ROOT / "tests" / "e2e", ROOT / "tests" / "benchmarks"):
        for path in sorted(root_dir.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(ROOT).as_posix()
            for m in re.finditer(r'register_e2e_user\([^,]+,\s*"([^"]+)"', text):
                candidate_emails.append(
                    (rel, f"{m.group(1)}-deadbeef@test.example.com")
                )
            for m in re.finditer(r'create_ephemeral_client\(\s*"([^"]+)"\s*\)', text):
                candidate_emails.append(
                    (rel, f"{m.group(1)}_deadbeef@test.example.com")
                )
            for m in re.finditer(
                r'f["\']([^"\']*?@[A-Za-z0-9.-]+\.[A-Za-z]{2,})["\']', text
            ):
                raw = m.group(1)
                if raw.startswith("{prefix}"):
                    continue
                sample = re.sub(r"\{[^}]+\}", "deadbeef", raw)
                candidate_emails.append((rel, sample))

    assert len(candidate_emails) >= 10, candidate_emails
    unreclaimable = [
        (rel, email)
        for rel, email in candidate_emails
        if email not in PERSISTENT_TEST_EMAILS and not purge_re.match(email)
    ]
    assert unreclaimable == [], (
        f"Generated test emails will not be reclaimed by account_purge.py: {unreclaimable}"
    )


def test_e2e_server_error_trap_captures_5xx_with_request_id() -> None:
    from tests.e2e.e2e_rate_limit import (
        RateLimitHit,
        fail_report_for_rate_limits,
        record_rate_limit_response,
    )

    hits: list[RateLimitHit] = []
    record_rate_limit_response(
        SimpleNamespace(
            status=200,
            url="https://example.test/api/statements",
            request=SimpleNamespace(method="get"),
            headers={},
        ),
        hits,
    )
    record_rate_limit_response(
        SimpleNamespace(
            status=503,
            url="https://example.test/api/chat/suggestions?include_structured=true",
            request=SimpleNamespace(method="get"),
            headers={"x-request-id": "rid-503-abc"},
        ),
        hits,
    )
    assert hits == [
        RateLimitHit(
            method="GET",
            path="/api/chat/suggestions",
            status=503,
            request_id="rid-503-abc",
        )
    ]
    report = SimpleNamespace(outcome="passed", longrepr=None)
    assert fail_report_for_rate_limits(report, hits) is True
    assert report.outcome == "failed"
    assert "E2E_SERVER_ERROR" in str(report.longrepr)
    assert "HTTP 503 GET /api/chat/suggestions (x-request-id=rid-503-abc)" in str(
        report.longrepr
    )


def test_resolve_test_env_maps_infra2_environment_and_prod_readonly_gate() -> None:
    """#3439: resolve_test_env maps ENVIRONMENT=prod|production to production and
    prod_readonly_smoke fails closed without optional_env bypass."""
    from infra2_sdk.delivery import RuntimeHooksManifest

    from tests.e2e.conftest import discover_readonly_main_routes, resolve_test_env

    assert resolve_test_env(test_env="", environment="prod") == "production"
    assert resolve_test_env(test_env="", environment="") == "staging"
    assert resolve_test_env(test_env="custom", environment="prod") == "custom"
    # Verify fallback to ENVIRONMENT when TEST_ENV is unset.
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("TEST_ENV", raising=False)
        mp.setenv("ENVIRONMENT", "prod")
        assert resolve_test_env() == "production"
        mp.setenv("ENVIRONMENT", "production")
        assert resolve_test_env() == "production"
        mp.delenv("ENVIRONMENT", raising=False)
        assert resolve_test_env() == "staging"

    routes = discover_readonly_main_routes()
    assert len(routes) >= 8
    assert "/" in routes and "/reports" in routes and "/reconciliation" in routes
    assert "/statements" not in routes

    hooks = RuntimeHooksManifest.from_file(ROOT / "runtime-hooks.manifest.json")
    smoke = next(row for row in hooks.checks if row.id == "prod_readonly_smoke")
    assert smoke.writes is False
    assert "STRICT_E2E_GATES=1" in smoke.argv
    assert list(smoke.required_env) == ["PROD_SMOKE_EMAIL", "PROD_SMOKE_PASSWORD"]
    assert list(smoke.optional_env) == []


def test_critical_skip_gate_fails_closed_on_any_skipped_e2e() -> None:
    from tests.e2e.critical_skip_gate import (
        critical_skip_failure_message,
        should_convert_skip_to_failure,
    )

    for when in ("setup", "call", "teardown"):
        assert (
            should_convert_skip_to_failure(
                strict_gates_enabled=True, skipped=True, when=when
            )
            is True
        )
    assert (
        should_convert_skip_to_failure(
            strict_gates_enabled=False, skipped=True, when="call"
        )
        is False
    )
    assert (
        should_convert_skip_to_failure(
            strict_gates_enabled=True, skipped=False, when="call"
        )
        is False
    )
    assert "tests/e2e/test_foo.py::test_bar" in critical_skip_failure_message(
        "tests/e2e/test_foo.py::test_bar"
    )
