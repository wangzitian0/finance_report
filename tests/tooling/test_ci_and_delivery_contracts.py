"""CI job, preflight, migration risk and OpenAPI input contracts."""

from __future__ import annotations

from collections.abc import Sequence
import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path
from textwrap import dedent
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "apps" / "backend"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.meta.base.gate_util import (  # noqa: E402
    clear_source_caches,
    parse_ast_cached,
    read_text_cached,
)
from common.meta.extension import migration_risk  # noqa: E402
from common.testing import preflight  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from infra2_sdk.delivery import RuntimeHooksManifest  # noqa: E402
from common.testing import matrix, test_inventory, test_selection  # noqa: E402
from tests.tooling.hook_text import hook_text  # noqa: E402
from tests.e2e.deployment_pin import (  # noqa: E402
    assert_pinned_deployment,
    resolve_expected_commit,
)
from tests.e2e.document_type_cases import DOCUMENT_CASES  # noqa: E402
import ast  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402

CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
PYPROJECT = BACKEND / "pyproject.toml"


def _lint_steps() -> list[dict]:
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    return workflow["jobs"]["lint"]["steps"]


# ---------------------------------------------------------------------------
# Preflight gates
# ---------------------------------------------------------------------------


def test_testing_preflight_1_static_selection_and_watch_paths() -> None:
    """"""
    assert preflight.TIERS == ("static",)
    assert {c.name for c in preflight.CHECKS} == {
        "migration-risk",
        "backend-format",
        "env-manifests",
        "openapi-spec",
        "api-types",
        "api-reference",
        "toolchain-contract",
        "lockfile-registry",
        "runtime-hooks-manifest",
        "frontend-static",
    }
    assert all(c.tier == "static" for c in preflight.CHECKS)

    assert "toolchain-contract" in {
        c.name
        for c in preflight.select_checks([".github/workflows/ci.yml"], tier="static")
    }
    assert {c.name for c in preflight.select_checks(["apps/backend/src/main.py"])} == {
        "backend-format",
        "openapi-spec",
        "api-reference",
    }
    assert "migration-risk" in {
        c.name
        for c in preflight.select_checks(["apps/backend/migrations/versions/0099_x.py"])
    }
    assert {
        c.name for c in preflight.select_checks(["apps/backend/src/config.py"])
    } >= {
        "env-manifests",
        "backend-format",
    }
    assert {c.name for c in preflight.select_checks([".env.example"])} == {
        "env-manifests",
    }
    assert {
        c.name for c in preflight.select_checks(["apps/frontend/src/app/layout.tsx"])
    } == {
        "frontend-static",
    }
    assert preflight.select_checks(["AGENTS.md"]) == []
    assert {
        c.name for c in preflight.select_checks(["apps/backend/tests/unit/test_x.py"])
    } == {
        "backend-format",
    }
    assert {
        c.name for c in preflight.select_checks(["runtime-hooks.manifest.json"])
    } == {
        "env-manifests",
        "runtime-hooks-manifest",
    }
    assert "migration-risk" in {
        c.name
        for c in preflight.select_checks(["common/meta/data/migration-risk.yaml"])
    }
    assert "backend-format" in {
        c.name for c in preflight.select_checks(["apps/backend/pyproject.toml"])
    }
    assert "env-manifests" in {
        c.name
        for c in preflight.select_checks(["common/runtime/required-env.generated.json"])
    }
    assert "toolchain-contract" in {
        c.name for c in preflight.select_checks([".nvmrc", ".npmrc"])
    }
    assert "frontend-static" in {
        c.name
        for c in preflight.select_checks(
            [
                "apps/frontend/src/app/layout.tsx",
                "apps/frontend/next.config.mjs",
                "apps/frontend/.eslintrc.json",
            ]
        )
    }
    assert {"openapi-spec", "api-types"} <= {
        c.name for c in preflight.select_checks(["apps/frontend/openapi.json"])
    }
    assert "api-types" in {
        c.name for c in preflight.select_checks(["common/platform/check_api_types.py"])
    }
    assert len(
        preflight.select_checks(["common/testing/preflight.py"], tier="static")
    ) == len(preflight.CHECKS)
    assert preflight.select_checks(["Makefile"]) == []
    assert preflight.select_checks([]) == []

    changed = ["apps/backend/src/main.py", "apps/frontend/src/app/layout.tsx"]
    assert preflight.select_checks(changed, tier="static") == preflight.select_checks(
        changed, tier="full"
    )
    with pytest.raises(ValueError):
        preflight.select_checks(["common/x.py"], tier="bogus")

    optional_watch_paths = {".env", "package-lock.json"}
    assert [p for p in preflight.CI_DEFINITION_PATHS if not (ROOT / p).is_file()] == []
    missing = [
        f"{check.name}:{glob}"
        for check in preflight.CHECKS
        for glob in check.globs
        if "*" not in glob
        and "?" not in glob
        and not glob.endswith("/")
        and glob not in optional_watch_paths
        and not (ROOT / glob).exists()
    ]
    assert missing == [], f"Broken literal watch path(s) in preflight.CHECKS: {missing}"


def test_preflight_run_with_an_injected_runner_ignores_the_real_working_tree(
    monkeypatch,
):
    """Another test may write in the repository while a fake gate runs."""
    states = iter(range(100))
    monkeypatch.setattr(
        preflight,
        "_working_tree_snapshot",
        lambda _root: {"__porcelain__": str(next(states))},
    )
    assert (
        preflight.run(
            ["--changed", "apps/frontend/openapi.json"],
            runner=lambda _argv, _cwd: 0,
        )
        == 0
    )


def test_testing_preflight_2_openapi_spec_ci_and_route_coverage() -> None:
    """"""
    by_name = {c.name: c for c in preflight.CHECKS}
    assert by_name["openapi-spec"].globs == (
        *preflight.OPENAPI_INPUT_GLOBS,
        "apps/frontend/openapi.json",
        "common/platform/generate_openapi_spec.py",
    )
    assert by_name["backend-format"].cwd == "apps/backend"
    assert by_name["frontend-static"].cwd == "apps/frontend"
    assert by_name["frontend-static"].commands == (
        ("npm", "run", "lint"),
        ("npm", "run", "typecheck"),
    )
    api_types_cmds = [
        c.name
        for c in preflight.CHECKS
        if any("check_api_types" in " ".join(cmd) for cmd in c.commands)
    ]
    assert api_types_cmds == ["api-types"]

    ran_cmds: list[list[str]] = []
    assert (
        preflight.run(
            [
                "--changed",
                "apps/backend/src/main.py",
                "apps/frontend/src/app/layout.tsx",
            ],
            runner=lambda argv, _c: ran_cmds.append(list(argv)) or 0,
        )
        == 0
    )
    assert sum(1 for argv in ran_cmds if "check_api_types" in " ".join(argv)) == 0

    api_ran_cmds: list[list[str]] = []
    assert (
        preflight.run(
            ["--changed", "apps/frontend/openapi.json"],
            runner=lambda argv, _c: api_ran_cmds.append(list(argv)) or 0,
        )
        == 0
    )
    assert sum(1 for argv in api_ran_cmds if "check_api_types" in " ".join(argv)) == 1

    for check in preflight.CHECKS:
        for command in check.commands:
            if len(command) >= 3 and command[0] == preflight.PY and command[1] == "-m":
                mod = command[2]
                if mod.startswith(("common.", "tests.")):
                    rel_mod = f"{mod.replace('.', '/')}.py"
                    mod_path = ROOT / rel_mod
                    assert mod_path.exists(), f"{check.name}: missing {mod_path}"

    steps = _lint_steps()
    names = [step.get("name", "") for step in steps]
    matching = [
        i
        for i, step in enumerate(steps)
        if "common.testing.preflight" in step.get("run", "")
    ]
    assert len(matching) == 1
    lint_preflight_step = steps[matching[0]]
    lint_run = str(lint_preflight_step["run"])
    assert "--tier=static --all --ci" in lint_run
    assert "--base" not in lint_run and "--changed" not in lint_run
    assert names.index("Set up backend environment") < matching[0]
    assert names.index("Set up frontend environment") < matching[0]
    assert "if" not in lint_preflight_step and not lint_preflight_step.get(
        "continue-on-error"
    )

    referenced: set[str] = set()
    for workflow in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        referenced.update(
            re.findall(
                r"common\.testing\.preflight[^\n]*?--only[= ]([A-Za-z0-9_-]+)",
                workflow.read_text(encoding="utf-8"),
            )
        )
    assert referenced <= set(by_name), sorted(referenced - set(by_name))


