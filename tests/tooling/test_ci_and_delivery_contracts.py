"""CI lane routing, preflight, migration risk and OpenAPI input contracts."""

from __future__ import annotations

from collections.abc import Sequence
import re
import subprocess
import sys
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
from common.testing import change_classifier as classifier  # noqa: E402
from common.testing import preflight  # noqa: E402
from common.testing.change_classifier import classify_changed_paths  # noqa: E402

CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def _paths_read_by(files: list[Path], pattern: str) -> set[str]:
    found: set[str] = set()
    chain_pat = (
        r"""['"]apps['"]\s*/\s*['"]frontend['"](?:\s*/\s*['"][^'"]+['"])*"""
        if "frontend" in pattern
        else r"""['"]apps['"]\s*/\s*['"]backend['"](?:\s*/\s*['"][^'"]+['"])*"""
    )
    for f in files:
        try:
            text = f.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        found |= set(re.findall(pattern, text))
        for chain in re.findall(chain_pat, text):
            found.add("/".join(re.findall(r"""['"]([^'"]+)['"]""", chain)))
    return found


def _overlaps(literal: str, prefix: str) -> bool:
    return literal.startswith(prefix) or prefix.startswith(literal.rstrip("/"))


def _tooling_read_paths() -> set[str]:
    test_files = sorted((ROOT / "tests/tooling").glob("test_*.py"))
    path_pat = re.compile(r"""['"]([A-Za-z0-9_.@-]+(?:/[A-Za-z0-9_.@-]+)*)['"]""")
    join_pat = re.compile(r"""(?:_?ROOT(?:_DIR)?|REPO(?:_ROOT)?)\s*/\s*([^\n;)]+)""")
    discovered: set[str] = set()
    for test_file in test_files:
        text = test_file.read_text(encoding="utf-8")
        for m in path_pat.finditer(text):
            cand = m.group(1).removeprefix("./")
            if (
                not cand
                or cand == "."
                or cand.startswith(("tests/tooling/", ".git/"))
                or cand in {"tests", ".git"}
                or cand.isupper()
            ):
                continue
            if (ROOT / cand).exists():
                discovered.add(cand)
        for m in join_pat.finditer(text):
            parts = re.findall(r"""['"]([^'"]+)['"]""", m.group(1))
            if not parts:
                continue
            cand = "/".join(parts).removeprefix("./")
            if (
                not cand
                or cand == "."
                or cand.startswith(("tests/tooling/", ".git/"))
                or cand in {"tests", ".git"}
            ):
                continue
            if (ROOT / cand).exists():
                discovered.add(cand)
    return discovered


# ---------------------------------------------------------------------------
# Preflight gates
# ---------------------------------------------------------------------------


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
# Change classifier & CI routing contracts
# ---------------------------------------------------------------------------


