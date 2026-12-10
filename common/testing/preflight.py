"""Diff-aware pre-push verification dispatcher."""

from __future__ import annotations

import argparse
import ast
import concurrent.futures
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PY = "{python}"
MATCHING_PATHS = "{matching_paths}"

Runner = Callable[[Sequence[str], str], int]
Git = Callable[[Sequence[str]], str]

TIERS: tuple[str, ...] = ("static",)
DEFAULT_SUBPROCESS_TIMEOUT: int = 180


@dataclass(frozen=True)
class Check:
    """A named gate that runs ``commands`` when a changed path matches ``globs``."""

    name: str
    globs: tuple[str, ...]
    commands: tuple[tuple[str, ...], ...]
    why: str
    cwd: str = "."
    tier: str = "static"


def _py_check(
    name: str,
    globs: tuple[str, ...],
    module: str,
    *args: str,
    why: str,
    cwd: str = ".",
    tier: str = "static",
) -> Check:
    return Check(
        name=name,
        globs=globs,
        commands=((PY, "-m", module, *args),),
        why=why,
        cwd=cwd,
        tier=tier,
    )


OPENAPI_INPUT_GLOBS: tuple[str, ...] = (
    "apps/backend/src/routers/*.py",
    "apps/backend/src/schemas/*.py",
    "apps/backend/src/*/base/*.py",
    "apps/backend/src/*/base/types/*.py",
    "apps/backend/src/*/orm/*.py",
    "apps/backend/src/audit/source_type_priority.py",
    "apps/backend/src/reconciliation/extension/transaction_classification.py",
    "apps/backend/src/ledger/splits.py",
    "apps/backend/src/main.py",
)

API_TYPES_INPUT_GLOBS: tuple[str, ...] = (
    *OPENAPI_INPUT_GLOBS,
    "apps/frontend/openapi.json",
    "apps/frontend/src/lib/api-types.ts",
    "apps/frontend/src/lib/api-operations.ts",
    "common/platform/check_api_types.py",
    "common/meta/extension/generate_api_operations.py",
    "common/runtime/dev/compact_api_types.py",
)

BANNED_MODEL_TEXT_SUFFIXES: frozenset[str] = frozenset(
    {
        ".py",
        ".md",
        ".yml",
        ".yaml",
        ".json",
        ".toml",
        ".txt",
        ".sh",
        ".ts",
        ".tsx",
        ".js",
        ".mjs",
        ".example",
        ".ctmpl",
        ".hcl",
    }
)
BANNED_MODEL_WATCH_GLOBS: tuple[str, ...] = tuple(
    f"*{suffix}" for suffix in sorted(BANNED_MODEL_TEXT_SUFFIXES)
)