def test_testing_toolchain_3_backend_format_and_precommit_parity() -> None:
    """"""
    backend_format = next(c for c in preflight.CHECKS if c.name == "backend-format")
    assert backend_format.commands == (
        (preflight.PY, "-m", "ruff", "check", "src", "tests"),
        (preflight.PY, "-m", "ruff", "format", "--check", "src", "tests"),
    )
    precommit = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    assert (
        "uv run --project apps/backend python -m common.testing.preflight --gate env-manifests"
        in precommit
    )
    assert "check_env_keys.py" not in precommit
    assert "cd apps/backend && uv run --frozen ruff check src tests" in precommit
    assert (
        "cd apps/backend && uv run --frozen ruff format src tests --check" in precommit
    )
    assert "ruff-pre-commit" not in precommit
    assert "validate_schemas.py" not in precommit
    assert "mirrors-mypy" not in precommit


def test_testing_preflight_3_run_list_cli_changed_files_and_only(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """"""
    seen_cwds: list[str] = []
    preflight.run_checks(
        [c for c in preflight.CHECKS if c.name == "backend-format"],
        runner=lambda _argv, cwd: seen_cwds.append(cwd) or 0,
        python="python3",
    )
    assert seen_cwds and all(c.endswith("apps/backend") for c in seen_cwds)

    mig = preflight.select_checks(["apps/backend/migrations/versions/0099_x.py"])
    assert all(
        r.ok
        for r in preflight.run_checks(mig, runner=lambda _a, _c: 0, python="python3")
    )
    assert all(
        not r.ok
        for r in preflight.run_checks(mig, runner=lambda _a, _c: 1, python="python3")
    )

    fail_fast_calls: list[list[str]] = []
    preflight.run_checks(
        [c for c in preflight.CHECKS if c.name == "backend-format"],
        runner=lambda argv, _c: fail_fast_calls.append(list(argv)) or 1,
        python="python3",
    )
    assert len(fail_fast_calls) == 1

    assert preflight.run(["--changed", "toolchain.toml"], runner=lambda _a, _c: 1) == 1
    assert preflight.run(["--changed", "toolchain.toml"], runner=lambda _a, _c: 0) == 0
    assert preflight.run(["--changed", "Makefile"], runner=lambda _a, _c: 1) == 0
    ran_list: list[list[str]] = []
    assert (
        preflight.run(
            ["--list", "--changed", "docs/project/sample-008.md"],
            runner=lambda argv, _c: ran_list.append(argv) or 0,
        )
        == 0
    )
    assert ran_list == []

    def _fake_git(args):
        if args[0] == "merge-base":
            return "base-sha\n"
        if args[0] == "ls-files":
            return "new_untracked.py\n"
        if args[-1] == "--cached":
            return "c.py\n"
        if args[-1] == "base-sha":
            return "a.py\nb.py\n"
        return "b.py\n"

    assert preflight.changed_files(git=_fake_git) == [
        "a.py",
        "b.py",
        "c.py",
        "new_untracked.py",
    ]
    assert (
        preflight.run(
            [],
            runner=lambda _a, _c: 0,
            git=lambda a: "toolchain.toml\n" if "diff" in a else "",
        )
        == 0
    )

    capsys.readouterr()
    assert preflight.run(["--list", "--changed"], runner=lambda _a, _c: 0) == 0
    inv_out = capsys.readouterr().out
    assert (
        "Registered preflight gate inventory" in inv_out
        and "frontend-static" in inv_out
    )

    assert (
        preflight.run(["--all", "--tier=static", "--list"], runner=lambda _a, _c: 0)
        == 0
    )
    assert "toolchain-contract" in capsys.readouterr().out

    def _collect(args: list[str], rc_of_runner: int = 0) -> tuple[int, list[list[str]]]:
        ran: list[list[str]] = []
        return preflight.run(
            args, runner=lambda argv, _c: ran.append(list(argv)) or rc_of_runner
        ), ran

    rc, ran = _collect(["--only", "openapi-spec"])
    assert (
        rc == 0 and "preflight: running 1 named gate(s)..." in capsys.readouterr().out
    )
    gate = next(c for c in preflight.CHECKS if c.name == "openapi-spec")
    assert ran == [
        preflight._resolve(cmd, python=preflight.sys.executable)
        for cmd in gate.commands
    ]

    fail_rc, fail_ran = _collect(["--only", "openapi-spec"], rc_of_runner=1)
    assert (
        fail_rc == 1
        and len(fail_ran) == 1
        and "[FAIL] openapi-spec" in capsys.readouterr().out
    )

    with pytest.raises(SystemExit) as bad_only:
        preflight.run(["--only", "openapi-specc"], runner=lambda _a, _c: 0)
    assert (
        bad_only.value.code == 2
        and "unknown gate name(s): openapi-specc" in capsys.readouterr().err
    )

    assert (
        preflight.run(
            ["--only", "openapi-spec"],
            runner=lambda _a, _c: 0,
            git=lambda a: (_ for _ in ()).throw(AssertionError(a)),
        )
        == 0
    )

    for extra in (["--all"], ["--changed", "Makefile"]):
        with pytest.raises(SystemExit) as exc:
            preflight.run(["--only", "openapi-spec", *extra], runner=lambda _a, _c: 0)
        assert exc.value.code == 2
        assert (
            "--only cannot combine with --all or --changed" in capsys.readouterr().err
        )

    picked = preflight.select_named_checks(["toolchain-contract", "openapi-spec"])
    assert [c.name for c in picked] == ["openapi-spec", "toolchain-contract"]
    with pytest.raises(ValueError, match="unknown gate name"):
        preflight.select_named_checks(["no-such-gate"])

    by_name = {c.name: c for c in preflight.CHECKS}
    assert (
        "runtime-hooks-manifest" in by_name
        and "runtime-hooks-manifest" in preflight._BUILTIN_GATES
    )
    with monkeypatch.context() as mp:
        mp.setitem(preflight._BUILTIN_GATES, "runtime-hooks-manifest", lambda _root: 0)
        assert preflight.run(["--gate", "runtime-hooks-manifest"]) == 0
    with pytest.raises(SystemExit) as bad_gate:
        preflight.run(["--gate", "no-such-gate"])
    assert bad_gate.value.code == 2


def test_preflight_ci_logging_quiet_timeout_and_child_env(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pass_check = preflight.Check(
        name="test-pass",
        tier="static",
        globs=("*.py",),
        commands=(("echo", "ok"),),
        why="pass",
    )
    res = preflight.run_checks([pass_check], runner=lambda _a, _c: 0, ci=True)
    assert len(res) == 1 and res[0].ok
    out = capsys.readouterr().out
    assert (
        "::group::Gate [static] test-pass" in out
        and "::endgroup::" in out
        and "::error::" not in out
    )

    fail_check = preflight.Check(
        name="test-fail",
        tier="static",
        globs=("*.py",),
        commands=(("echo", "fail"),),
        why="fail why",
    )
    fres = preflight.run_checks([fail_check], runner=lambda _a, _c: 1, ci=True)
    assert not fres[0].ok
    fout = capsys.readouterr().out
    assert "::error::Gate test-fail failed: fail why" in fout

    assert (
        preflight.run(
            ["--tier=static", "--quiet", "--changed", "toolchain.toml"],
            runner=lambda _a, _c: 0,
        )
        == 0
    )
    qout = capsys.readouterr().out
    assert (
        "preflight: all" in qout
        and "preflight: running" not in qout
        and "[ok]" not in qout
    )

    assert (
        preflight.run(
            ["--tier=static", "-q", "--changed", "toolchain.toml"],
            runner=lambda _a, _c: 1,
        )
        == 1
    )
    assert "FAIL" in capsys.readouterr().out

    with monkeypatch.context() as mp:
        mp.setattr(
            subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess(
                a[0], 0, stdout="clean\n", stderr=""
            ),
        )
        assert preflight._default_quiet_runner(["echo"], cwd="/tmp") == 0
        cap = capsys.readouterr()
        assert cap.out == "" and cap.err == ""

        mp.setattr(
            subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess(
                a[0], 1, stdout="err line\n", stderr="warn\n"
            ),
        )
        assert preflight._default_quiet_runner(["x"], cwd="/tmp") == 1
        cap2 = capsys.readouterr()
        assert "err line" in cap2.out and "warn" in cap2.err

        def _timeout(*args, **_kw):
            raise subprocess.TimeoutExpired(cmd=args[0], timeout=180)

        mp.setattr(subprocess, "run", _timeout)
        assert preflight._default_runner(["sleep", "9"], cwd="/tmp") == 124
        assert "timed out after 180s" in capsys.readouterr().out
        assert preflight._default_quiet_runner(["sleep", "9"], cwd="/tmp") == 124
        assert "timed out after 180s" in capsys.readouterr().out


def test_preflight_mutation_guard_pytest_changed_and_static_cache(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test"],
    ):
        subprocess.run(cmd, cwd=tmp_path, check=True, capture_output=True)
    tracked = tmp_path / "toolchain.toml"
    tracked.write_text('python = "3.12.12"\n', encoding="utf-8")
    subprocess.run(
        ["git", "add", "toolchain.toml"], cwd=tmp_path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "branch", "origin/main"], cwd=tmp_path, check=True, capture_output=True
    )

    # Mutation guard
    assert preflight._unquote_porcelain_path("plain.txt") == "plain.txt"
    assert preflight._unquote_porcelain_path('"dirty file.txt"') == "dirty file.txt"
    spaced = tmp_path / "dirty file.txt"
    spaced.write_text("v1\n", encoding="utf-8")
    mutating = preflight.Check(
        name="mut-gate",
        globs=("*.txt",),
        commands=(("touch", "dirty file.txt"),),
        why="guard",
    )
    res = preflight.run_checks(
        [mutating],
        runner=lambda _a, cwd: (Path(cwd) / "dirty file.txt").write_text(
            "v2\n", encoding="utf-8"
        )
        and 0
        or 0,
        repo_root=tmp_path,
    )
    assert not res[0].ok and "mutated the working tree" in capsys.readouterr().err
    spaced.unlink()

    # Static cache stamp hits and invalidations
    tracked.write_text('python = "3.12.13"\n', encoding="utf-8")

    def _repo_git(args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, capture_output=True, text=True, check=False
        ).stdout

    stamp = tmp_path / ".git" / "preflight-static.stamp"
    calls: list[list[str]] = []
    assert (
        preflight.run(
            ["--tier=static"],
            runner=lambda a, _c: calls.append(list(a)) or 0,
            git=_repo_git,
            repo_root=tmp_path,
            cache_file=stamp,
        )
        == 0
    )
    expected_n = len(preflight.select_checks(["toolchain.toml"]))
    assert len(calls) == expected_n and stamp.is_file()
    capsys.readouterr()
    assert (
        preflight.run(
            ["--tier=static"],
            runner=lambda a, _c: calls.append(list(a)) or 0,
            git=_repo_git,
            repo_root=tmp_path,
            cache_file=stamp,
        )
        == 0
    )
    assert len(calls) == expected_n and "static cache hit" in capsys.readouterr().out
    assert (
        preflight.run(
            ["--tier=static", "--ci"],
            runner=lambda a, _c: calls.append(list(a)) or 0,
            git=_repo_git,
            repo_root=tmp_path,
            cache_file=stamp,
        )
        == 0
    )
    assert len(calls) == expected_n * 2
    tracked.write_text('python = "3.12.14"\n', encoding="utf-8")
    assert (
        preflight.run(
            ["--tier=static"],
            runner=lambda a, _c: calls.append(list(a)) or 0,
            git=_repo_git,
            repo_root=tmp_path,
            cache_file=stamp,
        )
        == 0
    )
    assert len(calls) == expected_n * 3

    # Diff-scoped pytest targets & stat cache
    clear_source_caches()
    sample = tmp_path / "sample.py"
    sample.write_text("VALUE = 1\n", encoding="utf-8")
    assert read_text_cached(sample) == "VALUE = 1\n"
    t1 = parse_ast_cached(sample)
    assert parse_ast_cached(sample) is t1
    sample.write_text("VALUE = 42  # changed size\n", encoding="utf-8")
    t2 = parse_ast_cached(sample)
    assert t2 is not t1 and t2.body[0].value.value == 42  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# CI job contracts
# ---------------------------------------------------------------------------


def test_no_frontend_browser_job_and_the_tooling_job_runs_the_tooling_tests() -> None:
    jobs = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))["jobs"]

    assert "frontend-telemetry-e2e" not in jobs
    assert "frontend-playwright" not in jobs
    assert not (ROOT / "apps/frontend/playwright.config.ts").exists()
    assert not (ROOT / "apps/frontend/playwright.telemetry.config.ts").exists()

    fe_sources = "\n".join(
        f.read_text(encoding="utf-8", errors="ignore")
        for f in (ROOT / "apps/frontend/src").rglob("*")
        if f.is_file()
    )
    assert "backend_test_ref" not in fe_sources

    assert "tests/tooling/" in "\n".join(
        str(s.get("run", "")) for s in jobs["tooling"]["steps"] if isinstance(s, dict)
    )
    assert "tooling" in jobs["finish"]["needs"]


