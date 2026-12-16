"""Diff-aware pre-push verification dispatcher."""

from __future__ import annotations

import argparse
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


BACKEND_MANIFEST = "common/runtime/required-env.generated.json"
FRONTEND_MANIFEST = "apps/frontend/required-env.manifest.json"
BACKEND_MANIFEST_SOURCE = "apps/backend/src/config.py::Settings"
HOOK_ONLY_ENV_KEYS = frozenset(
    {
        "APP_URL",
        "TEST_USER_EMAIL",
        "TEST_USER_PASSWORD",
        "PROD_SMOKE_EMAIL",
        "PROD_SMOKE_PASSWORD",
    }
)
_DEPRECATED_ENV_NAMES: dict[str, str] = {
    "ENV": "ENVIRONMENT",
    "INFRA_ENVIRONMENT": "ENVIRONMENT",
    "APP_ENV": "ENVIRONMENT",
    "IMAGE_TAG": "SERVICE_VERSION",
    "SERVICE_NAME": "OTEL_SERVICE_NAME",
    "AI_PROVIDER": "LLM_PROVIDER",
    "AI_BASE_URL": "LLM_BASE_URL",
    "AI_API_KEY": "LLM_API_KEY",
    "ZAI_API_KEY": "LLM_API_KEY",
    "LARGE_MODEL": "LLM_LARGE_MODEL",
    "SMALL_MODEL": "LLM_SMALL_MODEL",
    "MULTIMODAL_MODEL": "LLM_MULTIMODAL_MODEL",
}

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
    "apps/frontend/openapi.json",
    "apps/frontend/src/lib/api-types.ts",
    "apps/frontend/src/lib/api-operations.ts",
    "common/platform/check_api_types.py",
    "common/meta/extension/generate_api_operations.py",
    "common/runtime/dev/compact_api_types.py",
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
            "common/runtime/required-env.generated.json",
            "runtime-hooks.manifest.json",
            ".env.example",
            ".env",
            ".env.*",
        ),
        "common.testing.preflight",
        "--gate",
        "env-manifests",
        why="config.py, env files, or a manifest changed: SDK manifest contract and deprecated-name checks must pass",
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
            "common/runtime/required-env.generated.json",
            "apps/backend/src/config.py",
            "apps/frontend/required-env.manifest.json",
        ),
        "common.testing.preflight",
        "--gate",
        "runtime-hooks-manifest",
        why="runtime-hooks.manifest.json changed: required hook cells (preview.post, staging.post, prod.post, scheduled_audit), env keys, and budgets must remain valid",
    ),
    Check(
        name="frontend-static",
        globs=(
            "apps/frontend/src/*",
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


def _exec_runner(argv: Sequence[str], cwd: str, *, quiet: bool = False) -> int:
    try:
        kwargs = (
            {"capture_output": True, "text": True, "errors": "replace"} if quiet else {}
        )
        proc = subprocess.run(
            list(argv),
            cwd=cwd,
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
) -> list[str]:
    return [python if part == PY else part for part in command]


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
        resolved_cmds = [tuple(_resolve(command, python)) for command in check.commands]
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


def check_env_manifest_contracts(
    repo_root: Path,
    *,
    frontend_manifest: Path | None = None,
) -> list[str]:
    """Validate backend/frontend env manifests via ``infra2_sdk.config`` and deprecated-key rules."""
    from infra2_sdk.config import EnvironmentManifest

    backend_path = repo_root / BACKEND_MANIFEST
    frontend_path = frontend_manifest or (repo_root / FRONTEND_MANIFEST)
    errors: list[str] = []

    backend_env = {**os.environ, "PYTHONPATH": str(repo_root / "apps" / "backend")}
    for cmd, env in (
        (
            [
                sys.executable,
                "-m",
                "infra2_sdk.config",
                "check",
                "src.config:Settings",
                "--source",
                BACKEND_MANIFEST_SOURCE,
                "--json",
                str(backend_path),
            ],
            backend_env,
        ),
        (
            [
                sys.executable,
                "-m",
                "infra2_sdk.config",
                "check-manifest",
                str(frontend_path),
                "--against",
                str(backend_path),
            ],
            os.environ,
        ),
    ):
        proc = subprocess.run(
            cmd,
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            errors.append(detail or f"{' '.join(cmd)} exited {proc.returncode}")

    for label, manifest_path in (
        (BACKEND_MANIFEST, backend_path),
        (str(frontend_path), frontend_path),
    ):
        if not manifest_path.exists():
            continue
        try:
            manifest = EnvironmentManifest.from_file(manifest_path)
        except (OSError, ValueError) as exc:
            errors.append(f"{label}: {exc}")
            continue
        for fld in manifest.fields:
            if replacement := _DEPRECATED_ENV_NAMES.get(fld.env):
                errors.append(f"{label}: {fld.env} is deprecated: use {replacement}")
    return errors


def _gate_env_manifests(repo_root: Path) -> int:
    errors = check_env_manifest_contracts(repo_root)
    if errors:
        print("ERROR: " + "\n".join(errors), file=sys.stderr)
        return 1
    print("[ENV-MANIFESTS] PASSED.")
    return 0


def runtime_hooks_gate_errors(
    hooks_manifest_path: Path | None = None,
    *,
    repo_root: Path | None = None,
) -> list[str]:
    """Return the app-specific problems of ``runtime-hooks.manifest.json``."""
    from infra2_sdk.config import EnvironmentManifest
    from infra2_sdk.delivery import CELL_POLICIES, RuntimeHooksManifest

    root = repo_root or REPO_ROOT
    path = hooks_manifest_path or (root / "runtime-hooks.manifest.json")
    try:
        hooks = RuntimeHooksManifest.from_file(path)
    except (OSError, ValueError) as error:
        return [f"runtime-hooks.manifest.json: {error}"]

    errors: list[str] = []
    if hooks.service != "finance_report/app":
        errors.append(
            f"runtime-hooks.manifest.json: expected service 'finance_report/app', got {hooks.service!r}"
        )
    required_cells = tuple(
        name
        for name, policy in CELL_POLICIES.items()
        if policy.owner == "app" and "running_service" in policy.capabilities
    )
    for cell_id in required_cells:
        if not any(cell_id in c.resolve_cells() for c in hooks.checks):
            errors.append(
                f"runtime-hooks.manifest.json: no check runs in cell {cell_id!r}"
            )

    known = set(HOOK_ONLY_ENV_KEYS)
    for rel in (BACKEND_MANIFEST, FRONTEND_MANIFEST):
        manifest = EnvironmentManifest.from_file(root / rel)
        known.update(f.env for f in manifest.fields)
    declared = [
        ("manifest", hooks.required_env, hooks.optional_env),
        *((check.id, check.required_env, check.optional_env) for check in hooks.checks),
    ]
    for owner, required, optional in declared:
        errors.extend(
            f"runtime-hooks.manifest.json: {owner!r} declares unknown env key {key!r}"
            for key in (*required, *optional)
            if key not in known
        )
    return errors


def _gate_runtime_hooks_manifest(repo_root: Path) -> int:
    errors = runtime_hooks_gate_errors(
        repo_root / "runtime-hooks.manifest.json",
        repo_root=repo_root,
    )
    if errors:
        print("ERROR: " + "\n".join(errors), file=sys.stderr)
        return 1
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "infra2_sdk.delivery",
            "doctor",
            "--cwd",
            str(repo_root),
            "--env-manifest",
            BACKEND_MANIFEST,
            "--hooks-manifest",
            "runtime-hooks.manifest.json",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout).strip()
        print(
            f"ERROR: infra2_sdk.delivery doctor failed: {msg}",
            file=sys.stderr,
        )
        return 1
    print("[RUNTIME-HOOKS-MANIFEST] PASSED.")
    return 0


_BUILTIN_GATES: dict[str, Callable[[Path], int]] = {
    "env-manifests": _gate_env_manifests,
    "skills-mirror": _gate_skills_mirror,
    "owner-reservation-pin": _gate_owner_reservation_pin,
    "runtime-hooks-manifest": _gate_runtime_hooks_manifest,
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
    if not selected:
        print("preflight: no relevant gates for the current diff.")
        return 0

    use_cache = (
        args.tier == "static"
        and not args.only
        and not args.all
        and args.changed is None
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

    failed: list[str] = []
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
            runner=effective_runner,
            ci=args.ci,
            quiet=args.quiet,
            repo_root=root,
        )
        for result in results:
            _report_result(result.name, result.ok)
            if not result.ok:
                failed.append(result.name)

    if failed:
        print(f"preflight: {len(failed)} gate(s) failed: {', '.join(failed)}")
        return 1
    if use_cache and fingerprint:
        _write_static_stamp(resolved_cache_file, fingerprint)
    if args.quiet:
        print(f"preflight: all {len(selected)} gates passed.")
    else:
        print("preflight: all relevant gates passed.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return run(argv)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