CHECKS: tuple[Check, ...] = (
    _py_check(
        "migration-risk",
        (
            "apps/backend/migrations/*",
            "common/meta/data/migration-risk.yaml",
            "common/meta/extension/migration_risk.py",
        ),
        "common.meta.extension.migration_risk",
        why="Alembic migration or risk manifest changed: classify migration risk",
    ),
    Check(
        name="backend-format",
        globs=("apps/backend/*.py", "apps/backend/pyproject.toml"),
        commands=(
            (PY, "-m", "ruff", "check", "src", "tests"),
            (PY, "-m", "ruff", "format", "--check", "src", "tests"),
        ),
        why="backend Python or pyproject changed: ruff lint + format check",
        cwd="apps/backend",
    ),
    _py_check(
        "env-manifests",
        (
            "apps/backend/src/config.py",
            "apps/frontend/required-env.manifest.json",
            "common/runtime/env_manifests.py",
            "common/runtime/required-env.generated.json",
            "runtime-hooks.manifest.json",
            ".env.example",
            ".env",
            ".env.*",
        ),
        "common.runtime.env_manifests",
        "--check",
        why="config.py, env files, or a manifest changed: the infra2 SDK manifest check and the .env.example block must pass",
    ),
    Check(
        name="openapi-spec",
        globs=(
            *OPENAPI_INPUT_GLOBS,
            "apps/frontend/openapi.json",
            "common/platform/generate_openapi_spec.py",
        ),
        commands=((PY, "-m", "common.platform.generate_openapi_spec", "--check"),),
        why="router/schema or openapi.json changed: openapi.json must remain in sync (#1004, #2134)",
    ),
    Check(
        name="api-types",
        globs=API_TYPES_INPUT_GLOBS,
        commands=((PY, "-m", "common.platform.check_api_types"),),
        why="openapi.json or frontend API types changed: api-types and api-operations must remain in sync (#1004, #2134)",
    ),
    _py_check(
        "api-reference",
        (
            *OPENAPI_INPUT_GLOBS,
            "docs/reference/api.md",
            "common/platform/generate_api_reference.py",
        ),
        "common.platform.generate_api_reference",
        "--check",
        why="router/schema or api.md changed: generated API reference must remain in sync",
    ),
    _py_check(
        "user-cases-sync",
        (
            "common/meta/flows/user_cases_ssot.json",
            "docs/reference/user-cases.md",
            "common/meta/extension/generate_user_cases_doc.py",
            "common/meta/base/user_case_proof.py",
        ),
        "common.meta.extension.generate_user_cases_doc",
        "--check",
        why="user_cases_ssot.json or user-cases.md changed: generated user-cases reference must remain in sync",
    ),
    _py_check(
        "toolchain-contract",
        (
            "toolchain.toml",
            ".python-version",
            ".node-version",
            ".nvmrc",
            ".npmrc",
            ".tool-versions",
            "apps/frontend/package.json",
            "common/runtime/check_toolchain_contract.py",
            ".github/workflows/*.yml",
            ".github/actions/**/*.yml",
            "docker-compose*.yml",
            "apps/*/Dockerfile",
        ),
        "common.runtime.check_toolchain_contract",
        why="toolchain contracts and version declarations must not drift",
    ),
    _py_check(
        "lockfile-registry",
        (
            "package-lock.json",
            "*package-lock.json",
            "apps/frontend/package.json",
            "common/testing/lockfile_registry.py",
        ),
        "common.testing.lockfile_registry",
        why="lockfile or registry gate changed: every resolved package URL must use https://registry.npmjs.org/ (#2668)",
    ),
    _py_check(
        "app-boundary",
        (
            "apps/backend/src/*.py",
            "common/meta/extension/check_app_boundary.py",
            "common/meta/extension/app_boundary.py",
            "common/meta/base/layering.py",
            "common/*/readme.md",
        ),
        "common.meta.extension.check_app_boundary",
        why="backend or package boundary changed: zero cross-boundary and L4 deep imports",
    ),
    _py_check(
        "base-purity",
        (
            "apps/backend/src/*.py",
            "common/meta/extension/check_base_purity.py",
            "common/meta/extension/base_purity.py",
        ),
        "common.meta.extension.check_base_purity",
        why="backend source or purity gate changed: package base layers must stay pure",
    ),
    _py_check(
        "tier-imports",
        (
            "apps/backend/src/*.py",
            "common/meta/extension/check_tier_imports.py",
        ),
        "common.meta.extension.check_tier_imports",
        why="backend source or tier gate changed: CODE-ONLY modules must not import LLM layer",
    ),
    _py_check(
        "model-entry-boundary",
        ("apps/backend/src/*.py",),
        "common.testing.preflight",
        "--gate",
        "model-entry-boundary",
        why="backend source changed: product code must reach LLM models only through the entry point (#3153)",
    ),
    _py_check(
        "backend-duration-seed",
        (
            "apps/backend/tests/*.py",
            "apps/backend/ci/backend-test-durations.json",
            "common/testing/backend_shard.py",
        ),
        "common.testing.preflight",
        "--gate",
        "backend-duration-seed",
        why="backend tests or duration seed changed: every test file must be seeded in backend-test-durations.json",
    ),
    _py_check(
        "skills-mirror",
        (
            ".agents/skills/*",
            ".claude/skills/*",
        ),
        "common.testing.preflight",
        "--gate",
        "skills-mirror",
        why="skills changed: .claude/skills/ must stay byte-identical to .agents/skills/",
    ),
    _py_check(
        "owner-reservation-pin",
        (
            "AGENTS.md",
            "tests/tooling/test_owner_reservation_pin.py",
            "common/testing/preflight.py",
        ),
        "common.testing.preflight",
        "--gate",
        "owner-reservation-pin",
        why="AGENTS.md changed: production reservation sentences must stay pinned",
    ),
    _py_check(
        "runtime-hooks-manifest",
        (
            "runtime-hooks.manifest.json",
            "common/runtime/env_manifests.py",
            "apps/backend/src/config.py",
            "apps/frontend/required-env.manifest.json",
        ),
        "common.testing.preflight",
        "--gate",
        "runtime-hooks-manifest",
        why="runtime-hooks.manifest.json changed: required hook cells (preview.post, staging.post, prod.post, scheduled_audit), env keys, and budgets must remain valid",
    ),
    _py_check(
        "test-execution-matrix-sync",
        (
            "common/testing/matrix.py",
            "common/testing/data/test-execution-matrix.yaml",
            "common/testing/test_selection.py",
        ),
        "common.testing.test_selection",
        "--check-matrix",
        why="test matrix changed: matrix.py and test-execution-matrix.yaml must remain in sync",
    ),
    Check(
        name="frontend-static",
        globs=(
            "apps/frontend/src/*",
            "apps/frontend/playwright/*",
            "apps/frontend/package.json",
            "apps/frontend/package-lock.json",
            "apps/frontend/tsconfig.json",
            "apps/frontend/*.js",
            "apps/frontend/*.mjs",
            "apps/frontend/*.ts",
            "apps/frontend/.eslint*",
        ),
        commands=(
            ("npm", "run", "lint"),
            ("npm", "run", "typecheck"),
        ),
        why="frontend changed: eslint + tsc typecheck",
        cwd="apps/frontend",
    ),
    _py_check(
        "api-operations-live-callers",
        (
            "apps/frontend/src/lib/api-operations.ts",
            "apps/frontend/src/*.ts",
            "apps/frontend/src/*.tsx",
        ),
        "common.testing.preflight",
        "--gate",
        "api-operations-live-callers",
        why="frontend operations or sources changed: non-probe endpoints require live callers or allowlist",
    ),
    _py_check(
        "frontend-csp-guard",
        (
            "apps/frontend/next.config.mjs",
            "apps/frontend/src/components/RootClients.tsx",
        ),
        "common.testing.preflight",
        "--gate",
        "frontend-csp-guard",
        why="next.config.mjs or RootClients.tsx changed: CSP script-src must allow OpenPanel host and block unsafe-eval",
    ),
    _py_check(
        "banned-models-guard",
        BANNED_MODEL_WATCH_GLOBS,
        "common.testing.preflight",
        "--gate",
        "banned-models-guard",
        why="tracked text file changed: banned model must not appear in live tracked files",
    ),
    _py_check(
        "e2e-ref-no-mock",
        (
            "common/meta/flows/user_cases_ssot.json",
            "tests/e2e/*.py",
            "apps/frontend/playwright/*.ts",
        ),
        "common.testing.preflight",
        "--gate",
        "e2e-ref-no-mock",
        why="SSOT e2e_test_ref must point to unmocked live E2E specs (no page.route / installApiMocks)",
    ),
    _py_check(
        "legacy-id-ratchet",
        (*BANNED_MODEL_WATCH_GLOBS, "common/testing/data/legacy-id-baseline.json"),
        "common.testing.preflight",
        "--gate",
        "legacy-id-ratchet",
        why="tracked text file or legacy baseline changed: ban new legacy taxonomy and enforce shrink-only AC/EPIC baseline",
    ),
    Check(
        name="prompt-cassette-replay",
        globs=(
            "apps/backend/src/*/extension/prompts/*",
            "apps/backend/src/reconciliation/extension/transaction_classification.py",
            "apps/backend/tests/extraction/cassettes/*",
            "apps/backend/tests/extraction/test_extraction_cassette_replay.py",
            "apps/backend/tests/extraction/test_classification_replay.py",
        ),
        commands=(
            (
                PY,
                "-m",
                "pytest",
                "-m",
                "vcr and no_db",
                "-x",
                "tests/extraction/test_extraction_cassette_replay.py",
                "tests/extraction/test_classification_replay.py",
            ),
        ),
        why="prompt or extraction cassette changed: run no-DB VCR replay without PostgreSQL (#3149)",
        cwd="apps/backend",
    ),
)


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool


def _matches(path: str, glob: str) -> bool:
    return fnmatch.fnmatch(path, glob)


def select_checks(
    changed_files: Iterable[str],
    *,
    checks: Sequence[Check] = CHECKS,
    tier: str = "full",
) -> list[Check]:
    """Return checks whose globs match at least one changed file for ``tier``."""
    if tier != "full" and tier not in TIERS:
        raise ValueError(f"unknown tier {tier!r}: expected one of {('full', *TIERS)}")
    from common.testing.matrix import CI_DEFINITION_PATHS

    files = list(changed_files)
    if any(path in CI_DEFINITION_PATHS for path in files):
        return [check for check in checks if tier == "full" or check.tier == tier]
    return [
        check
        for check in checks
        if (tier == "full" or check.tier == tier)
        and any(_matches(f, g) for f in files for g in check.globs)
    ]


def select_named_checks(
    names: Iterable[str],
    *,
    checks: Sequence[Check] = CHECKS,
) -> list[Check]:
    """Return checks with the given names in registry order, failing on unknowns."""
    wanted = list(dict.fromkeys(names))
    known = {check.name for check in checks}
    unknown = [name for name in wanted if name not in known]
    if unknown:
        raise ValueError(
            f"unknown gate name(s): {', '.join(unknown)}; known: {', '.join(sorted(known))}"
        )
    return [check for check in checks if check.name in wanted]


def _default_git(args: Sequence[str]) -> str:
    return subprocess.run(
        ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, check=False
    ).stdout


def _strict_git(args: Sequence[str]) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return proc.stdout