# ---------------------------------------------------------------------------
# Staging / audit test selection & JUnit emission (from matrix + test_selection)
# ---------------------------------------------------------------------------


def test_deployed_model_selections_cover_every_upload_path() -> None:
    """The model selections cover every upload path, and no audit corpus repeats them."""
    flows_file = "tests/e2e/test_document_type_flows.py"
    surface_file = "tests/e2e/test_runtime_surface_smoke.py"
    assert {
        case.case_id: case.filename.rsplit(".", 1)[1] for case in DOCUMENT_CASES
    } == {
        "bank_statement_pdf": "pdf",
        "credit_card_pdf": "pdf",
        "brokerage_pdf": "pdf",
        "csv_export": "csv",
        "photo_image": "png",
    }
    for case in DOCUMENT_CASES:
        assert case.source is None or (ROOT / case.source).is_file(), case

    # core_e2e runs the surface smoke on Staging, so the flows do not repeat it.
    assert surface_file in matrix.core_e2e_selection()
    assert matrix.stage_selection("staging_document_flows") == (
        (flows_file,),
        "e2e or smoke",
    )
    assert matrix.stage_parallelism("staging_document_flows") == 2
    assert matrix.stage_selection("preview_wiring") == ((surface_file,), "e2e or smoke")
    assert matrix.stage_selection("preview_real_model") == (
        (
            "tests/e2e/test_ai_provider_connectivity.py",
            f"{flows_file}::test_document_type_flow[photo_image]",
        ),
        "e2e or smoke",
    )
    assert flows_file not in matrix.gate_files()
    assert flows_file not in matrix.core_e2e_selection()
    assert flows_file not in matrix.ci_browser_smoke_selection()