def test_cross_layer_routing_skip_sets_and_tooling_lane_coverage() -> None:
    """"""
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]

    assert not hasattr(classifier, "VITEST_SKIP_PREFIXES")
    assert not hasattr(classifier, "BACKEND_TESTS_SKIP_PREFIXES")
    assert not hasattr(classifier, "TOOLING_LANE_PREFIXES")

    for path in (
        "docs/project/sample-001.md",
        "AGENTS.md",
        "README.md",
        "vision.md",
        ".github/workflows/docs.yml",
        ".github/copilot-instructions.md",
    ):
        res = classify_changed_paths([path])
        assert (
            res.heavy_required,
            res.backend_required,
            res.vitest_required,
            res.tooling_required,
            res.frontend_changed,
            res.openapi_inputs_changed,
            res.e2e_smoke_required,
        ) == (False, False, False, True, False, False, False), path

    be = classify_changed_paths(
        ["apps/backend/src/services/journal_service.py", "apps/backend/tests/t.py"]
    )
    assert (
        be.heavy_required,
        be.backend_required,
        be.vitest_required,
        be.tooling_required,
        be.frontend_changed,
        be.openapi_inputs_changed,
        be.e2e_smoke_required,
    ) == (True, True, False, True, False, False, True)

    for backend_openapi_path in (
        "apps/backend/src/main.py",
        "apps/backend/src/routers/statements.py",
        "apps/backend/src/schemas/statement.py",
        "apps/backend/src/routers/auth.py",
    ):
        be_api = classify_changed_paths([backend_openapi_path])
        assert (
            be_api.openapi_inputs_changed is False and be_api.backend_required is True
        )
        assert be_api.tooling_required is True

    for openapi_path in (
        "apps/frontend/openapi.json",
        "apps/frontend/src/lib/api-types.ts",
        "apps/frontend/src/lib/api-operations.ts",
        "common/platform/check_api_types.py",
        "common/meta/extension/generate_api_operations.py",
        "common/runtime/dev/compact_api_types.py",
    ):
        api_cls = classify_changed_paths([openapi_path])
        assert api_cls.openapi_inputs_changed is True
        assert api_cls.tooling_required is True

    fe = classify_changed_paths(["apps/frontend/src/app/page.tsx"])
    assert (
        fe.heavy_required,
        fe.backend_required,
        fe.vitest_required,
        fe.tooling_required,
        fe.frontend_changed,
        fe.openapi_inputs_changed,
        fe.e2e_smoke_required,
    ) == (True, False, True, True, True, False, True)

    e2e_tl = classify_changed_paths(["tests/e2e/test_auth_flows.py"])
    assert (
        e2e_tl.heavy_required,
        e2e_tl.backend_required,
        e2e_tl.vitest_required,
        e2e_tl.tooling_required,
        e2e_tl.frontend_changed,
        e2e_tl.e2e_smoke_required,
    ) == (True, False, False, True, False, True)

    for tooling_path in (
        "tests/tooling/test_ci_and_delivery_contracts.py",
        "common/testing/lockfile_registry.py",
    ):
        tl = classify_changed_paths([tooling_path])
        assert (
            tl.heavy_required,
            tl.backend_required,
            tl.vitest_required,
            tl.tooling_required,
            tl.frontend_changed,
            tl.e2e_smoke_required,
        ) == (True, False, False, True, False, False), tooling_path

    for shared_path in ("common/audit/money/x.py", "runtime-hooks.manifest.json"):
        sh = classify_changed_paths([shared_path])
        assert (
            sh.heavy_required,
            sh.backend_required,
            sh.vitest_required,
            sh.tooling_required,
        ) == (True, True, True, True), shared_path

    for fail_closed_path in (
        ".github/workflows/ci.yml",
        "common/testing/change_classifier.py",
        "common/testing/matrix.py",
        "common/testing/preflight.py",
        "unlisted/unrelated.txt",
        "toolchain.toml",
    ):
        fc = classify_changed_paths([fail_closed_path])
        assert (
            fc.heavy_required,
            fc.backend_required,
            fc.vitest_required,
            fc.tooling_required,
            fc.frontend_changed,
        ) == (True, True, True, True, True), fail_closed_path

    empty = classify_changed_paths([])
    assert (
        empty.backend_required,
        empty.vitest_required,
        empty.tooling_required,
        empty.frontend_changed,
        empty.openapi_inputs_changed,
        empty.e2e_smoke_required,
    ) == (True, True, True, True, True, True)

    assert "frontend-telemetry-e2e" not in jobs
    assert "frontend-playwright" not in jobs
    assert not (ROOT / "apps/frontend/playwright.config.ts").exists()
    assert not (ROOT / "apps/frontend/playwright.telemetry.config.ts").exists()

    # Ensure Vitest does not read backend paths (cross-layer isolation)
    fe_files = [f for f in (ROOT / "apps/frontend/src").rglob("*") if f.is_file()] + [
        ROOT / "apps/frontend/package.json",
        ROOT / "apps/frontend/vitest.config.ts",
        ROOT / "apps/frontend/vitest.setup.ts",
    ]
    direct = _paths_read_by(
        fe_files, r"(?:apps/backend|common|tools)(?:/[A-Za-z0-9_./@-]*)?"
    )
    assert "common/audit/money/conformance/vectors.json" in direct
    fe_sources = "\n".join(
        f.read_text(encoding="utf-8", errors="ignore")
        for f in (ROOT / "apps/frontend/src").rglob("*")
        if f.is_file()
    )
    assert "backend_test_ref" not in fe_sources
    indirect: set[str] = set()
    for p in direct:
        target = ROOT / p.rstrip(".")
        if target.is_file() and target.suffix == ".json":
            indirect |= _paths_read_by([target], r"apps/backend[A-Za-z0-9_./@-]*")
    clashes = sorted(
        (r, p)
        for r in (direct | indirect)
        for p in ("apps/backend/",)
        if _overlaps(r, p)
    )
    assert clashes == [], f"Vitest reads a backend-only path: {clashes}"

    be_files = [
        f
        for d in (
            "apps/backend/tests",
            "apps/backend/scripts",
            "apps/backend/migrations",
        )
        for f in (ROOT / d).rglob("*")
        if f.is_file()
    ]
    be_read = _paths_read_by(be_files, r"apps/frontend(?:/[A-Za-z0-9_./@-]*)?")
    be_clashes = sorted(
        (r, p) for r in be_read for p in ("apps/frontend/",) if _overlaps(r, p)
    )
    assert be_clashes == [], f"Backend tests read a frontend-only path: {be_clashes}"

    read_paths = _tooling_read_paths()
    assert read_paths, (
        "expected tests/tooling/ to read repo paths outside tools/ and tests/tooling/"
    )
    uncovered = sorted(
        p
        for p in read_paths
        if not p.startswith("apps/")
        and not classify_changed_paths([p]).tooling_required
    )
    assert uncovered == [], (
        f"Tooling lane misses non-app paths read by tests/tooling/: {uncovered}"
    )

    # Concrete app files governed by tests/tooling/ must be covered either by
    # tooling_required or by a static preflight gate running on every PR in lint.
    non_governed_app_paths = {
        "apps/backend/.dockerignore",
        "apps/backend/README.md",
        "apps/backend/scripts/entrypoint.sh",
        "apps/backend/uv.lock",
        "apps/frontend/.dockerignore",
    }
    uncovered_apps = sorted(
        p
        for p in read_paths
        if p.startswith("apps/")
        and (ROOT / p).is_file()
        and p not in non_governed_app_paths
        and not classify_changed_paths([p]).tooling_required
        and not preflight.select_checks([p], tier="static")
    )
    assert uncovered_apps == [], (
        f"App files read by tests/tooling/ lack both tooling_required and preflight static gates: {uncovered_apps}"
    )

    assert "tooling" in jobs and jobs["tooling"]["needs"] == ["changes"]
    assert "tests/tooling/" in "\n".join(
        str(s.get("run", "")) for s in jobs["tooling"]["steps"] if isinstance(s, dict)
    )
    assert "tooling" in jobs["finish"]["needs"]


# ---------------------------------------------------------------------------
# Staging / audit test selection & JUnit emission (from matrix + test_selection)
# ---------------------------------------------------------------------------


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
    """CI diff, lint preflight --base/--head, 2-parent merge diff, and fail-closed checks stay wired."""
    ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
    ci = yaml.safe_load(ci_text)
    jobs = ci["jobs"]

    changes_run = "\n".join(
        str(s.get("run", "")) for s in jobs["changes"]["steps"] if isinstance(s, dict)
    )
    assert 'git diff --name-only "$base_sha...$head_sha"' in changes_run

    lint_run = "\n".join(
        str(s.get("run", "")) for s in jobs["lint"]["steps"] if isinstance(s, dict)
    )
    assert "--tier=static --ci --base" in lint_run
    assert "--head" in lint_run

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

    backend_run = "\n".join(
        str(s.get("run", ""))
        for s in ci["jobs"]["backend"]["steps"]
        if isinstance(s, dict)
    )
    assert "--ignore=tests/schema_migrations" in backend_run
