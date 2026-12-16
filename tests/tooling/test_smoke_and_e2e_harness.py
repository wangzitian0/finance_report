"""Smoke script, test DB reaper, E2E auto-accept poller, version check pin, PDF oracle, and FX seeding."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shlex
import subprocess
import sys
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import httpx
import pytest
from _pytest.outcomes import Failed
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[2]
_BACKEND_DIR = str(ROOT / "apps/backend")
for _p in (str(ROOT), _BACKEND_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from common.testing import db_isolation as rtd  # noqa: E402
from src.identity.base.types.auth import LoginRequest  # noqa: E402
from tests.benchmarks import pdf_corpus_oracle as oracle_mod  # noqa: E402
from tests.e2e import pdf_fixture_paths  # noqa: E402
from tests.e2e.auto_accept_poll import wait_for_auto_approved_statement  # noqa: E402
from tests.e2e.deployment_pin import assert_pinned_deployment, expected_version_from_env  # noqa: E402

SMOKE_SCRIPT = ROOT / "common/runtime/shell/smoke_test.sh"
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


def _run_smoke(
    base_url: str, *args: str, env_overrides: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"APP_VERSION_REF", "ENVIRONMENT", "MIN_CHECKS"}
    }
    env = {
        **clean_env,
        "SMOKE_READY_ATTEMPTS": "2",
        "SMOKE_READY_SLEEP_SECONDS": "0",
        **(env_overrides or {}),
    }
    return subprocess.run(
        ["bash", str(SMOKE_SCRIPT), base_url, *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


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


def test_smoke_script_modes_dependencies_sha_and_failure_gates() -> None:
    import concurrent.futures

    sha = _head_sha()
    short7 = _head_sha(short=True)

    no_md = _healthy_payload(sha)
    del no_md["checks"]["market_data"]
    bad_dep = _healthy_payload(sha)
    bad_dep["checks"]["llm"] = {"ok": False, "detail": "failed"}
    degraded_200 = _healthy_payload(sha)
    degraded_200["status"] = "degraded"
    degraded_200["checks"]["database"] = {"ok": False, "detail": "failed"}

    with _SmokeStubServer(_healthy_payload(sha)) as srv:
        specs = {
            "prod": (
                srv.add_case("prod", _healthy_payload(sha)),
                ("prod",),
                {"ENVIRONMENT": "production", "APP_VERSION_REF": sha},
            ),
            "stg": (
                srv.add_case("stg", _healthy_payload(sha)),
                (),
                {"ENVIRONMENT": "staging", "APP_VERSION_REF": sha},
            ),
            "no_md": (
                srv.add_case("no_md", no_md),
                (),
                {"ENVIRONMENT": "staging", "APP_VERSION_REF": sha},
            ),
            "bad_dep": (
                srv.add_case("bad_dep", bad_dep),
                ("prod",),
                {"ENVIRONMENT": "production", "APP_VERSION_REF": sha},
            ),
            "degraded_200": (
                srv.add_case("degraded_200", degraded_200),
                ("prod",),
                {"ENVIRONMENT": "production", "APP_VERSION_REF": sha},
            ),
            "mismatch": (
                srv.add_case("mismatch", _healthy_payload("0000000")),
                ("prod",),
                {"ENVIRONMENT": "production", "APP_VERSION_REF": sha},
            ),
            "invalid_mode": (
                "http://127.0.0.1:9",
                ("invalid-mode",),
                {"ENVIRONMENT": "development"},
            ),
            "local_dev": (
                srv.add_case("local_dev", _healthy_payload(sha)) + "/",
                (),
                {"ENVIRONMENT": "local_dev"},
            ),
            "mixed_case": (
                srv.add_case("mixed_case", _healthy_payload(sha)) + "/",
                ("PREVIEW",),
                {"ENVIRONMENT": "Preview", "APP_VERSION_REF": sha},
            ),
            "dev_mode": (
                srv.add_case("dev_mode", _healthy_payload(sha)),
                ("dev",),
                {"ENVIRONMENT": "development"},
            ),
            "unknown_env": ("http://127.0.0.1:9", (), {"ENVIRONMENT": "mystery-env"}),
            "short_ok": (
                srv.add_case("short_ok", _healthy_payload(short7)),
                ("prod",),
                {"ENVIRONMENT": "production", "APP_VERSION_REF": "HEAD"},
            ),
            "short_bad": (
                srv.add_case("short_bad", _healthy_payload(sha[:6])),
                ("prod",),
                {"ENVIRONMENT": "production", "APP_VERSION_REF": "HEAD"},
            ),
            "unprotected": (
                srv.add_case(
                    "unprotected", _healthy_payload(sha), statements_status=200
                ),
                ("prod",),
                {"ENVIRONMENT": "production", "APP_VERSION_REF": sha},
            ),
            "no_cors": (
                srv.add_case(
                    "no_cors", _healthy_payload(sha), include_cors_header=False
                ),
                ("prod",),
                {"ENVIRONMENT": "production", "APP_VERSION_REF": sha},
            ),
            "low_checks": (
                srv.add_case("low_checks", _healthy_payload(sha)),
                ("prod",),
                {
                    "ENVIRONMENT": "production",
                    "APP_VERSION_REF": sha,
                    "MIN_CHECKS": "99",
                },
            ),
            "bad_min": (
                "http://127.0.0.1:9",
                ("prod",),
                {
                    "ENVIRONMENT": "production",
                    "APP_VERSION_REF": sha,
                    "MIN_CHECKS": "abc",
                },
            ),
        }
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futs = {
                name: pool.submit(_run_smoke, url, *args, env_overrides=env)
                for name, (url, args, env) in specs.items()
            }
            out = {name: fut.result() for name, fut in futs.items()}

        prod_reqs = srv.cases["prod"]["requests"]
        stg_reqs = srv.cases["stg"]["requests"]
        local_reqs = srv.cases["local_dev"]["requests"]

    assert out["prod"].returncode == 0, out["prod"].stdout + out["prod"].stderr
    assert not any(method == "POST" for method, _ in prod_reqs)
    assert any(path == "/api/health" for _, path in prod_reqs)
    assert out["stg"].returncode == 0, out["stg"].stdout + out["stg"].stderr
    assert ("POST", "/api/auth/login") in stg_reqs
    assert out["no_md"].returncode == 1 and "market_data" in out["no_md"].stdout
    assert out["bad_dep"].returncode == 1 and "llm" in out["bad_dep"].stdout
    assert out["degraded_200"].returncode == 1
    assert "Timed out waiting for healthy API Health" in out["degraded_200"].stdout
    assert (
        out["mismatch"].returncode == 1 and "git_sha mismatch" in out["mismatch"].stdout
    )
    assert (
        out["invalid_mode"].returncode == 2
        and "Invalid MODE" in out["invalid_mode"].stdout
    )
    assert (
        out["local_dev"].returncode == 0 and ("POST", "/api/auth/login") in local_reqs
    )
    assert out["mixed_case"].returncode == 0
    assert out["dev_mode"].returncode == 0
    assert (
        out["unknown_env"].returncode == 2
        and "Unknown ENVIRONMENT" in out["unknown_env"].stdout
    )
    assert out["short_ok"].returncode == 0
    assert (
        out["short_bad"].returncode == 1
        and "git_sha mismatch" in out["short_bad"].stdout
    )
    assert out["unprotected"].returncode == 1
    assert out["no_cors"].returncode == 1
    assert out["low_checks"].returncode == 1
    assert out["bad_min"].returncode == 2


@pytest.mark.parametrize("env_name", ["preview", "pr-3224", "staging", "production"])
def test_smoke_script_requires_app_version_ref_in_deployed_envs(env_name: str) -> None:
    res = _run_smoke("http://127.0.0.1:9", env_overrides={"ENVIRONMENT": env_name})
    assert res.returncode == 2 and "APP_VERSION_REF" in res.stdout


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

    queries: list[str] = []

    def _fake_ns_psql(sql: str, **_kw):
        queries.append(sql)
        if sql.startswith("SELECT datname"):
            return SimpleNamespace(
                returncode=0,
                stdout="finance_report_test_preflight_42\nfinance_report_test_preflight_42_gw0\n",
            )
        return SimpleNamespace(returncode=0, stdout="DROP DATABASE\n")

    monkeypatch.delenv("KEEP_TEST_DB", raising=False)
    monkeypatch.setattr(rtd, "_run_psql", _fake_ns_psql)
    assert rtd.drop_namespace_databases("preflight_42") == 2
    assert any(
        'DROP DATABASE IF EXISTS "finance_report_test_preflight_42" WITH (FORCE);' in q
        for q in queries
    )
    assert any(
        'DROP DATABASE IF EXISTS "finance_report_test_preflight_42_gw0" WITH (FORCE);'
        in q
        for q in queries
    )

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
    reaped_e, _ = rtd.reap_orphaned_test_databases(ephemeral_only=True)
    assert reaped_e == 1 and ephem_dropped == [dead_ephem_db]
    ephem_dropped.clear()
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


def test_no_db_marker_lazy_db_and_excludes_integration() -> None:
    import ast

    conftest_text = (ROOT / "apps/backend/tests/conftest.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(conftest_text)
    guarded_fns: dict[str, list[str]] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in {
            "db_engine",
            "patch_database_connection",
        }:
            guarded_fns[node.name] = [ast.unparse(stmt) for stmt in node.body[:2]]
    assert set(guarded_fns) == {"db_engine", "patch_database_connection"}
    for fn_name, first_stmts in guarded_fns.items():
        assert any(
            "get_closest_marker('no_db')" in s or 'get_closest_marker("no_db")' in s
            for s in first_stmts
        ), f"{fn_name} must short-circuit on no_db marker before touching DB fixtures"

    integration_dir = ROOT / "apps/backend/tests/integration"
    forbidden = [
        p.relative_to(ROOT).as_posix()
        for p in sorted(integration_dir.rglob("test_*.py"))
        if "mark.no_db" in p.read_text(encoding="utf-8")
    ]
    assert forbidden == [], (
        f"Integration tests must not carry pytest.mark.no_db: {forbidden}"
    )
    unit_no_db = [
        p
        for p in sorted((ROOT / "apps/backend/tests").rglob("test_*.py"))
        if not p.is_relative_to(integration_dir)
        and "mark.no_db" in p.read_text(encoding="utf-8")
    ]
    assert unit_no_db, (
        "Expected at least one non-integration test using pytest.mark.no_db"
    )


def _make_poll_client(steps: list[tuple[dict, list[dict]]]) -> httpx.AsyncClient:
    state = {"idx": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/statements/stmt-1":
            idx = min(state["idx"], len(steps) - 1)
            payload = steps[idx][0]
            if payload["status"] != "parsed":
                state["idx"] += 1
            return httpx.Response(200, json=payload)
        if request.url.path == "/api/statements/stmt-1/runs":
            idx = min(state["idx"], len(steps) - 1)
            runs = steps[idx][1]
            state["idx"] += 1
            return httpx.Response(200, json={"items": runs, "total": len(runs)})
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_e2e_auto_accept_poller_waits_and_fails_fast() -> None:
    steps = [
        ({"id": "stmt-1", "status": "parsing"}, []),
        (
            {"id": "stmt-1", "status": "parsed"},
            [{"kind": "classify", "state": "requested"}],
        ),
        (
            {"id": "stmt-1", "status": "parsed"},
            [{"kind": "classify", "state": "running"}],
        ),
        ({"id": "stmt-1", "status": "approved", "transactions": [{"id": "t1"}]}, []),
    ]

    async def _run() -> tuple[dict, list[dict]]:
        async with _make_poll_client(steps) as client:
            return await wait_for_auto_approved_statement(
                client,
                api_url=lambda p: f"http://test.local/api{p}",
                statement_id="stmt-1",
                timeout_ms=5000,
                poll_seconds=0.0,
                fetch_entries=lambda _st: asyncio.sleep(
                    0, result=(True, [{"id": "je-1"}])
                ),
            )

    stmt, entries = asyncio.run(_run())
    assert stmt["status"] == "approved" and entries == [{"id": "je-1"}]

    for runs, fragment in (
        (
            [{"kind": "classify", "state": "failed", "error_code": "classify_timeout"}],
            "classify_timeout",
        ),
        ([], "classify_run=None"),
    ):

        async def _fail_parsed(cur_runs=runs) -> None:
            async with _make_poll_client(
                [
                    (
                        {"id": "stmt-1", "status": "parsed", "confidence_score": 95},
                        cur_runs,
                    )
                ]
            ) as client:
                await wait_for_auto_approved_statement(
                    client,
                    api_url=lambda p: f"http://test.local/api{p}",
                    statement_id="stmt-1",
                    timeout_ms=5000,
                    poll_seconds=0.0,
                    fetch_entries=lambda _st: asyncio.sleep(0, result=(True, [])),
                )

        with pytest.raises(Failed, match=fragment):
            asyncio.run(_fail_parsed())

    async def _fail_rejected() -> None:
        async with _make_poll_client(
            [
                (
                    {
                        "id": "stmt-1",
                        "status": "rejected",
                        "validation_error": "bad balance",
                    },
                    [],
                )
            ]
        ) as client:
            await wait_for_auto_approved_statement(
                client,
                api_url=lambda p: f"http://test.local/api{p}",
                statement_id="stmt-1",
                timeout_ms=5000,
                poll_seconds=0.0,
                fetch_entries=lambda _st: asyncio.sleep(0, result=(True, [])),
            )

    with pytest.raises(Failed, match="status=rejected"):
        asyncio.run(_fail_rejected())

    for rel in (
        "tests/e2e/test_zero_click_statement_journey.py",
        "tests/e2e/test_stage1_routing_journey.py",
    ):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "wait_for_auto_approved_statement" in text
        assert "status in ('parsed'" not in text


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


def test_pytest_sessionstart_skips_verify_on_xdist_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.e2e import conftest as e2e_conftest

    calls: list[str] = []
    monkeypatch.setattr(e2e_conftest, "is_strict_or_ci", lambda: True)
    monkeypatch.setattr(e2e_conftest.TestConfig, "TEST_ENV", "staging")
    monkeypatch.setattr(
        e2e_conftest,
        "verify_session_target",
        lambda *_a, **_kw: calls.append("called"),
    )
    e2e_conftest.pytest_sessionstart(
        SimpleNamespace(config=SimpleNamespace(workerinput={"workerid": "gw0"}))
    )
    assert calls == []


def test_verify_session_target_retries_transient_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from io import BytesIO
    from tests.e2e import _journey_helpers as jh

    attempts = 0
    sleeps: list[float] = []

    class _Resp(BytesIO):
        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    def _fake_urlopen(*_a: object, **_kw: object) -> _Resp:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise TimeoutError("The read operation timed out")
        return _Resp(b'{"status": "healthy", "git_sha": "v0.3.14"}')

    monkeypatch.setattr(jh.urllib.request, "urlopen", _fake_urlopen)
    monkeypatch.setattr(jh, "report_path_quality", lambda *_a, **_kw: None)
    session = SimpleNamespace(
        config=SimpleNamespace(
            pluginmanager=SimpleNamespace(get_plugin=lambda _n: None)
        )
    )
    jh.verify_session_target(
        session,
        app_url="https://report-staging.example",
        expected_sha="v0.3.14",
        sleep_fn=sleeps.append,
    )
    assert attempts == 3
    assert sleeps == [1.0, 2.0]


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


def test_pdf_corpus_oracle_offline_non_short_circuit_and_concurrency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert oracle_mod.main(["--max-workers", "0"]) == 2
    assert oracle_mod.main(["--fixture", "does_not_exist"]) == 2
    assert oracle_mod.main(["--app-url", "  "]) == 2

    report_path = tmp_path / "pdf_corpus_oracle.json"
    summary_path = tmp_path / "pdf_corpus_oracle_summary.json"
    rc = oracle_mod.main(
        [
            "--fixture",
            "bsb_001_straits_capital",
            "--json-report",
            str(report_path),
            "--output-summary",
            str(summary_path),
        ]
    )
    assert rc == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert report["suite"] == "pdf_corpus_oracle" and report["mode"] == "offline"
    assert (
        report["summary"]["total"],
        report["summary"]["passed"],
        report["summary"]["failed"],
    ) == (1, 1, 0)
    assert summary["status"] == "PASS" and summary["failures_by_fixture"] == {}

    seen_specs: list[str] = []

    class _FakeClient:
        def __init__(self, **_kw: Any) -> None:
            self.headers: dict[str, str] = {}

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def post(self, path: str, *, json: dict[str, Any]) -> Any:
            if (
                path == "/api/auth/register"
                and "bsb_001_straits_capital" in json["display_name"]
            ):
                return SimpleNamespace(status_code=500, text="register boom")
            return SimpleNamespace(
                status_code=201, json=lambda: {"access_token": "tok"}
            )

    def _fake_verify(
        client: Any, spec: oracle_mod.CorpusStatementSpec, **_kw: Any
    ) -> dict[str, Any]:
        assert client.headers["Authorization"] == "Bearer tok"
        seen_specs.append(spec.fixture_id)
        return {
            "fixture_id": spec.fixture_id,
            "statement_id": "stmt-2",
            "delete_status": 204,
            "comparison": {"passed": True, "invariants": [], "failures": []},
        }

    with monkeypatch.context() as mp:
        mp.setattr(httpx, "Client", _FakeClient)
        mp.setattr(oracle_mod, "run_live_pdf_statement_verification", _fake_verify)
        live_report = tmp_path / "live_report.json"
        live_summary = tmp_path / "live_summary.json"
        live_rc = oracle_mod.main(
            [
                "--app-url",
                "http://127.0.0.1:8000",
                "--fixture",
                "bsb_001_straits_capital",
                "--fixture",
                "dbs_statement_fixture",
                "--max-workers",
                "1",
                "--json-report",
                str(live_report),
                "--output-summary",
                str(live_summary),
            ]
        )
    assert live_rc == 1 and seen_specs == ["dbs_statement_fixture"]
    live_rep_data = json.loads(live_report.read_text(encoding="utf-8"))
    live_sum_data = json.loads(live_summary.read_text(encoding="utf-8"))
    assert live_rep_data["results"][0]["status"] == "FAIL"
    assert live_rep_data["results"][1]["status"] == "PASS"
    assert live_sum_data["status"] == "FAIL"
    assert list(live_sum_data["failures_by_fixture"]) == ["bsb_001_straits_capital"]

    barrier = threading.Barrier(2, timeout=2.0)
    client_ids: dict[str, int] = {}
    auth_headers: dict[str, str] = {}

    class _ConcurrentClient:
        def __init__(self, **_kw: Any) -> None:
            self.headers: dict[str, str] = {}

        def __enter__(self) -> _ConcurrentClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def post(self, path: str, *, json: dict[str, Any]) -> Any:
            return SimpleNamespace(
                status_code=201,
                json=lambda: {"access_token": f"tok-{json['display_name']}"},
            )

    def _concurrent_verify(
        client: Any, spec: oracle_mod.CorpusStatementSpec, **_kw: Any
    ) -> dict[str, Any]:
        client_ids[spec.fixture_id] = id(client)
        auth_headers[spec.fixture_id] = client.headers["Authorization"]
        barrier.wait()
        return {
            "fixture_id": spec.fixture_id,
            "statement_id": f"stmt-{spec.fixture_id}",
            "delete_status": 204,
            "comparison": {"passed": True, "invariants": [], "failures": []},
        }

    with monkeypatch.context() as mp:
        mp.setattr(httpx, "Client", _ConcurrentClient)
        mp.setattr(
            oracle_mod, "run_live_pdf_statement_verification", _concurrent_verify
        )
        par_report = tmp_path / "parallel.json"
        par_rc = oracle_mod.main(
            [
                "--app-url",
                "http://127.0.0.1:8000",
                "--fixture",
                "dbs_statement_fixture",
                "--fixture",
                "bsb_001_straits_capital",
                "--max-workers",
                "2",
                "--json-report",
                str(par_report),
            ]
        )
    assert (
        par_rc == 0
        and len(set(client_ids.values())) == 2
        and len(set(auth_headers.values())) == 2
    )
    assert [
        r["fixture_id"]
        for r in json.loads(par_report.read_text(encoding="utf-8"))["results"]
    ] == [
        "bsb_001_straits_capital",
        "dbs_statement_fixture",
    ]

    manifest = oracle_mod.yaml.safe_load(
        (oracle_mod.REPO_ROOT / "runtime-hooks.manifest.json").read_text(
            encoding="utf-8"
        )
    )
    by_id = {c["id"]: c for c in manifest["checks"]}
    tokens = shlex.split(by_id["pdf_corpus_oracle"]["argv"][2].split("&&", 1)[1])
    assert tokens[:3] == ["python", "-m", "tests.benchmarks.pdf_corpus_oracle"]
    assert tokens[tokens.index("--json-report") + 1].endswith("pdf_corpus_oracle.json")
    assert tokens[tokens.index("--output-summary") + 1].endswith(
        "pdf_corpus_oracle_summary.json"
    )


def _load_seed_fx_rates():
    settings_stub = SimpleNamespace(database_url="postgresql+asyncpg://localhost/test")
    sqla_stub = MagicMock()
    src_config_stub = MagicMock()
    src_config_stub.settings = settings_stub
    fx_stub = MagicMock(side_effect=lambda **kwargs: SimpleNamespace(**kwargs))
    market_data_stub = MagicMock()
    market_data_stub.FxRate = fx_stub
    module_stubs: dict[str, object] = {
        "sqlalchemy": sqla_stub,
        "sqlalchemy.ext": sqla_stub,
        "sqlalchemy.ext.asyncio": sqla_stub,
        "src": MagicMock(),
        "src.config": src_config_stub,
        "src.models": MagicMock(),
        "src.pricing": MagicMock(),
        "src.pricing.orm": MagicMock(),
        "src.pricing.orm.market_data": market_data_stub,
    }
    sys.modules.pop("common.pricing.seed_fx_rates", None)
    with patch.dict(sys.modules, module_stubs):
        from common.pricing import seed_fx_rates

    seed_fx_rates.settings = settings_stub
    sys.modules["common.pricing.seed_fx_rates"] = seed_fx_rates
    return seed_fx_rates


async def test_seed_fx_rates_urls_seeding_and_cli(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_fx_rates = _load_seed_fx_rates()
    with patch.object(
        seed_fx_rates.settings, "database_url", "postgresql+asyncpg://localhost/test"
    ):
        assert (
            seed_fx_rates.get_database_url("local")
            == "postgresql+asyncpg://localhost/test"
        )

    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://staging-host/db")
    assert (
        seed_fx_rates.get_database_url("staging")
        == "postgresql+asyncpg://staging-host/db"
    )
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://prod-host/db")
    assert (
        seed_fx_rates.get_database_url("production")
        == "postgresql+asyncpg://prod-host/db"
    )
    monkeypatch.delenv("DATABASE_URL", raising=False)
    for env_name in ("staging", "production"):
        with pytest.raises(SystemExit) as exc:
            seed_fx_rates.get_database_url(env_name)
        assert exc.value.code == 1

    def _make_mock_session(existing_rates=None):
        mock_scalars = MagicMock()
        mock_scalars.all.return_value = existing_rates or []
        mock_result = MagicMock()
        mock_result.scalars.return_value = mock_scalars
        mock_session = AsyncMock()
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_session.commit = AsyncMock()
        mock_session.add = MagicMock()
        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_session)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_engine = MagicMock()
        mock_engine.dispose = AsyncMock()
        return mock_engine, MagicMock(return_value=mock_ctx), mock_session

    mock_engine, mock_sm, mock_session = _make_mock_session()
    with (
        patch.object(
            seed_fx_rates,
            "get_database_url",
            return_value="postgresql+asyncpg://localhost/test",
        ),
        patch(
            "common.pricing.seed_fx_rates.create_async_engine", return_value=mock_engine
        ),
        patch("common.pricing.seed_fx_rates.async_sessionmaker", return_value=mock_sm),
    ):
        await seed_fx_rates.seed_fx_rates("local")
    assert mock_session.add.call_count == 7
    mock_session.commit.assert_awaited_once()
    mock_engine.dispose.assert_awaited_once()
    out = capsys.readouterr().out
    assert (
        "USD/USD" in out
        and "Seeded 7 FX rates" in out
        and "Unrealized FX gain: 300 SGD" in out
    )

    mock_rate = MagicMock(
        base_currency="USD", quote_currency="SGD", rate=Decimal("1.28")
    )
    mock_engine2, mock_sm2, mock_session2 = _make_mock_session(
        existing_rates=[mock_rate]
    )
    monkeypatch.setattr("builtins.input", lambda _: "y")
    with (
        patch.object(
            seed_fx_rates,
            "get_database_url",
            return_value="postgresql+asyncpg://localhost/test",
        ),
        patch(
            "common.pricing.seed_fx_rates.create_async_engine",
            return_value=mock_engine2,
        ),
        patch("common.pricing.seed_fx_rates.async_sessionmaker", return_value=mock_sm2),
    ):
        await seed_fx_rates.seed_fx_rates("local")
    assert (
        mock_session2.execute.await_count == 2
        and "Deleted existing rates" in capsys.readouterr().out
    )

    mock_engine3, mock_sm3, mock_session3 = _make_mock_session(
        existing_rates=[mock_rate]
    )
    monkeypatch.setattr("builtins.input", lambda _: "n")
    with (
        patch.object(
            seed_fx_rates,
            "get_database_url",
            return_value="postgresql+asyncpg://localhost/test",
        ),
        patch(
            "common.pricing.seed_fx_rates.create_async_engine",
            return_value=mock_engine3,
        ),
        patch("common.pricing.seed_fx_rates.async_sessionmaker", return_value=mock_sm3),
    ):
        await seed_fx_rates.seed_fx_rates("local")
    mock_session3.commit.assert_not_awaited()
    assert "Aborted" in capsys.readouterr().out

    monkeypatch.setattr(
        "sys.argv", ["common.pricing.seed_fx_rates.py", "--env", "local"]
    )
    with (
        patch(
            "common.pricing.seed_fx_rates.seed_fx_rates",
            new=MagicMock(return_value=object()),
        ),
        patch("common.pricing.seed_fx_rates.asyncio.run"),
    ):
        seed_fx_rates.main()
    assert "Seeding FX rates for environment: local" in capsys.readouterr().out

    with (
        patch(
            "common.pricing.seed_fx_rates.seed_fx_rates",
            new=MagicMock(return_value=object()),
        ) as mock_seed,
        patch(
            "common.pricing.seed_fx_rates.asyncio.run",
            side_effect=RuntimeError("DB down"),
        ),
    ):
        assert seed_fx_rates.main() == 1
    mock_seed.assert_called_once_with("local")
    assert "Error seeding FX rates" in capsys.readouterr().out

    monkeypatch.setattr(
        "sys.argv", ["common.pricing.seed_fx_rates.py", "--env", "staging"]
    )
    with (
        patch(
            "common.pricing.seed_fx_rates.seed_fx_rates",
            new=MagicMock(return_value=object()),
        ) as mock_seed2,
        patch("common.pricing.seed_fx_rates.asyncio.run") as mock_run2,
    ):
        seed_fx_rates.main()
    mock_seed2.assert_called_once_with("staging")
    mock_run2.assert_called_once()


def test_pdf_fixture_generator_runs_module_from_repo_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Invoke the PDF fixture generator as a module from REPO_ROOT."""
    monkeypatch.setenv("STRICT_E2E_GATES", "1")
    monkeypatch.chdir(tmp_path)
    pdf_fixture_paths._run_generator("moomoo", "--output", str(tmp_path))
    pdfs = list((tmp_path / "moomoo").glob("test_moomoo_*.pdf"))
    assert len(pdfs) == 1
    assert pdfs[0].stat().st_size > 0