def _selection_argv(*args: str) -> list[str]:
    """The pytest argv that ``test_selection --run`` would execute for ``args``."""
    calls: list[list[str]] = []
    assert (
        test_selection.main(
            [*args, "--run"],
            runner=lambda argv, **_kw: (
                calls.append(list(argv)) or SimpleNamespace(returncode=0)
            ),
        )
        == 0
    )
    (argv,) = calls
    return argv


def test_document_flows_run_their_cases_side_by_side(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One file, five cases, two at a time: five drew HTTP 429 from the provider."""
    monkeypatch.delenv("HOOK_ARTIFACTS_DIR", raising=False)

    assert _selection_argv("--stage", "staging_document_flows") == [
        sys.executable,
        "-m",
        "pytest",
        "tests/e2e/test_document_type_flows.py",
        "-v",
        "--tb=short",
        "-o",
        "addopts=",
        "-o",
        "asyncio_default_fixture_loop_scope=session",
        "-o",
        "asyncio_default_test_loop_scope=session",
        "-m",
        "e2e or smoke",
        "-p",
        "common.testing.test_timing",
        "--numprocesses",
        "2",
        "--maxschedchunk=1",
    ]


def test_other_selections_keep_their_process_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One file runs in one process unless its stage says that its cases are split."""
    monkeypatch.setattr(test_selection, "read_provider_rate_limit", lambda: None)
    selections = {
        "preview_wiring": ("--stage", "preview_wiring"),
        "preview_real_model": ("--stage", "preview_real_model"),
        "core_e2e": ("--stage", "core_e2e"),
        "ci_browser_smoke": ("--stage", "ci_browser_smoke"),
        "staging_ai_ocr": ("--stage", "staging_ai_ocr"),
        "canary": ("--stage", "staging_ai_ocr", "--corpus", "canary"),
        "audit_replay": ("--stage", "staging_ai_ocr", "--corpus", "audit_replay"),
        "sparse_soak": ("--stage", "sparse_soak"),
    }

    processes = {}
    for name, args in selections.items():
        argv = _selection_argv(*args)
        processes[name] = (
            int(argv[argv.index("--numprocesses") + 1])
            if "--numprocesses" in argv
            else 1
        )

    assert processes == {
        "preview_wiring": 1,
        "preview_real_model": 2,
        "core_e2e": 4,
        "ci_browser_smoke": 4,
        "staging_ai_ocr": 2,
        "canary": 1,
        "audit_replay": 2,
        "sparse_soak": 1,
    }


def test_twelve_month_soak_runs_on_a_schedule_and_gates_nothing() -> None:
    """The 12-month window left the gate (#3479); a scheduled job runs it (#3488)."""
    soak_file = "tests/e2e/test_sparse_then_fill_soak.py"
    assert matrix.stage_selection("sparse_soak") == ((soak_file,), "e2e or smoke")
    assert soak_file not in matrix.core_e2e_selection()
    assert soak_file not in matrix.ci_browser_smoke_selection()
    assert soak_file not in matrix.gate_files()

    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/sparse-soak.yml").read_text(encoding="utf-8")
    )
    triggers = workflow[True]  # PyYAML reads the `on:` key as True
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    steps = workflow["jobs"]["soak"]["steps"]
    runs = [str(step.get("run", "")) for step in steps]
    assert sum("--stage sparse_soak" in run and "--run" in run for run in runs) == 1
    assert not any(step.get("continue-on-error") for step in steps)


def test_nightly_job_runs_the_document_flows_beside_the_soak() -> None:
    """Signals, not gates, and each one reports even when another is red."""
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/sparse-soak.yml").read_text(encoding="utf-8")
    )
    steps = workflow["jobs"]["soak"]["steps"]
    [soak] = [s for s in steps if "--stage sparse_soak" in str(s.get("run", ""))]
    [flows] = [
        s for s in steps if "--stage staging_document_flows" in str(s.get("run", ""))
    ]
    [browser] = [
        s for s in steps if str(s.get("uses", "")).endswith("/install-playwright")
    ]

    assert "--run" in flows["run"]
    assert flows["if"] == (
        "${{ !cancelled() && steps.%s.outcome == 'success' }}" % browser["id"]
    )
    assert not flows.get("continue-on-error")
    [files] = [s for s in steps if "files_to_report" in str(s.get("run", ""))]
    assert files["if"] == "${{ !cancelled() }}" and not files.get("continue-on-error")
    # The table goes to the page of the run, and the pipe does not hide a wrong total.
    assert "GITHUB_STEP_SUMMARY" in files["run"] and "pipefail" in files["run"]
    # No step can use up the time of another.
    assert (
        sum(step["timeout-minutes"] for step in (soak, flows, files))
        < workflow["jobs"]["soak"]["timeout-minutes"]
    )