def changed_files(
    base: str | None = None,
    *,
    git: Git = _default_git,
    fail_closed: bool = False,
) -> list[str]:
    """Union of committed-vs-base, staged, unstaged, and untracked paths."""
    run_git = _strict_git if (fail_closed and git is _default_git) else git
    if base is None:
        resolved = run_git(["merge-base", "HEAD", "origin/main"]).strip()
        if not resolved:
            if fail_closed:
                raise RuntimeError(
                    "Could not resolve merge-base against origin/main in --ci mode; pass --base <ref>"
                )
            resolved = "HEAD"
        base = resolved
    elif fail_closed and not base.strip():
        raise RuntimeError("Base ref must be non-empty in --ci mode")
    out: set[str] = set()
    for args in (
        ["diff", "--name-only", base],
        ["diff", "--name-only"],
        ["diff", "--name-only", "--cached"],
        ["ls-files", "--others", "--exclude-standard"],
    ):
        out.update(line for line in run_git(args).splitlines() if line.strip())
    return sorted(out)


def _child_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("TEST_NAMESPACE", f"preflight_{os.getpid()}")
    return env


def _exec_runner(argv: Sequence[str], cwd: str, *, quiet: bool = False) -> int:
    try:
        kwargs = (
            {"capture_output": True, "text": True, "errors": "replace"} if quiet else {}
        )
        proc = subprocess.run(
            list(argv),
            cwd=cwd,
            env=_child_env(),
            check=False,
            timeout=DEFAULT_SUBPROCESS_TIMEOUT,
            **kwargs,
        )
        if quiet and proc.returncode != 0:
            for stream, buf in ((sys.stdout, proc.stdout), (sys.stderr, proc.stderr)):
                if buf:
                    stream.write(buf)
                    stream.flush()
        return proc.returncode
    except subprocess.TimeoutExpired:
        print(
            f"::error::Gate command timed out after {DEFAULT_SUBPROCESS_TIMEOUT}s: {' '.join(argv)}",
            flush=True,
        )
        return 124


def _default_runner(argv: Sequence[str], cwd: str) -> int:
    return _exec_runner(argv, cwd, quiet=False)


def _default_quiet_runner(argv: Sequence[str], cwd: str) -> int:
    return _exec_runner(argv, cwd, quiet=True)


def _resolve(
    command: tuple[str, ...],
    python: str,
    *,
    matching_paths: Sequence[str] = (),
) -> list[str]:
    resolved: list[str] = []
    for part in command:
        if part == PY:
            resolved.append(python)
        elif part == MATCHING_PATHS:
            resolved.extend(matching_paths)
        else:
            resolved.append(part)
    return resolved


def _unquote_porcelain_path(raw: str) -> str:
    if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
        return raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return raw


def _working_tree_snapshot(repo_root: Path = REPO_ROOT) -> dict[str, str]:
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:  # pragma: no cover - non-git dir fallback
        return {}
    snapshot: dict[str, str] = {"__porcelain__": proc.stdout}
    for line in proc.stdout.splitlines():
        rel_path = line[3:]
        if " -> " in rel_path:
            rel_path = rel_path.split(" -> ", 1)[1]
        rel_path = _unquote_porcelain_path(rel_path)
        full_path = repo_root / rel_path
        snapshot[rel_path] = (
            hashlib.sha256(full_path.read_bytes()).hexdigest()
            if full_path.is_file()
            else "<non-file>"
        )
    return snapshot