def test_e2e_browser_fixture_is_session_scoped() -> None:
    """E2E browser fixture reuses one Chromium process per session/worker."""
    import ast

    tree = ast.parse((ROOT / "tests/e2e/conftest.py").read_text(encoding="utf-8"))
    browser_fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "browser"
    )
    assert any(
        isinstance(dec, ast.Call)
        and isinstance(dec.func, ast.Attribute)
        and dec.func.attr == "fixture"
        and any(
            kw.arg == "scope"
            and isinstance(kw.value, ast.Constant)
            and kw.value.value == "session"
            for kw in dec.keywords
        )
        for dec in browser_fn.decorator_list
    )
    assert not (ROOT / "tests/e2e/pytest.ini").exists()
    root_ini = (ROOT / "pytest.ini").read_text(encoding="utf-8")
    assert "asyncio_mode = auto" in root_ini
    assert "asyncio_default_fixture_loop_scope = session" in root_ini
    assert "asyncio_default_test_loop_scope = session" in root_ini

    from common.testing import test_selection

    calls: list[list[str]] = []
    test_selection.run_pytest(
        ["tests/e2e/test_auth_flows.py"],
        "e2e",
        runner=lambda argv, **_kw: calls.append(argv) or SimpleNamespace(returncode=0),
    )
    assert "asyncio_default_fixture_loop_scope=session" in calls[-1]
    assert "asyncio_default_test_loop_scope=session" in calls[-1]