def test_twelve_month_soak_pins_the_release_that_staging_serves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release deploy reports its tag as version and its commit as git_sha."""
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/sparse-soak.yml").read_text(encoding="utf-8")
    )
    [script] = [
        step["run"]
        for step in workflow["jobs"]["soak"]["steps"]
        if "/api/health" in str(step.get("run", ""))
    ]

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
        done = subprocess.run(
            ["git", *identity, *args],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )
        return done.stdout.strip()

    git("init", "--quiet")
    git("commit", "--quiet", "--allow-empty", "-m", "released")
    released = git("rev-parse", "HEAD")
    git("tag", "v9.9.9")
    git("commit", "--quiet", "--allow-empty", "-m", "not released")

    health = {"git_sha": released, "version": "v9.9.9"}
    fake_curl = tmp_path / "bin" / "curl"
    fake_curl.parent.mkdir()
    fake_curl.write_text(f"#!/bin/sh\necho '{json.dumps(health)}'\n")
    fake_curl.chmod(0o755)
    github_env = tmp_path / "github_env"
    subprocess.run(
        ["bash", "-c", script],
        cwd=repo,
        check=True,
        env={
            "PATH": f"{fake_curl.parent}:{os.environ['PATH']}",
            "APP_URL": "https://staging.example.invalid",
            "GITHUB_ENV": str(github_env),
        },
    )

    assert git("rev-parse", "HEAD") == released
    exported = dict(line.split("=", 1) for line in github_env.read_text().splitlines())
    for name in ("COMMIT_REF", "GITHUB_SHA", "HOOK_CELL", "HOOK_SLOT"):
        monkeypatch.delenv(name, raising=False)
    target = exported["APP_VERSION_REF"]
    assert_pinned_deployment(health, target, resolve_expected_commit(target, repo))


def test_testing_deploy_gates_37_corpus_disjointness_and_junit_emission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """"""
    manifest = RuntimeHooksManifest.from_file(ROOT / "runtime-hooks.manifest.json")
    audit_cmd = hook_text(manifest, "scheduled_audit")
    for corpus in ("canary", "audit_replay"):
        assert (
            f"common.testing.test_selection --stage staging_ai_ocr --corpus {corpus} --run"
            in audit_cmd
        )
    staging_cmd = hook_text(manifest, "staging.post")
    assert "common.testing.test_selection --stage core_e2e --run" in staging_cmd
    assert "staging_ai_ocr" not in staging_cmd
    assert "test_ai_provider_connectivity.py" not in staging_cmd
    assert "test_ai_provider_connectivity.py" in audit_cmd
    assert "test_deterministic_worker_smoke.py" in staging_cmd
    assert "common.testing.test_selection --stage core_e2e --run" not in audit_cmd

    core_selection = set(matrix.core_e2e_selection())
    # Preview does not repeat the journeys that CI ran against the images (#3479).
    preview_cmd = hook_text(manifest, "preview.post")
    assert "--stage preview_wiring --run" in preview_cmd
    assert "--stage preview_real_model --run" in preview_cmd
    assert "--stage core_e2e" not in preview_cmd
    assert "test_deterministic_worker_smoke.py" not in preview_cmd
    assert core_selection.isdisjoint(
        {
            "tests/e2e/test_market_data_price_paths.py",
            "tests/e2e/test_production_readonly_smoke.py",
        }
    )

    replay_files = set(matrix.audit_replay_files())
    deterministic_journeys = {
        "tests/e2e/test_transfer_processing_journey.py",
        "tests/e2e/test_opening_balance_browser_journey.py",
        "tests/e2e/test_sparse_then_fill_journey.py",
        "tests/e2e/test_confidence_metrics_journey.py",
    }
    assert deterministic_journeys <= core_selection
    assert core_selection.isdisjoint(replay_files)

    canary = set(matrix.canary_files())
    assert list(matrix.canary_files()) == matrix.CANARY_FILES
    assert canary & replay_files == set()
    assert canary | replay_files == set(matrix.gate_files())
    heavy_audit_journeys = (
        "tests/e2e/test_assistant_chat_journey.py",
        "tests/e2e/test_gxs_browser_journey.py",
        "tests/e2e/test_four_asset_net_worth_golden_path.py",
    )
    assert all(h in replay_files and h not in canary for h in heavy_audit_journeys)
    assert matrix.AUDIT_REPLAY_OVERLAP_FILES.isdisjoint(replay_files)

    with pytest.raises(SystemExit, match="Unknown corpus"):
        matrix.corpus_files("unknown")

    with monkeypatch.context() as mp:
        mp.setattr(
            matrix,
            "E2E_ROWS",
            (
                SimpleNamespace(
                    file="tests/e2e/test_gxs_browser_journey.py",
                    needs=(matrix.NEEDS_LLM_PROVIDER,),
                ),
                SimpleNamespace(
                    file="tests/e2e/test_ai_provider_connectivity.py",
                    needs=(matrix.NEEDS_LLM_PROVIDER,),
                ),
                SimpleNamespace(file="tests/e2e/test_not_llm.py", needs=()),
            ),
        )
        assert matrix.gate_files() == [
            "tests/e2e/test_gxs_browser_journey.py",
        ]
        with pytest.raises(
            SystemExit, match="Canary files are not in the derived AI/OCR corpus"
        ):
            matrix.canary_files()

    new_heavy = "tests/e2e/test_hypothetical_new_heavy_proof.py"
    with monkeypatch.context() as mp:
        original_gate_files = matrix.gate_files
        mp.setattr(
            matrix,
            "gate_files",
            lambda: sorted(set(original_gate_files()) | {new_heavy}),
        )
        assert new_heavy in set(matrix.audit_replay_files())
        assert new_heavy not in set(matrix.canary_files())

    calls: list[list[str]] = []

    def _fake_run(argv: list[str], **_kw):
        calls.append(argv)
        return SimpleNamespace(returncode=0)

    artifacts_dir = tmp_path / "hook_artifacts"
    monkeypatch.setenv("HOOK_ARTIFACTS_DIR", str(artifacts_dir))
    assert (
        test_selection.main(
            ["--stage", "staging_ai_ocr", "--corpus", "audit_replay", "--run"],
            runner=_fake_run,
        )
        == 0
    )
    assert (
        f"--junitxml={artifacts_dir / 'staging_ai_ocr_audit_replay.junit.xml'}"
        in calls[-1]
    )
    assert artifacts_dir.is_dir()

    explicit = tmp_path / "custom" / "result.xml"
    assert (
        test_selection.main(
            ["--stage", "core_e2e", "--run", "--junit-path", str(explicit)],
            runner=_fake_run,
        )
        == 0
    )
    assert f"--junitxml={explicit}" in calls[-1] and explicit.parent.is_dir()

    monkeypatch.delenv("HOOK_ARTIFACTS_DIR", raising=False)
    assert (
        test_selection.main(
            ["--stage", "staging_ai_ocr", "--corpus", "all", "--run"], runner=_fake_run
        )
        == 0
    )
    assert not any(arg.startswith("--junitxml=") for arg in calls[-1])

    monkeypatch.setenv("HOOK_ARTIFACTS_DIR", str(artifacts_dir))
    assert (
        test_selection.main(
            ["--stage", "staging_ai_ocr", "--corpus", "all", "--run"], runner=_fake_run
        )
        == 0
    )
    assert f"--junitxml={artifacts_dir / 'staging_ai_ocr.junit.xml'}" in calls[-1]


def test_core_e2e_stage_runs_in_xdist_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3241: core_e2e runs in parallel across preview and staging."""
    monkeypatch.delenv("HOOK_ARTIFACTS_DIR", raising=False)
    calls: list[list[str]] = []

    def _fake_run(argv: list[str], **_kw):
        calls.append(argv)
        return SimpleNamespace(returncode=0)

    workers_flag = "--numprocesses"
    assert (
        test_selection.main(
            ["--stage", matrix.CORE_E2E_STAGE, "--run"], runner=_fake_run
        )
        == 0
    )
    argv = calls[-1]
    assert argv[argv.index(workers_flag) + 1] == str(matrix.CORE_E2E_PARALLELISM)
    assert "--maxschedchunk=1" in argv
    assert matrix.CORE_E2E_PARALLELISM == 4
    assert "--maxschedchunk=1" in argv
    nodes = tuple(argv[argv.index("pytest") + 1 : argv.index("-v")])
    assert nodes == matrix.core_e2e_selection()

    collected_items: list[str] = []
    for rel_path in nodes:
        tree = ast.parse((ROOT / rel_path).read_text(encoding="utf-8"))
        collected_items.extend(
            rel_path
            for stmt in tree.body
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            and stmt.name.startswith("test_")
        )
    sparse_idx = collected_items.index("tests/e2e/test_sparse_then_fill_journey.py")
    assert sparse_idx < matrix.CORE_E2E_PARALLELISM * 2

    ci_smoke_nodes = set(matrix.ci_browser_smoke_selection())
    assert "tests/e2e/test_ci_pdf_sse_stub_journey.py" in ci_smoke_nodes
    assert "tests/e2e/test_ci_pdf_sse_stub_journey.py" not in set(nodes)
    # The multi-month money journey must run before merge, not first in Preview.
    assert "tests/e2e/test_sparse_then_fill_journey.py" in ci_smoke_nodes
    # The read-only production smoke duplicates other specs; no PR stage selects it.
    assert "tests/e2e/test_production_readonly_smoke.py" not in ci_smoke_nodes

    assert (
        test_selection.main(
            ["--stage", "staging_ai_ocr", "--corpus", "canary", "--run"],
            runner=_fake_run,
        )
        == 0
    )
    assert workers_flag not in calls[-1]
    assert "--maxschedchunk=1" not in calls[-1]


# ---------------------------------------------------------------------------
# Migration risk and CI
# ---------------------------------------------------------------------------


def _write_mig(path: Path, content: str) -> None:
    path.write_text(dedent(content).lstrip(), encoding="utf-8")


def _write_mig_manifest(path: Path, migrations: dict[str, object]) -> None:
    path.write_text(
        yaml.safe_dump({"version": 1, "migrations": migrations}), encoding="utf-8"
    )