def _run_captured_commands(
    resolved_cmds: Sequence[tuple[str, ...]], cwd: str
) -> tuple[bool, list[tuple[str, str]]]:
    """Run one check's commands sequentially, buffering stdout/stderr per command."""
    chunks: list[tuple[str, str]] = []
    for cmd in resolved_cmds:
        try:
            proc = subprocess.run(
                list(cmd),
                cwd=cwd,
                env=_child_env(),
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
                timeout=DEFAULT_SUBPROCESS_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            chunks.append(
                (
                    f"::error::Gate command timed out after {DEFAULT_SUBPROCESS_TIMEOUT}s: {' '.join(cmd)}\n",
                    "",
                )
            )
            return False, chunks
        if proc.stdout or proc.stderr:
            chunks.append((proc.stdout, proc.stderr))
        if proc.returncode != 0:
            return False, chunks
    return True, chunks


def run_checks(
    checks: Sequence[Check],
    *,
    changed_files: Sequence[str] = (),
    runner: Runner = _default_runner,
    python: str | None = None,
    ci: bool = False,
    quiet: bool = False,
    repo_root: Path | None = None,
) -> list[CheckResult]:
    """Run each check's commands, failing fast on the first non-zero command."""
    python = python or sys.executable
    root = repo_root or REPO_ROOT
    is_default_runner = runner in (_default_runner, _default_quiet_runner)
    guard_tree = is_default_runner or repo_root is not None
    dedup_results: dict[tuple[tuple[str, ...], str], bool] = {}

    prepared: list[tuple[Check, str, list[tuple[str, ...]]]] = []
    for check in checks:
        cwd = str(root / check.cwd)
        matching_paths = tuple(
            path
            for path in changed_files
            if any(_matches(path, glob) for glob in check.globs)
        )
        resolved_cmds = [
            tuple(_resolve(command, python, matching_paths=matching_paths))
            for command in check.commands
        ]
        prepared.append((check, cwd, resolved_cmds))

    batch_snapshot = (
        _working_tree_snapshot(root)
        if guard_tree and is_default_runner and len(prepared) > 1
        else None
    )
    results: list[CheckResult] = []
    if is_default_runner and len(prepared) > 1:
        max_workers = min(8, len(prepared))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            outcomes = list(
                pool.map(
                    lambda item: _run_captured_commands(item[2], item[1]),
                    prepared,
                )
            )
        for (check, _cwd, _cmds), (ok, chunks) in zip(prepared, outcomes, strict=True):
            if ci and not quiet:
                print(f"::group::Gate [{check.tier}] {check.name}", flush=True)
            if not quiet or not ok:
                for out_buf, err_buf in chunks:
                    if out_buf:
                        sys.stdout.write(out_buf)
                        sys.stdout.flush()
                    if err_buf:
                        sys.stderr.write(err_buf)
                        sys.stderr.flush()
            if ci:
                if not quiet:
                    print("::endgroup::", flush=True)
                if not ok:
                    print(
                        f"::error::Gate {check.name} failed: {check.why}",
                        flush=True,
                    )
            results.append(CheckResult(check.name, ok))
    else:
        for check, cwd, resolved_cmds in prepared:
            if ci and not quiet:
                print(f"::group::Gate [{check.tier}] {check.name}", flush=True)
            if is_default_runner and all(
                dedup_results.get((cmd, cwd)) is True for cmd in resolved_cmds
            ):
                ok = True
            else:
                before_snapshot = (
                    batch_snapshot
                    if batch_snapshot is not None
                    else (_working_tree_snapshot(root) if guard_tree else {})
                )
                ok = True
                for cmd in resolved_cmds:
                    if is_default_runner and dedup_results.get((cmd, cwd)) is True:
                        continue
                    if runner(list(cmd), cwd) != 0:
                        ok = False
                        break
                    if is_default_runner:
                        dedup_results[(cmd, cwd)] = True
                if (
                    batch_snapshot is None
                    and guard_tree
                    and _working_tree_snapshot(root) != before_snapshot
                ):
                    ok = False
                    for cmd in resolved_cmds:
                        dedup_results.pop((cmd, cwd), None)
                    print(
                        f"::error::Gate {check.name} mutated the working tree during execution",
                        file=sys.stderr,
                        flush=True,
                    )
            if ci:
                if not quiet:
                    print("::endgroup::", flush=True)
                if not ok:
                    print(
                        f"::error::Gate {check.name} failed: {check.why}",
                        flush=True,
                    )
            results.append(CheckResult(check.name, ok))
    if batch_snapshot is not None and _working_tree_snapshot(root) != batch_snapshot:
        last_name = results[-1].name if results else "static"
        print(
            f"::error::Gate {last_name} mutated the working tree during execution",
            file=sys.stderr,
            flush=True,
        )
        results = [CheckResult(r.name, False) for r in results]
    return results


def _collect_matching_tests(
    search_dir: Path, base_root: Path, stem: str, dest: set[str]
) -> None:
    if search_dir.is_dir():
        for match in search_dir.rglob(f"test_{stem}*.py"):
            if match.is_file():
                dest.add(str(match.relative_to(base_root)))


def resolve_changed_pytest_targets(
    changed_files_list: Iterable[str],
    *,
    repo_root: Path = REPO_ROOT,
) -> tuple[list[str], list[str]]:
    """Map changed repo-relative paths to (root_test_targets, backend_test_targets)."""
    root_selected: set[str] = set()
    backend_selected: set[str] = set()
    backend_root = repo_root / "apps" / "backend"
    backend_tests_dir = backend_root / "tests"
    root_tests_dir = repo_root / "tests"

    for rel in changed_files_list:
        path_obj = Path(rel)
        if not rel.endswith(".py"):
            continue
        if rel.startswith("apps/backend/tests/") and path_obj.name.startswith("test_"):
            if (repo_root / rel).is_file():
                backend_selected.add(rel.removeprefix("apps/backend/"))
            continue
        if rel.startswith("tests/") and path_obj.name.startswith("test_"):
            if (repo_root / rel).is_file():
                root_selected.add(rel)
            continue
        stem = path_obj.stem
        if stem == "__init__":
            continue
        if rel.startswith("apps/backend/src/"):
            _collect_matching_tests(
                backend_tests_dir, backend_root, stem, backend_selected
            )
        elif rel.startswith("common/"):
            _collect_matching_tests(root_tests_dir, repo_root, stem, root_selected)
            _collect_matching_tests(
                backend_tests_dir, backend_root, stem, backend_selected
            )

    return sorted(root_selected), sorted(backend_selected)


def _static_cache_path(repo_root: Path, git: Git) -> Path | None:
    git_dir = git(["rev-parse", "--git-dir"]).strip()
    if not git_dir:
        return None
    path = Path(git_dir)
    if not path.is_absolute():
        path = repo_root / path
    return path / "preflight-static.stamp"


def _static_fingerprint(
    repo_root: Path, base: str | None, files: Sequence[str], git: Git
) -> str:
    head_sha = git(["rev-parse", "HEAD"]).strip()
    base_ref = (
        git(["merge-base", "HEAD", "origin/main"]).strip()
        if base is None
        else git(["rev-parse", base]).strip()
    )
    snapshot = _working_tree_snapshot(repo_root)
    payload = {
        "head": head_sha,
        "base": base_ref,
        "files": list(files),
        "snapshot": snapshot,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _read_static_stamp(cache_file: Path | None) -> str:
    if cache_file is None or not cache_file.is_file():
        return ""
    try:
        return cache_file.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _write_static_stamp(cache_file: Path | None, fingerprint: str) -> None:
    if cache_file is None:
        return
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(f"{fingerprint}\n", encoding="utf-8")
    except OSError:
        pass


_MODEL_TEST_ONLY_MODULES = (
    "vcr",
    "pytest_recording",
    "pydantic_ai.models.test",
    "pydantic_ai.models.function",
)
_MODEL_TEST_ONLY_NAMES = ("TestModel", "FunctionModel")
_MODEL_ENTRY_POINT_ONLY_NAMES = ("create_llm_agent", "create_llm_model")
_MODEL_PROVIDER_SDK_MODULES = ("pydantic_ai", "openai", "anthropic")
_MODEL_ENTRY_POINT = "apps/backend/src/llm/extension/agent.py"

_OWNER_RESERVATION_PINS: tuple[str, ...] = (
    "## Production reservation",
    "The single definition of the production reservation.",
    "**Only a production change returns to the owner.** A production change alters what production runs or stores (deploy, promote or apply to production; production secret write; manual production data write or deletion; production DNS, route or host change; unrecallable release; or scheduled unapproved production code).",
    "**Self-guard:** an edit that removes, narrows or redefines the production reservation needs the owner's approval of its head SHA.",
    "It also covers removing or weakening a pin of this section, its pin test, or the required check that runs the test.",
    "**Production here**: the infra2 workflow `reconcile-iac-inputs.yml` with `promote_prod=true`.",
    "- A merge that reaches **production** is a production change (Root section `Production reservation`).",
    "Only a production change waits for the user.",
)
_LINE_START_RE = re.compile(r"(?:\A|\n)[ \t]*(?:(?:[->+]|\d+\.)[ \t]+)*\Z")
_AFTER_SENTENCE_END_RE = re.compile(r"\.\s+\Z")


def _gate_backend_duration_seed(repo_root: Path) -> int:
    from common.testing.backend_shard import discover_test_files, file_durations

    backend_root = repo_root / "apps" / "backend"
    seed_path = backend_root / "ci" / "backend-test-durations.json"
    if not seed_path.is_file():
        print(f"ERROR: missing backend duration seed: {seed_path}", file=sys.stderr)
        return 1
    durations = json.loads(seed_path.read_text(encoding="utf-8"))
    if len(durations) < 500:
        print(
            f"ERROR: backend duration seed too small ({len(durations)} < 500)",
            file=sys.stderr,
        )
        return 1
    non_positive = [
        k for k, v in durations.items() if not isinstance(v, (int, float)) or v <= 0
    ]
    if non_positive:
        print(
            f"ERROR: non-positive backend duration entries: {non_positive[:10]}",
            file=sys.stderr,
        )
        return 1
    placeholder_count = sum(1 for v in durations.values() if float(v) == 0.05)
    placeholder_ratio = placeholder_count / len(durations)
    if placeholder_ratio > 0.05:
        print(
            f"ERROR: backend duration seed placeholder ratio too high "
            f"({placeholder_count}/{len(durations)} = {placeholder_ratio:.1%} > 5.0%); "
            "refresh ci/backend-test-durations.json from CI JUnit XMLs.",
            file=sys.stderr,
        )
        return 1
    files = discover_test_files(backend_root)
    per_file = file_durations(durations)
    missing = sorted(set(files) - set(per_file))
    if missing:
        print(f"ERROR: unseeded backend test files: {missing}", file=sys.stderr)
        return 1
    print(f"[BACKEND-DURATION-SEED] PASSED ({len(files)} test files seeded).")
    return 0


def _tree_bytes(base: Path) -> dict[str, bytes]:
    return {
        p.relative_to(base).as_posix(): p.read_bytes()
        for p in sorted(base.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    }


def _gate_skills_mirror(repo_root: Path) -> int:
    agents_skills = repo_root / ".agents" / "skills"
    claude_skills = repo_root / ".claude" / "skills"
    if not agents_skills.is_dir() or not claude_skills.is_dir():
        print(
            "ERROR: .agents/skills or .claude/skills directory missing", file=sys.stderr
        )
        return 1
    agents_tree = _tree_bytes(agents_skills)
    claude_tree = _tree_bytes(claude_skills)
    if claude_tree != agents_tree:
        only_agents = sorted(set(agents_tree) - set(claude_tree))
        only_claude = sorted(set(claude_tree) - set(agents_tree))
        differing = sorted(
            k
            for k in (set(agents_tree) & set(claude_tree))
            if agents_tree[k] != claude_tree[k]
        )
        print(
            f"ERROR: .claude/skills/ drifted from .agents/skills/ "
            f"(only_agents={only_agents}, only_claude={only_claude}, differing={differing})",
            file=sys.stderr,
        )
        return 1
    print(f"[SKILLS-MIRROR] PASSED ({len(agents_tree)} mirrored file(s)).")
    return 0


def _dotted_name(node: object) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return ".".join([node.id, *reversed(parts)])
    return None


def _matches_module_prefix(module: str, prefixes: tuple[str, ...]) -> bool:
    return any(module == b or module.startswith(b + ".") for b in prefixes)


def _imports_of_test_doubles_in(source: str, *, entry_point: bool = False) -> list[str]:
    hits: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            hits.extend(
                f"import {alias.name}"
                for alias in node.names
                if _matches_module_prefix(alias.name, _MODEL_TEST_ONLY_MODULES)
            )
            if not entry_point:
                hits.extend(
                    f"import {alias.name}"
                    for alias in node.names
                    if _matches_module_prefix(alias.name, _MODEL_PROVIDER_SDK_MODULES)
                )
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if _matches_module_prefix(module, _MODEL_TEST_ONLY_MODULES):
                hits.append(f"from {module} import ...")
            if not entry_point and _matches_module_prefix(
                module, _MODEL_PROVIDER_SDK_MODULES
            ):
                hits.append(f"from {module} import ...")
            for alias in node.names:
                if alias.name in _MODEL_TEST_ONLY_NAMES or _matches_module_prefix(
                    f"{module}.{alias.name}", _MODEL_TEST_ONLY_MODULES
                ):
                    hits.append(f"from {module} import {alias.name}")
                if alias.name == "*" and module.startswith("pydantic_ai.models"):
                    hits.append(f"from {module} import *")
                if not entry_point and alias.name in _MODEL_ENTRY_POINT_ONLY_NAMES:
                    hits.append(f"from {module} import {alias.name}")
        elif isinstance(node, ast.Attribute):
            dotted = _dotted_name(node)
            if dotted and _matches_module_prefix(dotted, _MODEL_TEST_ONLY_MODULES):
                hits.append(f"attribute {dotted}")
            if (
                dotted
                and not entry_point
                and _matches_module_prefix(dotted, _MODEL_PROVIDER_SDK_MODULES)
            ):
                hits.append(f"attribute {dotted}")
            if not entry_point and node.attr in _MODEL_ENTRY_POINT_ONLY_NAMES:
                hits.append(f"attribute {dotted or node.attr}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if re.fullmatch(r"[A-Za-z_][\w.]*", node.value) and (
                _matches_module_prefix(node.value, _MODEL_TEST_ONLY_MODULES)
                or (
                    not entry_point
                    and _matches_module_prefix(node.value, _MODEL_PROVIDER_SDK_MODULES)
                )
            ):
                hits.append(f"string {node.value!r}")
    return hits


def _gate_model_entry_boundary(repo_root: Path) -> int:
    src = repo_root / "apps" / "backend" / "src"
    files = [
        path for path in sorted(src.rglob("*.py")) if "__pycache__" not in path.parts
    ]
    if len(files) <= 100 or (repo_root / _MODEL_ENTRY_POINT) not in files:
        print(
            "ERROR: model entry boundary scan missed backend src tree", file=sys.stderr
        )
        return 1
    hits = [
        f"{path.relative_to(repo_root).as_posix()}: {hit}"
        for path in files
        for hit in _imports_of_test_doubles_in(
            path.read_text(encoding="utf-8"),
            entry_point=path.relative_to(repo_root).as_posix() == _MODEL_ENTRY_POINT,
        )
    ]
    if hits:
        print(
            "ERROR: product code imports banned model test double or provider SDK outside entry point:\n"
            + "\n".join(hits),
            file=sys.stderr,
        )
        return 1
    print(f"[MODEL-ENTRY-BOUNDARY] PASSED ({len(files)} file(s) scanned).")
    return 0


def _gate_owner_reservation_pin(repo_root: Path) -> int:
    agents_path = repo_root / "AGENTS.md"
    text = agents_path.read_text(encoding="utf-8")
    for sentence in _OWNER_RESERVATION_PINS:
        pattern = re.compile(r"\s+".join(re.escape(w) for w in sentence.split()))
        matched = any(
            _LINE_START_RE.search(text[: m.start()])
            or _AFTER_SENTENCE_END_RE.search(text[: m.start()])
            for m in pattern.finditer(text)
        )
        if not matched:
            print(
                f"ERROR: AGENTS.md missing or modified production reservation pin: {sentence!r}",
                file=sys.stderr,
            )
            return 1
    print("[OWNER-RESERVATION-PIN] PASSED.")
    return 0


def _gate_runtime_hooks_manifest(repo_root: Path) -> int:
    from infra2_sdk.delivery import (
        CELL_POLICIES,
        RuntimeHooksManifest,
    )

    from common.runtime.env_manifests import (
        REQUIRED_HOOK_CELLS,
        runtime_hooks_gate_errors,
    )

    hooks_path = repo_root / "runtime-hooks.manifest.json"
    errors = runtime_hooks_gate_errors(hooks_path)
    if errors:
        print("ERROR: " + "\n".join(errors), file=sys.stderr)
        return 1
    sdk_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "infra2_sdk.delivery",
            "check-hooks",
            str(hooks_path),
            "--strict-train",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if sdk_proc.returncode != 0:
        msg = (sdk_proc.stderr or sdk_proc.stdout).strip()
        print(
            f"ERROR: infra2_sdk.delivery check-hooks --strict-train failed: {msg}",
            file=sys.stderr,
        )
        return 1
    hooks = RuntimeHooksManifest.from_file(hooks_path)
    by_id = {c.id: c for c in hooks.checks}
    if by_id["prod_readonly_smoke"].writes is not False:
        print("ERROR: prod_readonly_smoke must set writes=false", file=sys.stderr)
        return 1
    for cell_name in REQUIRED_HOOK_CELLS:
        cell_checks = [c for c in hooks.checks if cell_name in c.resolve_cells()]
        total_timeout = sum(c.timeout_seconds for c in cell_checks)
        budget = CELL_POLICIES[cell_name].budget_seconds
        if total_timeout > budget:
            print(
                f"ERROR: {cell_name} timeout sum {total_timeout}s exceeds budget {budget}s",
                file=sys.stderr,
            )
            return 1
    print("[RUNTIME-HOOKS-MANIFEST] PASSED.")
    return 0


PROBE_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/health"),
        ("GET", "/livez"),
    }
)

# Verified backend endpoints with zero non-test frontend callers (bounded <= 10).
NON_UI_OPERATION_ALLOWLIST: dict[tuple[str, str], str] = {
    ("POST", "/pricing/fx/syncs"): "Manual replay trigger for scheduled FX sync",
    ("POST", "/pricing/stocks/syncs"): "Manual replay trigger for scheduled stock sync",
    ("GET", "/journal-entries/{entry_id}"): "API and ledger single-entry lookup route",
    ("GET", "/reconciliation/matches"): "E2E transfer journey and benchmark caller",
    ("GET", "/pricing/valuation-components"): "E2E net worth and benchmark caller",
    ("GET", "/pricing/market-data/status"): "E2E market data price path caller",
}

_JS_COMMENT_OR_STRING_RE = re.compile(
    r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`|//[^\n]*|/\*[\s\S]*?\*/'
)


def strip_js_comments(text: str) -> str:
    """Remove JS/TS line and block comments while preserving string/template literals."""
    return _JS_COMMENT_OR_STRING_RE.sub(
        lambda m: " " if m.group(0).startswith(("//", "/*")) else m.group(0),
        text,
    )


def find_api_operation_caller_issues(
    repo_root: Path = REPO_ROOT,
) -> tuple[list[str], list[tuple[str, str]], list[tuple[str, str]]]:
    """Return `(unexpected, stale_unknown, now_used)` for live frontend callers."""
    ops_text = (repo_root / "apps/frontend/src/lib/api-operations.ts").read_text(
        encoding="utf-8"
    )
    operations = re.findall(
        r'"([^"]+)":\s*\{\s*method:\s*"([^"]+)",\s*path:\s*"([^"]+)"\s*\}',
        ops_text,
    )
    if not operations:
        raise ValueError("failed to parse API_OPERATIONS")

    fe_src = repo_root / "apps/frontend/src"
    live_texts = [
        strip_js_comments(p.read_text(encoding="utf-8"))
        for p in fe_src.rglob("*")
        if p.suffix in {".ts", ".tsx"}
        and "__tests__" not in p.parts
        and not p.name.endswith((".test.ts", ".test.tsx"))
        and p.name not in {"api-operations.ts", "api-types.ts"}
    ]

    unreferenced: dict[tuple[str, str], str] = {}
    all_non_probe: set[tuple[str, str]] = set()
    for op_id, method, full_path in operations:
        endpoint = (method, full_path.removeprefix("/api"))
        if endpoint in PROBE_OPERATIONS:
            continue
        all_non_probe.add(endpoint)
        if not any(op_id in text for text in live_texts):
            unreferenced[endpoint] = op_id

    unexpected = sorted(
        f"{m} {p} ({op_id})"
        for (m, p), op_id in unreferenced.items()
        if (m, p) not in NON_UI_OPERATION_ALLOWLIST
    )
    stale_unknown = sorted(set(NON_UI_OPERATION_ALLOWLIST) - all_non_probe)
    now_used = sorted(set(NON_UI_OPERATION_ALLOWLIST) - set(unreferenced))
    return unexpected, stale_unknown, now_used


def _gate_api_operations_live_callers(repo_root: Path) -> int:
    if len(NON_UI_OPERATION_ALLOWLIST) > 10:
        print(
            f"ERROR: NON_UI_OPERATION_ALLOWLIST exceeds bound ({len(NON_UI_OPERATION_ALLOWLIST)} > 10)",
            file=sys.stderr,
        )
        return 1
    try:
        unexpected, stale_unknown, now_used = find_api_operation_caller_issues(
            repo_root
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if unexpected or stale_unknown or now_used:
        if unexpected:
            print(
                f"ERROR: Non-probe API operations lack live frontend callers and allowlist entries: {unexpected}",
                file=sys.stderr,
            )
        if stale_unknown:
            print(
                f"ERROR: Allowlist contains unknown or probe endpoints: {stale_unknown}",
                file=sys.stderr,
            )
        if now_used:
            print(
                f"ERROR: Allowlist endpoints now have frontend callers; remove them: {now_used}",
                file=sys.stderr,
            )
        return 1
    print("[API-OPERATIONS-LIVE-CALLERS] PASSED.")
    return 0


def check_frontend_csp(repo_root: Path = REPO_ROOT) -> tuple[str, str]:
    """Validate next.config.mjs script-src allows OpenPanel host and blocks 'unsafe-eval'."""
    next_cfg = repo_root / "apps" / "frontend" / "next.config.mjs"
    root_clients = (
        repo_root / "apps" / "frontend" / "src" / "components" / "RootClients.tsx"
    )
    match = re.search('"script-src ([^"]+)"', next_cfg.read_text(encoding="utf-8"))
    if not match:
        raise ValueError("no script-src directive found in next.config.mjs CSP")
    directive = match.group(1)

    analytics_match = re.search(
        r'DEFAULT_OPENPANEL_API_URL\s*=\s*"https://([^/"]+)',
        root_clients.read_text(encoding="utf-8"),
    )
    if not analytics_match:
        raise ValueError("expected OpenPanel script host in RootClients.tsx")
    host = analytics_match.group(1)
    if not (
        f"https://{host}" in directive
        or f"https://*.{host.split('.', 1)[1]}" in directive
    ):
        raise ValueError(
            f"next.config.mjs CSP script-src must allow OpenPanel host {host}"
        )
    if "'unsafe-eval'" in directive:
        raise ValueError("next.config.mjs CSP script-src must block 'unsafe-eval'")
    return directive, host


def _gate_frontend_csp(repo_root: Path) -> int:
    try:
        check_frontend_csp(repo_root)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print("[FRONTEND-CSP-GUARD] PASSED.")
    return 0


BANNED_MODEL_RE = re.compile(r"glm-?4\.?6v", re.IGNORECASE)
RECORDED_DATA_PREFIX = "tests/fixtures/readings/ground_truth/"


def tracked_text_files(repo_root: Path = REPO_ROOT) -> list[str]:
    """Return tracked text file paths eligible for banned-model scanning."""
    out = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [
        p
        for p in out.split("\x00")
        if p
        and (Path(p).suffix in BANNED_MODEL_TEXT_SUFFIXES or p.endswith(".env.example"))
    ]


def find_banned_model_hits(
    repo_root: Path = REPO_ROOT,
) -> tuple[list[str], dict[str, list[int]], set[str]]:
    """Scan tracked text files for banned model references, returning `(tracked, live_hits, exempt)`."""
    tracked = tracked_text_files(repo_root)
    hits: dict[str, list[int]] = {}
    for rel in tracked:
        try:
            lines = (repo_root / rel).read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        numbers = [n for n, line in enumerate(lines, 1) if BANNED_MODEL_RE.search(line)]
        if numbers:
            hits[rel] = numbers
    live_hits = {
        p: n for p, n in hits.items() if not p.startswith(RECORDED_DATA_PREFIX)
    }
    exempt = {p for p in hits if p.startswith(RECORDED_DATA_PREFIX)}
    return tracked, live_hits, exempt


def _gate_banned_models(repo_root: Path) -> int:
    tracked, live_hits, exempt = find_banned_model_hits(repo_root)
    if len(tracked) <= 500:
        print(
            f"ERROR: banned-models scan tracked count too small ({len(tracked)} <= 500)",
            file=sys.stderr,
        )
        return 1
    bad_exempt = sorted(p for p in exempt if not p.endswith(".truth.json"))
    if live_hits or bad_exempt:
        if live_hits:
            print(
                f"ERROR: banned model reference found in live files: {live_hits}",
                file=sys.stderr,
            )
        if bad_exempt:
            print(
                f"ERROR: non-truth recorded file names banned model: {bad_exempt}",
                file=sys.stderr,
            )
        return 1
    print(f"[BANNED-MODELS-GUARD] PASSED ({len(tracked)} tracked file(s) scanned).")
    return 0


_E2E_MOCK_MARKERS: tuple[str, ...] = (
    "page.route(",
    "context.route(",
    "route_from_har(",
    "installApiMocks(",
)


def _gate_e2e_ref_no_mock(repo_root: Path) -> int:
    ssot_path = repo_root / "common" / "meta" / "flows" / "user_cases_ssot.json"
    if not ssot_path.is_file():
        print(f"ERROR: missing SSOT registry {ssot_path}", file=sys.stderr)
        return 1
    data = json.loads(ssot_path.read_text(encoding="utf-8"))
    checked = 0
    errors: list[str] = []
    for dom in data.get("domains") or ():
        for uc in dom.get("user_cases") or ():
            ref = str(uc.get("e2e_test_ref") or "").strip()
            if not ref:
                continue
            checked += 1
            rel_file = ref.split("::", 1)[0].strip()
            target = repo_root / rel_file
            if not target.is_file():
                errors.append(f"{uc.get('uc_id')}: missing e2e_test_ref {rel_file}")
                continue
            text = target.read_text(encoding="utf-8", errors="ignore")
            for marker in _E2E_MOCK_MARKERS:
                if marker in text:
                    errors.append(
                        f"{uc.get('uc_id')}: e2e_test_ref {rel_file} uses {marker}"
                    )
    if checked < 15:
        print(
            f"ERROR: e2e-ref-no-mock inspected only {checked} UCs (< 15)",
            file=sys.stderr,
        )
        return 1
    if errors:
        print(
            "ERROR: mocked e2e_test_ref entries detected:\n  " + "\n  ".join(errors),
            file=sys.stderr,
        )
        return 1
    print(
        f"[E2E-REF-NO-MOCK] PASSED ({checked} UC e2e_test_ref entries verified unmocked)."
    )
    return 0


LEGACY_ID_BASELINE_REL = "common/testing/data/legacy-id-baseline.json"

_ZERO_LEGACY_RULES: tuple[tuple[str, re.Pattern[str], tuple[str, ...] | None], ...] = (
    ("legacy_" + "flow_id", re.compile(r"\blegacy_" + r"flow_id\b"), None),
    (
        "thirty_" + "flows",
        re.compile(
            r"\b(?:thirty" + r"_flows|FLOW_TO_" + r"CASES|FLOW_TO_" + r"DOMAIN)\b"
        ),
        None,
    ),
    (
        "legacy_proof_tier",
        re.compile(r"\bL" + r"[0-4]_(?:GAP|PARTIAL|SURFACE|BENCH|E2E|FULL)\b"),
        None,
    ),
    (
        "legacy_domain_tag",
        re.compile(r"\bD" + r"[1-8]:"),
        (
            "docs/reference/user-cases.md",
            "common/meta/",
            "common/testing/quality_board.py",
        ),
    ),
    (
        "legacy_goal_tag",
        re.compile(r"\bG" + r"[1-4]\b"),
        ("docs/project/", "common/meta/", ".github/workflows/"),
    ),
    (
        "test_ac_name",
        re.compile(
            r"\btest_(?:[A-Za-z0-9_]*_)?(?:[aA][cC]\d+|A"
            + r"C_[A-Za-z0-9_]+)[A-Za-z0-9_]*\b"
        ),
        None,
    ),
)

_RATCHET_LEGACY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ac_dash", re.compile(r"\bA" + r"C-[A-Za-z0-9._-]+")),
    ("ac_nodash", re.compile(r"\bA" + r"C\d+(?:[._]\d+)*")),
    ("epic_id", re.compile(r"\bE" + r"PIC-\d+")),
)


def compute_legacy_id_counts(
    repo_root: Path = REPO_ROOT,
) -> tuple[list[str], dict[str, dict[str, int]], dict[str, dict[str, int]]]:
    """Scan tracked text files for zero-tolerance legacy tokens and shrink-only baseline counts."""
    tracked = tracked_text_files(repo_root)
    zero_hits: dict[str, dict[str, int]] = {}
    ratchet_counts: dict[str, dict[str, int]] = {
        name: {} for name, _ in _RATCHET_LEGACY_RULES
    }

    for rel in tracked:
        if rel == LEGACY_ID_BASELINE_REL:
            continue
        p = repo_root / rel
        if not p.is_file():
            continue
        try:
            content = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for rule_name, pat, scope in _ZERO_LEGACY_RULES:
            if scope is not None and not any(
                rel == s or rel.startswith(s) for s in scope
            ):
                continue
            hits = pat.findall(content)
            if hits:
                zero_hits.setdefault(rule_name, {})[rel] = len(hits)
        for rule_name, pat in _RATCHET_LEGACY_RULES:
            hits = pat.findall(content)
            if hits:
                ratchet_counts[rule_name][rel] = len(hits)

    return tracked, zero_hits, ratchet_counts


def _gate_legacy_id_ratchet(repo_root: Path) -> int:
    tracked, zero_hits, actual = compute_legacy_id_counts(repo_root)
    if len(tracked) <= 500:
        print(
            f"ERROR: legacy-id-ratchet tracked count too small ({len(tracked)} <= 500)",
            file=sys.stderr,
        )
        return 1
    if zero_hits:
        print(
            f"ERROR: zero-tolerance legacy taxonomy tokens present: {zero_hits}",
            file=sys.stderr,
        )
        return 1

    baseline_path = repo_root / LEGACY_ID_BASELINE_REL
    if not baseline_path.is_file():
        print(
            f"ERROR: missing legacy ID baseline file: {baseline_path}", file=sys.stderr
        )
        return 1
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    rules_cfg = baseline.get("rules") or {}

    errors: list[str] = []
    for rule_name, _ in _RATCHET_LEGACY_RULES:
        expected_map = {
            str(k): int(v) for k, v in (rules_cfg.get(rule_name) or {}).items()
        }
        actual_map = actual.get(rule_name, {})
        for path, cnt in sorted(actual_map.items()):
            exp = expected_map.get(path, 0)
            if cnt > exp:
                errors.append(
                    f"{rule_name}: {path} increased from baseline {exp} to {cnt} (new legacy IDs forbidden)"
                )
        for path, exp in sorted(expected_map.items()):
            cnt = actual_map.get(path, 0)
            if cnt < exp:
                errors.append(
                    f"{rule_name}: {path} shrank from {exp} to {cnt}; shrink {LEGACY_ID_BASELINE_REL} to lock progress"
                )
    if errors:
        print(
            "ERROR: legacy-id-ratchet failed:\n  " + "\n  ".join(errors),
            file=sys.stderr,
        )
        return 1
    total_baselined = sum(sum(m.values()) for m in actual.values())
    print(
        f"[LEGACY-ID-RATCHET] PASSED ({len(tracked)} files scanned, 0 zero-tolerance hits, {total_baselined} shrink-only baselined hits)."
    )
    return 0


_BUILTIN_GATES: dict[str, Callable[[Path], int]] = {
    "backend-duration-seed": _gate_backend_duration_seed,
    "skills-mirror": _gate_skills_mirror,
    "model-entry-boundary": _gate_model_entry_boundary,
    "owner-reservation-pin": _gate_owner_reservation_pin,
    "runtime-hooks-manifest": _gate_runtime_hooks_manifest,
    "api-operations-live-callers": _gate_api_operations_live_callers,
    "frontend-csp-guard": _gate_frontend_csp,
    "banned-models-guard": _gate_banned_models,
    "e2e-ref-no-mock": _gate_e2e_ref_no_mock,
    "legacy-id-ratchet": _gate_legacy_id_ratchet,
}


def run(
    argv: Sequence[str] | None = None,
    *,
    runner: Runner = _default_runner,
    git: Git = _default_git,
    repo_root: Path | None = None,
    cache_file: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        description="Run the gate checks relevant to the current diff."
    )
    parser.add_argument("--base", default=None)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--changed", nargs="*", default=None)
    parser.add_argument("--tier", choices=("full", *TIERS), default="static")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--only", action="append", default=None, metavar="NAME")
    parser.add_argument("--gate", default=None, metavar="NAME")
    parser.add_argument("--pytest-changed", action="store_true")
    parser.add_argument("--ci", action="store_true")
    parser.add_argument("-q", "--quiet", action="store_true")
    args = parser.parse_args(argv)

    root = repo_root or REPO_ROOT
    if args.gate is not None:
        gate_fn = _BUILTIN_GATES.get(args.gate)
        if gate_fn is None:
            parser.error(
                f"unknown built-in gate {args.gate!r}; known: {', '.join(sorted(_BUILTIN_GATES))}"
            )
        return gate_fn(root)
    if args.only:
        if args.all or args.changed is not None:
            parser.error("--only cannot combine with --all or --changed")
        try:
            selected = select_named_checks(args.only)
        except ValueError as exc:
            parser.error(str(exc))
        files: Sequence[str] = ()
    elif args.all:
        files = ()
        selected = [
            check for check in CHECKS if args.tier == "full" or check.tier == args.tier
        ]
    else:
        files = (
            args.changed
            if args.changed is not None
            else changed_files(args.base, git=git, fail_closed=args.ci)
        )
        selected = select_checks(files, tier=args.tier)

    if args.list:
        if not selected or args.all:
            inventory = [
                check
                for check in CHECKS
                if args.tier == "full" or check.tier == args.tier
            ]
            print(
                f"Registered preflight gate inventory ({args.tier} tier, {len(inventory)} gates):"
            )
            for check in inventory:
                print(f"  [{check.tier}] {check.name}: {check.why}")
            return 0
        for check in selected:
            print(f"  [{check.tier}] {check.name}: {check.why}")
        return 0

    effective_runner = (
        _default_quiet_runner if runner is _default_runner and args.quiet else runner
    )
    root_targets, backend_targets = (
        resolve_changed_pytest_targets(files, repo_root=root)
        if args.pytest_changed
        else ([], [])
    )
    if not selected and not root_targets and not backend_targets:
        print("preflight: no relevant gates for the current diff.")
        return 0

    use_cache = (
        args.tier == "static"
        and not args.only
        and not args.all
        and args.changed is None
        and not args.pytest_changed
        and not args.ci
        and os.environ.get("PREFLIGHT_NO_CACHE") != "1"
        and (
            cache_file is not None
            or (runner is _default_runner and git is _default_git)
        )
    )
    resolved_cache_file = (
        cache_file
        if cache_file is not None
        else (_static_cache_path(root, git) if use_cache else None)
    )
    fingerprint = _static_fingerprint(root, args.base, files, git) if use_cache else ""
    if (
        use_cache
        and fingerprint
        and _read_static_stamp(resolved_cache_file) == fingerprint
    ):
        print(
            f"preflight: static cache hit ({fingerprint[:12]}); skipping duplicate run."
        )
        return 0

    def _report_result(name: str, ok: bool) -> None:
        if not args.quiet:
            print(f"  [{'ok' if ok else 'FAIL'}] {name}")
        elif not ok:
            print(f"  [FAIL] {name}")

    had_external_ns = "TEST_NAMESPACE" in os.environ
    generated_ns = f"preflight_{os.getpid()}"
    if not had_external_ns:
        os.environ["TEST_NAMESPACE"] = generated_ns

    failed: list[str] = []
    pytest_suites_ran = 0
    ran_pytest = bool(args.pytest_changed and (root_targets or backend_targets)) or any(
        cmd[1:3] == ("-m", "pytest") for check in selected for cmd in check.commands
    )
    try:
        if selected:
            if not args.quiet:
                msg = (
                    f"preflight: running {len(selected)} named gate(s)..."
                    if args.only
                    else f"preflight: running {len(selected)} gate(s) for {len(files)} changed file(s)..."
                )
                print(msg)
            results = run_checks(
                selected,
                changed_files=files,
                runner=effective_runner,
                ci=args.ci,
                quiet=args.quiet,
                repo_root=root,
            )
            for result in results:
                _report_result(result.name, result.ok)
                if not result.ok:
                    failed.append(result.name)

        if args.pytest_changed and not failed:
            for label, targets, target_cwd in (
                ("pytest-changed:root", root_targets, root),
                ("pytest-changed:backend", backend_targets, root / "apps" / "backend"),
            ):
                if not targets or failed:
                    continue
                pytest_suites_ran += 1
                cmd = [
                    sys.executable,
                    "-m",
                    "pytest",
                    *targets,
                    "-x",
                    "-q",
                    "--no-cov",
                    "-n",
                    "0",
                    "-o",
                    "addopts=",
                ]
                ok = effective_runner(cmd, str(target_cwd)) == 0
                _report_result(label, ok)
                if not ok:
                    failed.append(label)
    finally:
        if not had_external_ns:
            os.environ.pop("TEST_NAMESPACE", None)
            if runner is _default_runner and ran_pytest:
                from common.testing.db_isolation import (
                    drop_namespace_databases,
                    reap_orphaned_test_databases,
                )

                drop_namespace_databases(generated_ns)
                reap_orphaned_test_databases(ephemeral_only=True, repo_root=root)

    if failed:
        print(f"preflight: {len(failed)} gate(s) failed: {', '.join(failed)}")
        return 1
    if use_cache and fingerprint:
        _write_static_stamp(resolved_cache_file, fingerprint)
    if args.quiet:
        print(f"preflight: all {len(selected) + pytest_suites_ran} gates passed.")
    else:
        print("preflight: all relevant gates passed.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return run(argv)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