@pytest.mark.asyncio
async def test_ai_provider_connectivity_uses_direct_http_without_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AI provider probe registers and retires an ephemeral user via HTTP without Playwright."""
    from tests.e2e import test_ai_provider_connectivity as probe_mod
    from tests.e2e.conftest import TestConfig

    fake_state = SimpleNamespace(
        email="probe@example.com", password="pw", user_id="u-1", access_token="tok-1"
    )
    released: list[object] = []
    monkeypatch.setattr(
        probe_mod, "register_e2e_user", AsyncMock(return_value=fake_state)
    )

    def _fake_release(state: object) -> None:
        released.append(state)

    monkeypatch.setattr(probe_mod, "release_ephemeral_e2e_user", _fake_release)
    monkeypatch.setattr(probe_mod, "_sdk_large_model", lambda: "gpt-test")

    fake_resp = MagicMock(
        status_code=200,
        text=(
            'event: meta\ndata: {"model_name": "gpt-test"}\n\n'
            'event: delta\ndata: {"text": "Yes, I can answer finance questions."}\n\n'
        ),
        headers={"X-Advisor-Metadata": json.dumps({"model": "gpt-test"})},
    )
    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=fake_resp)

    with patch.object(probe_mod.httpx, "AsyncClient", return_value=mock_client):
        await probe_mod.test_staging_ai_provider_chat_connectivity(TestConfig())

    mock_client.post.assert_awaited_once()
    assert (
        mock_client.post.call_args.kwargs["headers"]["Authorization"] == "Bearer tok-1"
    )
    assert released == [fake_state]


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


@pytest.mark.asyncio
async def test_e2e_startup_probe_lazy_playwright_and_core_journey_ai_opt_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ast
    from io import BytesIO
    from tests.e2e import _journey_helpers as jh
    from tests.e2e import conftest as e2e_conftest
    from tests.e2e import path_quality

    # 1. path_quality takes 1 sample (not 6) and verify_session_target reuses cf-ray / /api/health.
    assert path_quality.SAMPLE_COUNT == 1
    seen_urls: list[str] = []

    class _HdrResp(BytesIO):
        def __init__(self, body: bytes, cf_ray: str | None) -> None:
            super().__init__(body)
            self.headers = {"cf-ray": cf_ray} if cf_ray is not None else {}

        def __enter__(self) -> _HdrResp:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    def _fake_urlopen(req: Any, **_kw: object) -> _HdrResp:
        url = req.full_url if hasattr(req, "full_url") else str(req)
        seen_urls.append(url)
        if url.endswith("/api/health"):
            return _HdrResp(b'{"status": "healthy", "git_sha": "v0.3.19"}', "abc-SIN")
        return _HdrResp(b'{"status": "alive"}', None)

    lines: list[str] = []
    session = SimpleNamespace(
        config=SimpleNamespace(
            pluginmanager=SimpleNamespace(
                get_plugin=lambda _n: SimpleNamespace(write_line=lines.append)
            )
        )
    )
    monkeypatch.setattr(jh.urllib.request, "urlopen", _fake_urlopen)
    jh.verify_session_target(
        session, app_url="https://report-staging.example", expected_sha="v0.3.19"
    )
    assert seen_urls == ["https://report-staging.example/api/health"]
    assert any("edge location SIN" in line for line in lines)

    seen_urls.clear()

    def _fake_urlopen_no_cf_ray(req: Any, **_kw: object) -> _HdrResp:
        url = req.full_url if hasattr(req, "full_url") else str(req)
        seen_urls.append(url)
        if url.endswith("/api/health"):
            return _HdrResp(b'{"status": "healthy", "git_sha": "v0.3.19"}', None)
        return _HdrResp(b'{"status": "alive"}', "xyz-LAX")

    monkeypatch.setattr(jh.urllib.request, "urlopen", _fake_urlopen_no_cf_ray)
    jh.verify_session_target(
        session, app_url="https://report-staging.example", expected_sha="v0.3.19"
    )
    assert seen_urls == [
        "https://report-staging.example/api/health",
        "https://report-staging.example/api/health",
    ]

    # 2. Neither conftest.py nor _journey_helpers.py nor brokerage canary imports playwright at top level.
    for rel in (
        "tests/e2e/conftest.py",
        "tests/e2e/_journey_helpers.py",
        "tests/e2e/test_brokerage_upload_to_portfolio_value.py",
    ):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        top_imports = [
            n
            for n in tree.body
            if isinstance(n, (ast.Import, ast.ImportFrom))
            and (
                (
                    isinstance(n, ast.ImportFrom)
                    and (n.module or "").startswith("playwright")
                )
                or (
                    isinstance(n, ast.Import)
                    and any(a.name.startswith("playwright") for a in n.names)
                )
            )
        ]
        assert top_imports == [], f"{rel} must lazy-import playwright: {top_imports}"

    # 3. register_e2e_user skips AI classification when disable_auto_accept=True unless disabled explicitly.
    patch_calls: list[dict[str, Any]] = []

    class _FakeClient:
        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *_a: object) -> bool:
            return False

        async def post(self, _url: str, *, json: dict[str, Any]) -> Any:
            _ = json
            return MagicMock(
                status_code=201,
                json=lambda: {"id": "user-1", "access_token": "tok-1"},
            )

        async def patch(
            self, _url: str, *, json: dict[str, Any], headers: dict[str, str]
        ) -> Any:
            _ = headers
            patch_calls.append(json)
            return MagicMock(status_code=200)

    monkeypatch.setattr(jh.httpx, "AsyncClient", lambda **_kw: _FakeClient())
    await jh.register_e2e_user(
        "https://app.example", "e2e-core", disable_auto_accept=True
    )
    await jh.register_e2e_user(
        "https://app.example",
        "e2e-llm",
        disable_auto_accept=True,
        disable_ai_classification=False,
    )
    await jh.register_e2e_user(
        "https://app.example", "e2e-default", disable_auto_accept=False
    )
    assert patch_calls == [
        {"auto_accept_ai_suggestions": False, "enable_ai_classification": False},
        {"auto_accept_ai_suggestions": False},
    ]

    # Verify authenticated_page_unique keeps AI enabled for @pytest.mark.llm and off for non-llm core journeys.
    recorded_reg: list[dict[str, Any]] = []

    async def _fake_reg(base_url: str, prefix: str, **kw: Any) -> Any:
        recorded_reg.append({"base_url": base_url, "prefix": prefix, **kw})
        return SimpleNamespace(user_id="u", email="e@example.com", access_token="t")

    monkeypatch.setattr(e2e_conftest, "register_e2e_user", _fake_reg)
    monkeypatch.setattr(
        e2e_conftest,
        "open_authenticated_page",
        AsyncMock(return_value=MagicMock(close=AsyncMock())),
    )
    monkeypatch.setattr(e2e_conftest, "_teardown_page", AsyncMock())

    for markers, expected in (
        ({}, {"disable_auto_accept": True, "disable_ai_classification": True}),
        ({"llm"}, {"disable_auto_accept": True, "disable_ai_classification": False}),
        (
            {"llm", "product_defaults"},
            {"disable_auto_accept": False, "disable_ai_classification": False},
        ),
    ):
        req = SimpleNamespace(
            node=SimpleNamespace(
                get_closest_marker=lambda name, m=markers: (
                    object() if name in m else None
                )
            )
        )
        gen = e2e_conftest.authenticated_page_unique.__wrapped__(MagicMock(), req)
        await anext(gen)
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
        assert (
            recorded_reg[-1]["disable_auto_accept"] is expected["disable_auto_accept"]
        )
        assert (
            recorded_reg[-1]["disable_ai_classification"]
            is expected["disable_ai_classification"]
        )

    # 4. tests/e2e/requirements.txt pins all declared dependencies.
    req_lines = [
        line.strip()
        for line in (ROOT / "tests/e2e/requirements.txt")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert req_lines and all("==" in line for line in req_lines), req_lines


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


@pytest.mark.asyncio
async def test_scheduled_audit_429_gate_records_and_fast_fails_heavy_llm_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP 429 in ai_provider_connectivity records sentinel and fast-fails heavy Z.AI checks."""
    from common.testing import provider_gate, test_selection
    from tests.benchmarks import run_financial_scenario_benchmark as scen_mod
    from tests.e2e import test_ai_provider_connectivity as probe_mod
    from tests.e2e.conftest import TestConfig

    artifacts_dir = tmp_path / "hooks"
    monkeypatch.setenv("HOOK_ARTIFACTS_DIR", str(artifacts_dir))

    fake_state = SimpleNamespace(
        email="probe@example.com", password="pw", user_id="u-1", access_token="tok-1"
    )
    monkeypatch.setattr(
        probe_mod, "register_e2e_user", AsyncMock(return_value=fake_state)
    )
    monkeypatch.setattr(probe_mod, "release_ephemeral_e2e_user", lambda _s: None)
    monkeypatch.setattr(probe_mod, "_sdk_large_model", lambda: "gpt-test")

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(
        return_value=MagicMock(
            status_code=429, text="provider_rate_limited", headers={}
        )
    )
    with patch.object(probe_mod.httpx, "AsyncClient", return_value=mock_client):
        with pytest.raises(AssertionError, match="429"):
            await probe_mod.test_staging_ai_provider_chat_connectivity(TestConfig())

    gate = provider_gate.read_provider_rate_limit()
    assert (
        gate is not None
        and gate["status_code"] == 429
        and gate["error_code"] == "provider_rate_limited"
    )

    # test_selection fast-fails LLM corpora (canary, audit_replay) with JUnit XML, but not core_journey.
    canary_junit = artifacts_dir / "staging_ai_ocr_canary.junit.xml"
    assert (
        test_selection.main(
            ["--stage", "staging_ai_ocr", "--corpus", "canary", "--run"],
            runner=lambda *_a, **_kw: (_ for _ in ()).throw(
                AssertionError("should fast-fail")
            ),
        )
        == 1
    )
    assert "provider_rate_limited" in canary_junit.read_text(encoding="utf-8")

    called_stages: list[list[str]] = []
    assert (
        test_selection.main(
            ["--stage", "staging_ai_ocr", "--corpus", "core_journey", "--run"],
            runner=lambda argv, **_kw: (
                called_stages.append(list(argv)),
                SimpleNamespace(returncode=0),
            )[1],
        )
        == 0
    )
    assert len(called_stages) == 1

    # pdf_corpus_oracle fast-fails without running any live fixture.
    oracle_report = tmp_path / "pdf_corpus_oracle.json"
    oracle_summary = tmp_path / "pdf_corpus_oracle_summary.json"
    monkeypatch.setattr(
        oracle_mod,
        "_execute_fixtures",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should fast-fail")),
    )
    assert (
        oracle_mod.main(
            [
                "--app-url",
                "http://127.0.0.1:8000",
                "--json-report",
                str(oracle_report),
                "--output-summary",
                str(oracle_summary),
            ]
        )
        == 1
    )
    oracle_sum = json.loads(oracle_summary.read_text(encoding="utf-8"))
    assert oracle_sum["status"] == "FAIL"
    assert oracle_sum["error_code_counts"] == {"provider_rate_limited": 1}
    assert "429" in oracle_sum["fail_fast_reason"]

    # run_financial_scenario_benchmark fast-fails without dispatching scenarios.
    scen_report = tmp_path / "scen.json"
    scen_summary = tmp_path / "scen_summary.json"
    monkeypatch.setattr(
        scen_mod,
        "_dispatch_cases",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should fast-fail")),
    )
    assert (
        scen_mod.main(
            [
                "--app-url",
                "http://127.0.0.1:8000",
                "--case",
                "1,2",
                "--json-report",
                str(scen_report),
                "--output-summary",
                str(scen_summary),
            ]
        )
        == 1
    )
    scen_sum = json.loads(scen_summary.read_text(encoding="utf-8"))
    assert scen_sum["status"] == "FAIL"
    assert scen_sum["error_code_counts"] == {"PROVIDER_RATE_LIMITED": 1}

    # A subsequent healthy ai_provider_connectivity run clears the sentinel.
    mock_client.post = AsyncMock(
        return_value=MagicMock(
            status_code=200,
            text='event: meta\ndata: {"model_name": "gpt-test"}\n\nevent: delta\ndata: {"text": "ok"}\n\n',
            headers={"X-Advisor-Metadata": json.dumps({"model": "gpt-test"})},
        )
    )
    with patch.object(probe_mod.httpx, "AsyncClient", return_value=mock_client):
        await probe_mod.test_staging_ai_provider_chat_connectivity(TestConfig())
    assert provider_gate.read_provider_rate_limit() is None