def test_migration_risk_contract_classification_and_ci(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ci = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "common.testing.preflight" in ci
    assert any(c.name == "migration-risk" for c in preflight.CHECKS)

    assert migration_risk.classify_risk('op.create_table("t")') == "low"
    assert migration_risk.classify_risk('op.alter_column("t", "c")') == "medium"
    assert migration_risk.classify_risk('op.execute("UPDATE t SET c = 1")') == "high"
    assert migration_risk.classify_risk('op.drop_table("t")') == "critical"

    m_high = tmp_path / "high_dir"
    m_high.mkdir()
    _write_mig(
        m_high / "0001_high.py",
        'from alembic import op\nrevision = "0001_high"\ndown_revision = None\ndef upgrade():\n    op.execute("UPDATE accounts SET name = name")\n',
    )
    man_high = tmp_path / "m_high.yaml"
    _write_mig_manifest(
        man_high,
        {"0001_high": {"file": "0001_high.py", "risk": "high", "proof": "Need proof."}},
    )
    res_high = migration_risk.validate(manifest_path=man_high, migrations_dir=m_high)
    for token in ("staging_validation", "production_preflight", "rollback_strategy"):
        assert any("0001_high" in e and token in e for e in res_high.errors)

    m_crit = tmp_path / "crit_dir"
    m_crit.mkdir()
    _write_mig(
        m_crit / "0002_drop_legacy.py",
        'from alembic import op\nrevision = "0002_drop_legacy"\ndown_revision = None\ndef upgrade():\n    op.drop_table("legacy_rows")\n',
    )
    man_crit = tmp_path / "m_crit.yaml"
    _write_mig_manifest(
        man_crit,
        {
            "0002_drop_legacy": {
                "file": "0002_drop_legacy.py",
                "risk": "high",
                "proof": "Under-classified.",
                "issue": "#815",
                "staging_validation": "s",
                "production_preflight": "p",
                "rollback_strategy": "r",
            }
        },
    )
    assert any(
        "0002_drop_legacy" in e and "critical" in e
        for e in migration_risk.validate(
            manifest_path=man_crit, migrations_dir=m_crit
        ).errors
    )

    m_edge = tmp_path / "edge_dir"
    m_edge.mkdir()
    _write_mig(m_edge / "bad_syntax.py", "def upgrade(:\n    pass\n")
    _write_mig(
        m_edge / "missing_revision.py",
        "down_revision = None\ndef upgrade():\n    pass\n",
    )
    _write_mig(
        m_edge / "additive.py",
        'from alembic import op\nrevision = "additive"\ndown_revision = None\ndef upgrade():\n    op.create_table("w")\n',
    )
    _write_mig(
        m_edge / "mutated.py",
        'from alembic import op\nrevision = "mutated"\ndown_revision = "additive"\ndef upgrade():\n    op.execute("UPDATE w SET n = n")\n',
    )
    man_edge = tmp_path / "edge.yaml"
    _write_mig_manifest(
        man_edge,
        {
            "extra_revision": {
                "file": "extra_revision.py",
                "risk": "low",
                "proof": "Extra",
            }
        },
    )
    edge_res = migration_risk.validate(manifest_path=man_edge, migrations_dir=m_edge)
    assert any("bad_syntax.py: cannot parse" in e for e in edge_res.errors)
    assert any(
        "missing_revision.py: missing string Alembic revision" in e
        for e in edge_res.errors
    )
    assert any(
        "mutated: auto-classified high migration requires a manifest entry" in e
        for e in edge_res.errors
    )
    assert any(
        "extra_revision: manifest entry has no matching migration file" in e
        for e in edge_res.errors
    )
    assert edge_res.migrations["additive"].risk == "low"

    m_cli = tmp_path / "cli_dir"
    m_cli.mkdir()
    _write_mig(
        m_cli / "0001_low.py",
        'revision = "0001_low"\ndown_revision = None\ndef upgrade():\n    pass\n',
    )
    man_cli = tmp_path / "cli.yaml"
    _write_mig_manifest(
        man_cli,
        {"0001_low": {"file": "0001_low.py", "risk": "low", "proof": "CLI pass."}},
    )
    sum_path = tmp_path / "ci-context/migration-risk.md"
    assert (
        migration_risk.main(
            [
                "--repo-root",
                str(tmp_path),
                "--manifest",
                str(man_cli),
                "--migrations-dir",
                str(m_cli),
                "--summary",
                str(sum_path),
            ]
        )
        == 0
    )
    assert (
        "Status: pass" in capsys.readouterr().out
        and "Status: pass" in sum_path.read_text(encoding="utf-8")
    )
    assert (
        migration_risk.main(
            [
                "--repo-root",
                str(tmp_path),
                "--manifest",
                str(tmp_path / "missing.yaml"),
                "--migrations-dir",
                str(m_cli),
            ]
        )
        == 1
    )
    assert "Status: fail" in capsys.readouterr().err


def test_ci_compose_addopts_and_corpus_contracts() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose.get("services") or {}
    assert "postgres" in services and services["postgres"]["image"].startswith(
        "postgres:16."
    )
    assert (
        services["backend"]["environment"]["S3_ENDPOINT"]
        == "${S3_ENDPOINT:-http://minio:9000}"
    )
    assert "$$(seq 1 10)" in services["minio-init"]["entrypoint"]

    if (ROOT / ".github/workflows").exists():
        actionlint = shutil.which("actionlint")
        assert actionlint is not None, (
            "actionlint must be installed on PATH in CI and local tooling runs"
        )
        al_res = subprocess.run(
            [actionlint, "-color"], cwd=ROOT, capture_output=True, text=True
        )
        assert al_res.returncode == 0, (
            f"GitHub Actions Lint Failed:\n{al_res.stdout}\n{al_res.stderr}"
        )

    addopts = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["pytest"][
        "ini_options"
    ]["addopts"]
    joined = " ".join(addopts)
    assert (
        "-n" not in addopts
        and "--cov=src" not in joined
        and "--cov-branch" not in addopts
        and "--cov-fail-under" not in joined
    )

    corpus_file = (
        ROOT / "apps/backend/tests/integration/test_statement_corpus_journeys.py"
    )
    assert corpus_file.is_file()
    assert (
        matrix.classify_stage(
            "apps/backend/tests/integration/test_statement_corpus_journeys.py"
        )
        in matrix.PR_EVIDENCE_STAGES
    )


def test_backend_ruff_format_is_enabled_and_non_empty() -> None:
    """Verify ruff format configuration and preflight backend-format gate."""
    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    fmt_cfg = pyproject.get("tool", {}).get("ruff", {}).get("format", {})
    excluded = fmt_cfg.get("exclude", [])
    assert "src/**" not in excluded and "tests/**" not in excluded
    lint_ignore = (
        pyproject.get("tool", {}).get("ruff", {}).get("lint", {}).get("ignore", [])
    )
    assert "E401" not in lint_ignore and "E702" not in lint_ignore
    assert any(c.name == "backend-format" for c in preflight.CHECKS)


def test_image_job_reads_the_registry_cache_and_no_coverage_gate() -> None:
    """#3404/#3408: GHCR :buildcache, written on main and dispatch, read by non-fork PRs."""
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    assert "backend-coverage-gate" not in workflow["jobs"]
    assert "backend-coverage-gate" not in workflow["jobs"]["finish"]["needs"]
    job = workflow["jobs"]["browser-e2e-smoke"]

    login_step = next(
        s for s in job["steps"] if s.get("name") == "Log in to Container registry"
    )
    login_if = str(login_step["if"])
    assert (
        "github.event.pull_request.head.repo.full_name == github.repository" in login_if
    )
    assert "github.event_name != 'pull_request'" in login_if

    env = next(
        s for s in job["steps"] if "image_stack.sh start" in str(s.get("run", ""))
    )["env"]
    assert env["CACHE_READ"] == f"${{{{ {login_if} }}}}"
    # The cache is written by its own job: this one runs the change's code on the
    # runner, so it holds no registry write token.
    assert "CACHE_WRITE" not in env
    assert job["permissions"] == {"contents": "read", "packages": "read"}
    cache = workflow["jobs"]["image-cache"]
    assert cache["if"] == "github.event_name != 'pull_request'"
    assert cache["permissions"] == {"contents": "read", "packages": "write"}
    assert any("image_stack.sh cache" in str(s.get("run", "")) for s in cache["steps"])
    # Its failure must not turn the run of a verified commit red.
    assert cache["continue-on-error"] is True
    writers = {
        name
        for name, each in workflow["jobs"].items()
        if (each.get("permissions") or {}).get("packages") == "write"
    }
    assert writers == {"publish-images", "image-cache"}


def test_frontend_env_action_and_check_api_types_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """check_api_types fails closed when pinned openapi-typescript binary is missing."""
    from common.platform import check_api_types

    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    for job_name in (
        "lint",
        "frontend-vitest",
    ):
        job_steps = workflow["jobs"][job_name]["steps"]
        setup_steps = [
            s
            for s in job_steps
            if isinstance(s, dict)
            and s.get("uses") == "./.github/actions/setup-frontend-env"
        ]
        assert len(setup_steps) == 1, f"{job_name} must use setup-frontend-env once"
        assert "if" not in setup_steps[0], job_name

    with pytest.raises(FileNotFoundError, match="npm --prefix apps/frontend ci"):
        check_api_types._openapi_typescript_cmd(
            tmp_path, tmp_path / "openapi.json", tmp_path / "out.ts"
        )

    monkeypatch.setattr(check_api_types, "FRONTEND_DIR", tmp_path)
    assert check_api_types.main() == 1
    assert "Missing pinned openapi-typescript binary" in capsys.readouterr().err


def test_install_infra2_sdk_caches_and_verifies_sha256() -> None:
    """install-infra2-sdk caches the wheel on common/runtime/sdk_pin.py output and enforces sha256sum."""
    action_text = (ROOT / ".github/actions/install-infra2-sdk/action.yml").read_text(
        encoding="utf-8"
    )
    action = yaml.safe_load(action_text)
    steps = action["runs"]["steps"]
    cache_step = next(s for s in steps if s.get("uses") == "actions/cache@v5")
    assert "pin_hash" in cache_step["with"]["key"]
    assert "common/runtime/sdk_pin.py" in action_text
    assert "sha256sum --check" in action_text
    install_step = next(s for s in steps if "pip install" in str(s.get("run", "")))
    install_run = str(install_step["run"])
    assert install_run.index("sha256sum --check") < install_run.index("pip install")


def test_docs_workflow_uses_path_filtered_push_and_setup_backend_env() -> None:
    """docs.yml builds on main docs/board/workflow changes, 4h schedule, and dispatch with backend env."""
    raw = (ROOT / ".github/workflows/docs.yml").read_text(encoding="utf-8")
    docs = yaml.safe_load(raw)
    on_cfg = docs.get("on", docs.get(True))
    assert "workflow_run" not in on_cfg
    assert on_cfg["push"]["branches"] == ["main"]
    assert on_cfg["push"]["paths"] == [
        "docs/**",
        "mkdocs.yml",
        "tests/fixtures/benchmarks/ratchet_policy.json",
        "runtime-hooks.manifest.json",
        ".github/workflows/docs.yml",
    ]
    assert "schedule" not in on_cfg
    assert "INFRA2_PAT" not in raw and "--infra2-repo" not in raw
    assert "workflow_dispatch" in on_cfg
    assert "if" not in docs["jobs"]["build"]
    assert any(
        s.get("uses") == "./.github/actions/setup-backend-env"
        for s in docs["jobs"]["build"]["steps"]
        if isinstance(s, dict)
    )


def test_openapi_input_globs_cover_all_fastapi_route_models_and_enums() -> None:
    """Every BaseModel and Enum module referenced by src.main:app routes must match OPENAPI_INPUT_GLOBS."""
    import enum
    import fnmatch
    import inspect
    import types
    import typing

    from fastapi.routing import APIRoute
    from pydantic import BaseModel

    if str(BACKEND) not in sys.path:
        sys.path.insert(0, str(BACKEND))
    from src.main import app  # noqa: E402

    src_root = (BACKEND / "src").resolve()
    seen_types: set[type] = set()
    referenced_modules: set[str] = set()

    def _field_annotation(model_field: Any) -> Any:
        fi = getattr(model_field, "field_info", None)
        return getattr(fi, "annotation", None) or getattr(model_field, "type_", None)

    def _walk_annotation(ann: Any) -> None:
        if ann is None or ann is inspect._empty:
            return
        origin = typing.get_origin(ann)
        if origin is not None:
            for arg in typing.get_args(ann):
                _walk_annotation(arg)
            return
        if isinstance(ann, types.UnionType):
            for arg in typing.get_args(ann):
                _walk_annotation(arg)
            return
        if isinstance(ann, type):
            if ann in seen_types:
                return
            seen_types.add(ann)
            mod = inspect.getmodule(ann)
            if mod and getattr(mod, "__file__", None):
                mod_path = Path(mod.__file__).resolve()
                if src_root in mod_path.parents and (
                    issubclass(ann, BaseModel) or issubclass(ann, enum.Enum)
                ):
                    referenced_modules.add(mod_path.relative_to(ROOT).as_posix())
            if issubclass(ann, BaseModel):
                for field_info in ann.model_fields.values():
                    _walk_annotation(field_info.annotation)

    def _walk_routes(routes: Sequence[Any]) -> None:
        for route in routes:
            if isinstance(route, APIRoute):
                _walk_annotation(route.response_model)
                if route.response_field is not None:
                    _walk_annotation(_field_annotation(route.response_field))
                dep = route.dependant
                deps_queue = [dep]
                while deps_queue:
                    curr = deps_queue.pop()
                    for param_list in (
                        curr.path_params,
                        curr.query_params,
                        curr.header_params,
                        curr.cookie_params,
                        curr.body_params,
                    ):
                        for param in param_list:
                            _walk_annotation(_field_annotation(param))
                    deps_queue.extend(curr.dependencies)
            orig = getattr(route, "original_router", None)
            if orig is not None:
                _walk_routes(orig.routes)

    _walk_routes(app.routes)
    assert len(referenced_modules) >= 20, sorted(referenced_modules)

    uncovered = [
        mod
        for mod in sorted(referenced_modules)
        if not any(fnmatch.fnmatch(mod, glob) for glob in preflight.OPENAPI_INPUT_GLOBS)
    ]
    assert uncovered == [], (
        f"FastAPI route BaseModel/Enum modules missed by OPENAPI_INPUT_GLOBS: {uncovered}"
    )


def test_ci_preflight_seam_guards_and_fail_closed_diff(
    tmp_path: Path,
) -> None:
    """Preflight's 2-parent merge diff and fail-closed checks."""
    with pytest.raises(RuntimeError, match="merge-base"):
        preflight.changed_files(git=lambda _a: "", fail_closed=True)
    with pytest.raises(RuntimeError, match="Base ref"):
        preflight.changed_files(base="  ", git=lambda _a: "", fail_closed=True)
    with pytest.raises(RuntimeError, match="Head ref"):
        preflight.changed_files(
            base="HEAD", head="  ", git=lambda _a: "", fail_closed=True
        )
    with pytest.raises(RuntimeError):
        preflight.changed_files(base="nonexistent-ref-0000000", fail_closed=True)

    # #3365: synthetic 2-parent PR merge commit M(main_now, pr_head) with stale base
    # diffs only PR changes whether invoked with (--base, --head) or (--base) alone.
    repo = tmp_path / "pr_merge_repo"
    repo.mkdir()

    def _git(args: list[str]) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()

    _git(["init", "-b", "main"])
    _git(["config", "user.email", "test@example.com"])
    _git(["config", "user.name", "Test"])
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(["add", "base.txt"])
    _git(["commit", "-m", "base"])
    stale_base = _git(["rev-parse", "HEAD"])

    _git(["checkout", "-b", "pr-branch"])
    (repo / "pr_only.py").write_text("x = 1\n", encoding="utf-8")
    _git(["add", "pr_only.py"])
    _git(["commit", "-m", "pr change"])
    pr_head = _git(["rev-parse", "HEAD"])

    _git(["checkout", "main"])
    (repo / "apps/frontend/openapi.json").parent.mkdir(parents=True)
    (repo / "apps/frontend/openapi.json").write_text("{}\n", encoding="utf-8")
    _git(["add", "apps/frontend/openapi.json"])
    _git(["commit", "-m", "unrelated main move"])
    _git(["branch", "origin/main", "main"])

    # Synthetic 2-parent merge commit M(main_now, pr_head), like refs/pull/<n>/merge
    _git(["checkout", "--detach", "main"])
    _git(["merge", "--no-ff", "--no-edit", pr_head])

    def _repo_git(args: Sequence[str]) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=False
        ).stdout

    assert preflight.changed_files(base=stale_base, head=pr_head, git=_repo_git) == [
        "pr_only.py"
    ]
    assert preflight.changed_files(base=stale_base, git=_repo_git) == ["pr_only.py"]


