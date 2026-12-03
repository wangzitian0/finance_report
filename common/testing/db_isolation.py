"""Test database namespace isolation, lease tracking, dirty-table detection, and orphan reaping."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

CACHE_DIR = Path.home() / ".cache" / "finance_report"
ACTIVE_NAMESPACES_FILE = CACHE_DIR / "active_namespaces.json"
MAX_POSTGRES_IDENTIFIER_LENGTH = 63
TEST_DB_PREFIX = "finance_report_test_"
MAX_NAMESPACE_LENGTH = MAX_POSTGRES_IDENTIFIER_LENGTH - len(TEST_DB_PREFIX)
_DB_IDENT_RE = re.compile(r"^[A-Za-z0-9_]+$")

_LEADING_SQL_COMMENT_RE = re.compile(r"^(?:\s|--[^\n]*(?:\n|$)|/\*[\s\S]*?\*/)+")
_LEADING_SQL_KEYWORD_RE = re.compile(r"^([A-Za-z]+)\b")
_CTE_WRITE_KEYWORD_RE = re.compile(r"\b(?:INSERT|UPDATE|DELETE|MERGE)\b", re.IGNORECASE)
_WRITE_STMT_PREFIXES = frozenset({"INSERT", "UPDATE", "DELETE", "TRUNCATE"})
_TABLE_EXTRACT_RE = re.compile(
    r"^(?:INSERT\s+INTO|UPDATE(?:\s+ONLY)?|DELETE\s+FROM(?:\s+ONLY)?|TRUNCATE(?:\s+TABLE)?(?:\s+ONLY)?)"
    r"\s+(?:[\"'`]?[a-zA-Z0-9_]+[\"'`]?\.)?[\"'`]?([a-zA-Z0-9_]+)[\"'`]?(?P<tail>.*)",
    re.IGNORECASE | re.DOTALL,
)


def is_droppable_test_db(name: str | None) -> bool:
    """Return True only when ``name`` carries the test database prefix.

    Session teardown drops only databases with the test prefix so an exported
    development ``DATABASE_URL`` without ``TEST_NAMESPACE`` is never dropped.
    """
    return bool(name) and name.startswith(TEST_DB_PREFIX.rstrip("_"))


def sanitize_namespace(name: str) -> str:
    """Normalize a branch, workspace, or namespace string to a lowercase SQL identifier segment."""
    if not name or not name.strip():
        raise ValueError(f"Invalid namespace '{name}'")
    safe = re.sub(r"[^a-z0-9_]", "_", name.lower())
    safe = re.sub(r"_+", "_", safe).strip("_")
    if not safe:
        raise ValueError(f"Invalid namespace '{name}'")
    return safe


def shorten_identifier(value: str, max_length: int, separator: str = "_") -> str:
    """Bound ``value`` to ``max_length`` using a deterministic 8-hex hash suffix when truncated."""
    if len(value) <= max_length:
        return value
    digest = hashlib.sha256(value.encode()).hexdigest()[:8]
    prefix_length = max_length - len(separator) - len(digest)
    if prefix_length < 1:
        raise ValueError(f"Identifier max_length too short: {max_length}")
    prefix = value[:prefix_length].rstrip("_-")
    return f"{prefix}{separator}{digest}"


def get_namespace(
    *,
    branch_name: str | None = None,
    workspace_id: str | None = None,
    run: Callable[..., Any] = subprocess.run,
    cwd_getter: Callable[[], Path] = Path.cwd,
) -> str:
    """Derive a bounded test namespace from env overrides, current git branch, or working tree path."""
    branch = branch_name if branch_name is not None else os.environ.get("BRANCH_NAME")
    workspace = workspace_id if workspace_id is not None else os.environ.get("WORKSPACE_ID")

    if branch:
        namespace = sanitize_namespace(branch)
        if workspace:
            try:
                namespace = f"{namespace}_{sanitize_namespace(workspace)}"
            except ValueError:
                pass
        return shorten_identifier(namespace, MAX_NAMESPACE_LENGTH, separator="_")

    try:
        result = run(
            ["git", "branch", "--show-current"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        git_branch = result.stdout.strip()
        if git_branch:
            namespace = sanitize_namespace(git_branch)
            path_hash = hashlib.sha256(str(cwd_getter().absolute()).encode()).hexdigest()[:8]
            return shorten_identifier(f"{namespace}_{path_hash}", MAX_NAMESPACE_LENGTH, separator="_")
    except Exception:  # noqa: BLE001
        pass

    path_hash = hashlib.sha256(str(cwd_getter().absolute()).encode()).hexdigest()[:8]
    return f"default_{path_hash}"


def get_test_db_name(namespace: str) -> str:
    """Return a <=63-character PostgreSQL test database name for ``namespace``."""
    safe_namespace = shorten_identifier(namespace, MAX_NAMESPACE_LENGTH, separator="_")
    return f"{TEST_DB_PREFIX}{safe_namespace}"


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


@contextmanager
def _namespace_lock(active_namespaces_file: Path, *, exclusive: bool) -> Iterator[None]:
    active_namespaces_file.parent.mkdir(parents=True, exist_ok=True)
    lock_path = active_namespaces_file.with_suffix(".lock")
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _load_namespace_leases(active_namespaces_file: Path = ACTIVE_NAMESPACES_FILE) -> dict[str, list[int]]:
    if not active_namespaces_file.exists():
        return {}
    try:
        raw = json.loads(active_namespaces_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if isinstance(raw, list):
        return {str(ns): [] for ns in raw if isinstance(ns, str) and ns}
    if not isinstance(raw, dict):
        return {}
    leases: dict[str, list[int]] = {}
    for ns, pids in raw.items():
        if not isinstance(ns, str) or not ns or not isinstance(pids, list):
            continue
        live = [int(p) for p in pids if isinstance(p, int) and _is_pid_alive(int(p))]
        if live:
            leases[ns] = sorted(set(live))
    return leases


def _save_namespace_leases(
    leases: dict[str, list[int]],
    active_namespaces_file: Path = ACTIVE_NAMESPACES_FILE,
    cache_dir: Path = CACHE_DIR,
) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    active_namespaces_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".active_namespaces_",
        suffix=".tmp",
        dir=str(active_namespaces_file.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(leases, fh, indent=2)
        os.replace(tmp_name, active_namespaces_file)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_active_namespaces(active_namespaces_file: Path = ACTIVE_NAMESPACES_FILE) -> list[str]:
    """Return sorted active namespaces whose holder PIDs are still alive."""
    if not active_namespaces_file.exists():
        return []
    with _namespace_lock(active_namespaces_file, exclusive=False):
        return sorted(_load_namespace_leases(active_namespaces_file))


def register_namespace(
    namespace: str,
    active_namespaces_file: Path = ACTIVE_NAMESPACES_FILE,
    cache_dir: Path = CACHE_DIR,
    *,
    pid: int | None = None,
) -> None:
    """Register a live-process lease for ``namespace`` under an exclusive file lock."""
    holder = os.getpid() if pid is None else pid
    cache_dir.mkdir(parents=True, exist_ok=True)
    with _namespace_lock(active_namespaces_file, exclusive=True):
        leases = _load_namespace_leases(active_namespaces_file)
        holders = set(leases.get(namespace, []))
        if holder not in holders:
            holders.add(holder)
            leases[namespace] = sorted(holders)
            _save_namespace_leases(leases, active_namespaces_file, cache_dir)


def unregister_namespace(
    namespace: str,
    active_namespaces_file: Path = ACTIVE_NAMESPACES_FILE,
    cache_dir: Path = CACHE_DIR,
    *,
    pid: int | None = None,
) -> None:
    """Remove the current process lease for ``namespace`` under an exclusive file lock."""
    holder = os.getpid() if pid is None else pid
    with _namespace_lock(active_namespaces_file, exclusive=True):
        leases = _load_namespace_leases(active_namespaces_file)
        if namespace not in leases:
            return
        remaining = [p for p in leases[namespace] if p != holder]
        if remaining:
            leases[namespace] = remaining
        else:
            leases.pop(namespace, None)
        _save_namespace_leases(leases, active_namespaces_file, cache_dir)


def extract_dirty_table(statement: str, known_tables: Collection[str] | None = None) -> str | None:
    """Return the lowercase dirty table name, ``'__ALL__'`` when unknown/multi-table, or ``None`` for reads."""
    cleaned = _LEADING_SQL_COMMENT_RE.sub("", statement)
    kw_match = _LEADING_SQL_KEYWORD_RE.match(cleaned)
    if kw_match is None:
        return None
    keyword = kw_match.group(1).upper()
    if keyword == "WITH":
        return "__ALL__" if _CTE_WRITE_KEYWORD_RE.search(cleaned) else None
    if keyword == "MERGE":
        return "__ALL__"
    if keyword not in _WRITE_STMT_PREFIXES:
        return None
    match = _TABLE_EXTRACT_RE.match(cleaned)
    if match is None:
        return "__ALL__"
    if keyword == "TRUNCATE" and re.match(r"^\s*,", match.group("tail")):
        return "__ALL__"
    table_name = match.group(1).lower()
    if known_tables is not None and table_name not in known_tables:
        return "__ALL__"
    return table_name


def _psql_connection_params(database_url: str | None = None) -> tuple[str, str, str, str]:
    raw_url = (database_url or os.environ.get("DATABASE_URL") or "").strip()
    if raw_url:
        parsed = urlparse(raw_url)
        return (
            parsed.hostname or "127.0.0.1",
            str(parsed.port or 5432),
            parsed.username or "postgres",
            parsed.password or "",
        )
    return "127.0.0.1", "55432", "postgres", ""


def _run_psql(
    sql: str,
    *,
    database_url: str | None = None,
    tuples_only: bool = False,
    timeout: float = 5.0,
) -> subprocess.CompletedProcess[str] | None:
    if not shutil.which("psql"):
        return None
    host, port, user, password = _psql_connection_params(database_url)
    env = {**os.environ, "PGCONNECT_TIMEOUT": "2"}
    if password:
        env["PGPASSWORD"] = password
    flags = ["-t", "-A"] if tuples_only else []
    cmd = ["psql", "-w", "-h", host, "-p", port, "-U", user, "-d", "postgres", *flags, "-c", sql]
    try:
        return subprocess.run(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def extract_namespace(db_name: str) -> str | None:
    """Extract the namespace portion from a ``finance_report_test_<ns>[_gwN]`` database name."""
    match = re.match(r"finance_report_test_([^_]+(?:_[^_]+)*?)(?:_gw\d+)?$", db_name)
    return match.group(1) if match else None


def is_live_ephemeral_pid(namespace: str | None) -> bool:
    """Return True if ``namespace`` encodes a live PID for an active preflight or mutation run."""
    if not namespace:
        return False
    match = re.fullmatch(r"(?:preflight|mutation)_(\d+)", namespace)
    return bool(match and _is_pid_alive(int(match.group(1))))


def is_ephemeral_db_name(db_name: str) -> bool:
    """Return True when ``db_name`` belongs to a temporary preflight, mutation, or planner run."""
    return db_name.startswith(
        (
            f"{TEST_DB_PREFIX}preflight_",
            f"{TEST_DB_PREFIX}mutation_",
            f"{TEST_DB_PREFIX}planner_seq_",
        )
    )


def active_worktree_db_names(repo_root: Path | None = None) -> set[str]:
    """Return base DB names (without ``_gwN``) belonging to checked-out git worktrees."""
    root = repo_root or Path(__file__).resolve().parents[2]
    if not (root / ".git").exists():
        return set()
    try:
        res = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if res.returncode != 0:
        return set()

    names: set[str] = set()
    cur_path: str | None = None
    cur_branch: str | None = None
    entries: list[tuple[Path, str | None]] = []
    for line in [*res.stdout.splitlines(), ""]:
        if not line.strip():
            if cur_path:
                entries.append((Path(cur_path), cur_branch))
            cur_path, cur_branch = None, None
        elif line.startswith("worktree "):
            cur_path = line.removeprefix("worktree ").strip()
        elif line.startswith("branch refs/heads/"):
            cur_branch = line.removeprefix("branch refs/heads/").strip()

    for wt_path, branch in entries:
        if not wt_path.exists() or not branch:
            continue
        try:
            safe = sanitize_namespace(branch)
        except ValueError:
            continue
        for candidate in (wt_path.resolve(), (wt_path / "apps" / "backend").resolve()):
            path_hash = hashlib.sha256(str(candidate).encode()).hexdigest()[:8]
            names.add(get_test_db_name(f"{safe}_{path_hash}"))
    return names


def _matches_active_worktree_db(db_name: str, worktree_dbs: set[str]) -> bool:
    if not worktree_dbs:
        return False
    if db_name in worktree_dbs:
        return True
    if "_gw" in db_name:
        prefix = db_name.rsplit("_gw", 1)[0]
        return any(wt_db[: len(prefix)] == prefix for wt_db in worktree_dbs if len(wt_db) >= len(prefix))
    return False


def list_test_databases(*, database_url: str | None = None) -> list[str]:
    """List all ``finance_report_test_*`` databases on the PostgreSQL server."""
    res = _run_psql(
        "SELECT datname FROM pg_database WHERE datname LIKE 'finance_report_test\\_%' ESCAPE '\\' ORDER BY datname;",
        database_url=database_url,
        tuples_only=True,
    )
    if res is None or res.returncode != 0:
        return []
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def list_active_databases(*, database_url: str | None = None) -> set[str]:
    """Return test database names that currently have at least one active backend connection."""
    res = _run_psql(
        "SELECT datname FROM pg_stat_database WHERE datname LIKE 'finance_report_test\\_%' ESCAPE '\\' AND numbackends > 0;",
        database_url=database_url,
        tuples_only=True,
    )
    if res is None or res.returncode != 0:
        return set()
    return {line.strip() for line in res.stdout.splitlines() if line.strip()}


def drop_database(
    db_name: str,
    *,
    dry_run: bool = False,
    database_url: str | None = None,
) -> bool:
    """Drop a single validated test database by name."""
    if not _DB_IDENT_RE.fullmatch(db_name) or not db_name.startswith(TEST_DB_PREFIX):
        return False
    if dry_run:
        return True
    res = _run_psql(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE);', database_url=database_url)
    return res is not None and res.returncode == 0


def drop_namespace_databases(namespace: str, *, database_url: str | None = None) -> int:
    """Drop ephemeral databases created for ``namespace`` (including ``_gw*`` workers)."""
    if not namespace or os.environ.get("KEEP_TEST_DB") == "1":
        return 0
    try:
        safe = sanitize_namespace(namespace)
    except ValueError:
        return 0
    prefix = get_test_db_name(safe)
    escaped = prefix.replace("\\", "\\\\").replace("_", "\\_")
    res = _run_psql(
        f"SELECT datname FROM pg_database WHERE datname = '{prefix}' OR datname LIKE '{escaped}\\_gw%' ESCAPE '\\';",
        database_url=database_url,
        tuples_only=True,
    )
    if res is None or res.returncode != 0:
        return 0
    dropped = 0
    for name in (line.strip() for line in res.stdout.splitlines() if line.strip()):
        if drop_database(name, database_url=database_url):
            dropped += 1
    return dropped


def reap_orphaned_test_databases(
    *,
    dry_run: bool = False,
    clean_all: bool = False,
    ephemeral_only: bool = False,
    repo_root: Path | None = None,
    database_url: str | None = None,
) -> tuple[int, int]:
    """Drop idle orphaned ``finance_report_test_*`` databases; return ``(reaped, total)``."""
    databases = list_test_databases(database_url=database_url)
    if not databases:
        return 0, 0
    if ephemeral_only and not any(is_ephemeral_db_name(db) for db in databases):
        return 0, len(databases)
    active_dbs = list_active_databases(database_url=database_url)
    active_namespaces = set(load_active_namespaces())
    worktree_dbs = set() if clean_all or ephemeral_only else active_worktree_db_names(repo_root)
    reaped = 0
    for db in databases:
        if db in active_dbs:
            continue
        if ephemeral_only and not is_ephemeral_db_name(db):
            continue
        if not clean_all:
            if _matches_active_worktree_db(db, worktree_dbs):
                continue
            ns = extract_namespace(db)
            if ns and (ns in active_namespaces or is_live_ephemeral_pid(ns)):
                continue
        if dry_run:
            print(f"[DRY RUN] Would drop: {db}")
            reaped += 1
        elif drop_database(db, database_url=database_url):
            print(f"Dropped: {db}")
            reaped += 1
    return reaped, len(databases)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for listing or reaping orphaned test databases."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="List databases without dropping")
    parser.add_argument("--all", action="store_true", help="Drop all idle test databases")
    args = parser.parse_args(argv)
    reaped, total = reap_orphaned_test_databases(dry_run=args.dry_run, clean_all=args.all)
    action = "Would drop" if args.dry_run else "Dropped"
    print(f"db_isolation: {action} {reaped}/{total} test database(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