@pytest.mark.asyncio
async def test_deterministic_worker_smoke_exercises_s3_db_and_extract_run_without_llm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify deterministic_worker_smoke uploads CSV, reads S3 doc, and polls extract rerun."""
    from tests.e2e import test_deterministic_worker_smoke as worker_mod

    calls: list[tuple[str, str]] = []
    uploaded_bytes: list[bytes] = []
    runs_polls = 0

    class _FakeClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> Any:
            calls.append(("POST", url))
            if url.endswith("/api/statements"):
                _, content, _ = kwargs["files"]["file"]
                uploaded_bytes.append(content)
                return MagicMock(
                    status_code=202,
                    text='{"id": "stmt-worker-1"}',
                    json=lambda: {"id": "stmt-worker-1"},
                )
            if url.endswith("/api/statements/stmt-worker-1/runs"):
                assert kwargs["json"] == {"kind": "extract"}
                return MagicMock(
                    status_code=202,
                    text='{"id": "run-ext-2", "kind": "extract", "state": "requested"}',
                    json=lambda: {
                        "id": "run-ext-2",
                        "kind": "extract",
                        "state": "requested",
                    },
                )
            raise AssertionError(f"Unexpected POST {url}")

        async def get(self, url: str, **_kwargs: Any) -> Any:
            nonlocal runs_polls
            calls.append(("GET", url))
            if url.endswith("/api/statements/stmt-worker-1"):
                return MagicMock(
                    status_code=200, text="{}", json=lambda: {"status": "parsed"}
                )
            if url.endswith("/api/statements/stmt-worker-1/document"):
                return MagicMock(status_code=200, content=uploaded_bytes[0])
            if url.endswith("/api/statements/stmt-worker-1/runs"):
                runs_polls += 1
                if runs_polls == 1:
                    payload = {
                        "items": [
                            {
                                "id": "run-init-1",
                                "kind": "extract",
                                "state": "succeeded",
                            }
                        ]
                    }
                elif runs_polls == 2:
                    payload = {
                        "items": [
                            {"id": "run-ext-2", "kind": "extract", "state": "running"}
                        ]
                    }
                else:
                    payload = {
                        "items": [
                            {
                                "id": "run-ext-2",
                                "kind": "extract",
                                "state": "succeeded",
                                "error_code": None,
                            }
                        ]
                    }
                return MagicMock(status_code=200, text="{}", json=lambda p=payload: p)
            raise AssertionError(f"Unexpected GET {url}")

    monkeypatch.setattr(worker_mod.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(worker_mod.asyncio, "sleep", AsyncMock())
    await worker_mod.test_staging_deterministic_prefect_worker_smoke(
        {"Authorization": "Bearer tok-worker"}
    )
    assert any(method == "GET" and url.endswith("/document") for method, url in calls)
    assert any(method == "POST" and url.endswith("/runs") for method, url in calls)
    assert runs_polls == 3


def test_resolve_test_env_maps_infra2_environment_and_prod_readonly_gate() -> None:
    """#3439: resolve_test_env maps ENVIRONMENT=prod|production to production and
    prod_readonly_smoke fails closed without optional_env bypass."""
    from infra2_sdk.delivery import RuntimeHooksManifest

    from tests.e2e.conftest import resolve_test_env
    from tests.e2e.test_production_readonly_smoke import _discover_readonly_main_routes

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

    routes = _discover_readonly_main_routes()
    assert len(routes) >= 8
    assert "/" in routes and "/reports" in routes and "/reconciliation" in routes
    assert "/statements" not in routes

    hooks = RuntimeHooksManifest.from_file(ROOT / "runtime-hooks.manifest.json")
    smoke = next(row for row in hooks.checks if row.id == "prod_readonly_smoke")
    assert smoke.writes is False
    assert "STRICT_E2E_GATES=1" in smoke.argv
    assert list(smoke.required_env) == ["PROD_SMOKE_EMAIL", "PROD_SMOKE_PASSWORD"]
    assert list(smoke.optional_env) == []