def test_schema_migrations_job_runs_n_minus_1_and_post_upgrade_check_schema() -> None:
    """schema-migrations must check N-1 -> head, downgrade -1 round-trip, and run tests/schema_migrations (#3320)."""
    ci = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    steps = ci["jobs"]["schema-migrations"]["steps"]
    raw_run = "\n".join(str(s.get("run", "")) for s in steps if isinstance(s, dict))
    exec_lines = [
        line for line in raw_run.splitlines() if not line.lstrip().startswith("echo ")
    ]
    exec_text = "\n".join(exec_lines)

    upgrade_prev_idx = exec_text.find('alembic upgrade "$PREV_REV"')
    first_check_idx = exec_text.find("pre_out=")
    upgrade_head_idx = exec_text.find("uv run --frozen alembic upgrade head")
    downgrade_idx = exec_text.find("uv run --frozen alembic downgrade -1")
    second_check_idx = exec_text.find("post_out=")
    pytest_idx = exec_text.find(
        'MIGRATED_DATABASE_URL="$DATABASE_URL" uv run --no-sync pytest tests/schema_migrations'
    )

    assert -1 not in (
        upgrade_prev_idx,
        first_check_idx,
        upgrade_head_idx,
        downgrade_idx,
        second_check_idx,
        pytest_idx,
    )
    assert (
        upgrade_prev_idx
        < first_check_idx
        < upgrade_head_idx
        < downgrade_idx
        < second_check_idx
        < pytest_idx
    )
    assert exec_text.count('grep -q "ROLLBACK_CLASS: A"') >= 2
    assert "pre-deploy-n-minus-1-check-schema-plus-migrated-db-tests" in raw_run

    assert "--ignore=tests/schema_migrations" in _pytest_arguments("backend", "tests")


def _pytest_arguments(job: str, root_argument: str) -> list[str]:
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    script = "\n".join(
        str(step.get("run", "")) for step in workflow["jobs"][job]["steps"]
    ).replace("\\\n", " ")
    [command] = [
        line for line in script.splitlines() if f"pytest {root_argument} " in line
    ]
    words = shlex.split(command)
    return words[words.index("pytest") + 1 :]


def test_every_backend_test_is_selected_by_a_ci_job() -> None:
    """A test no job selects passes by not running: pin the two commands and the marks."""
    assert _pytest_arguments("backend", "tests") == [
        "tests",
        "-n",
        "auto",
        "-v",
        "--ignore=tests/integration",
        "--ignore=tests/schema_migrations",
        "-m",
        "not e2e and not integration",
        "${COV_ARGS[@]}",
        "--dist",
        "load",
        "--junit-xml=test-results/backend.xml",
    ]
    assert _pytest_arguments("backend-integration", "tests/integration") == [
        "tests/integration",
        "-n",
        "auto",
        "-v",
        "--override-ini",
        "addopts=",
        "-m",
        "integration",
        "${COV_ARGS[@]}",
        "--dist",
        "load",
        "--junit-xml=test-results/backend-integration.xml",
    ]
    workflow_text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "PYTEST_ADDOPTS" not in workflow_text
    for added in re.findall(r"COV_ARGS=\(([^)]*)\)", workflow_text):
        assert all(
            word == "--no-cov" or word.startswith("--cov") for word in added.split()
        ), added
    pytest_options = tomllib.loads(
        (BACKEND / "pyproject.toml").read_text(encoding="utf-8")
    )["tool"]["pytest"]["ini_options"]
    assert pytest_options["addopts"] == [
        "-v",
        "-ra",
        "-m",
        "not e2e and not integration",
    ]
    assert pytest_options["testpaths"] == ["tests"]
    assert pytest_options["python_files"] == ["test_*.py"]
    assert pytest_options.get("norecursedirs") is None
    for conftest in (BACKEND / "tests").rglob("conftest.py"):
        text = conftest.read_text(encoding="utf-8")
        assert "collect_ignore" not in text and "pytest_ignore_collect" not in text

    runs_nowhere = []
    for path in sorted((BACKEND / "tests").rglob("test_*.py")):
        relative = path.relative_to(ROOT).as_posix()
        journey = path.is_relative_to(BACKEND / "tests" / "integration")
        nodes, _ = test_inventory.scan_source(
            relative, path.read_text(encoding="utf-8")
        )
        runs_nowhere += [
            f"{relative}::{node.name}"
            for node in nodes
            if ("integration" in node.markers) is not journey or "e2e" in node.markers
        ]
    assert runs_nowhere == []


def test_the_backend_step_reaches_pytest_and_keeps_its_exit_code(
    tmp_path: Path,
) -> None:
    """An early ``exit 0`` or a swallowed status turns the job green with nothing tested."""
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    [script] = [
        str(step["run"])
        for step in workflow["jobs"]["backend"]["steps"]
        if "pytest" in str(step.get("run", ""))
    ]
    fake_uv = tmp_path / "bin" / "uv"
    fake_uv.parent.mkdir()
    (tmp_path / "apps" / "backend").mkdir(parents=True)
    calls = tmp_path / "uv-calls"
    fake_uv.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\nexit 3\n', encoding="utf-8")
    fake_uv.chmod(0o755)

    result = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=tmp_path,
        env={"PATH": f"{fake_uv.parent}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 3, result.stderr
    assert calls.read_text(encoding="utf-8").startswith(
        "run --no-sync pytest tests -n auto "
    )


def test_a_frontend_lockfile_change_runs_the_frontend_checks() -> None:
    selected = preflight.select_checks(["apps/frontend/package-lock.json"])
    assert any(check.name == "frontend-static" for check in selected)


def test_the_board_finds_every_ci_command_it_counts() -> None:
    """A stale anchor makes the board count a whole stage as run nowhere."""
    problems: list[str] = []
    test_inventory.load_stage_plan(ROOT, problems)
    assert problems == []


def test_the_money_journey_runs_before_merge() -> None:
    """The multi-month money journey must fail a pull request, not first a deploy."""
    selected = matrix.ci_browser_smoke_selection()
    assert "tests/e2e/test_sparse_then_fill_journey.py" in selected
    assert "tests/e2e/test_ci_pdf_sse_stub_journey.py" in selected
    assert "tests/e2e/test_production_readonly_smoke.py" not in selected
