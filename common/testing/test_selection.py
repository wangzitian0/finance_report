"""CLI over the test execution matrix (common/testing/matrix.py).

``--run`` runs pytest for a selection (#2912).
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from xml.sax.saxutils import escape

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from common.testing import matrix  # noqa: E402
from common.testing.provider_gate import read_provider_rate_limit  # noqa: E402


def _resolve_junit_path(
    explicit: Path | None,
    *,
    hook_artifacts_dir: str | None,
    stage: str | None,
    corpus: str | None,
) -> Path | None:
    if explicit is None and not hook_artifacts_dir:
        return None
    stem = (
        f"{stage}_{corpus}"
        if stage and corpus and corpus != "all"
        else (stage or "selection")
    )
    resolved = (
        Path(hook_artifacts_dir) / f"{stem}.junit.xml" if explicit is None else explicit
    )
    return resolved if resolved.is_absolute() else ROOT_DIR / resolved


def run_pytest(
    nodes: Sequence[str],
    marker: str,
    *,
    junit_path: Path | None = None,
    workers: int = 1,
    split_file: bool = False,
    options: Sequence[str] = (),
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> int:
    """Run ``python -m pytest`` in the repository root; return its exit code.

    Child env inherits parent env plus forced ``STRICT_E2E_GATES=1``: without
    it a rejected AI/OCR statement is a skip (#2914). ``workers > 1`` runs
    the nodes in that many pytest-xdist processes (#3241); one node is split
    only with ``split_file``. ``options`` are passed to pytest as they are.
    """
    flags = [
        "-v",
        "--tb=short",
        "-o",
        "addopts=",
        "-o",
        "asyncio_default_fixture_loop_scope=session",
        "-o",
        "asyncio_default_test_loop_scope=session",
        "-m",
        marker,
        "-p",
        "common.testing.test_timing",
    ]
    if workers > 1 and (len(nodes) > 1 or split_file):
        flags.extend(("--numprocesses", str(workers), "--maxschedchunk=1"))
    flags.extend(options)
    if junit_path is not None:
        resolved_junit = (
            junit_path if junit_path.is_absolute() else ROOT_DIR / junit_path
        )
        resolved_junit.parent.mkdir(parents=True, exist_ok=True)
        flags.append(f"--junitxml={resolved_junit}")
    argv = [sys.executable, "-m", "pytest", *nodes, *flags]
    env = {**os.environ, "STRICT_E2E_GATES": "1"}
    stop_event = threading.Event()
    started = time.monotonic()

    def _heartbeat() -> None:
        while not stop_event.wait(30.0):
            elapsed = int(time.monotonic() - started)
            print(
                f"[test-selection-heartbeat] marker={marker!r} elapsed={elapsed}s",
                flush=True,
            )

    heartbeat_thread = threading.Thread(target=_heartbeat, daemon=True)
    heartbeat_thread.start()
    try:
        return runner(argv, check=False, cwd=ROOT_DIR, env=env).returncode
    finally:
        stop_event.set()
        heartbeat_thread.join(timeout=1.0)


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--stage",
        required=True,
        help="Selection stage to emit (e.g. core_e2e).",
    )
    parser.add_argument(
        "--corpus",
        default="all",
        help="AI/OCR corpus selector when --stage=staging_ai_ocr (all, canary, audit_replay).",
    )
    parser.add_argument(
        "--run", action="store_true", help="Run pytest on the selection."
    )
    parser.add_argument(
        "--junit-path",
        type=Path,
        default=None,
        help="Optional path for --junitxml when --run executes (defaults to HOOK_ARTIFACTS_DIR when set).",
    )
    args = parser.parse_args(argv)

    selection = matrix.SELECTIONS.get(args.stage)
    if selection is None:
        known = ", ".join(sorted(matrix.SELECTIONS))
        print(
            f"ERROR: unknown selection stage {args.stage!r}; known stages: {known}",
            file=sys.stderr,
        )
        return 2

    if args.run:
        try:
            nodes, marker = matrix.stage_selection(args.stage, corpus=args.corpus)
        except ValueError as error:
            print(f"ERROR: {error}", file=sys.stderr)
            return 2
        junit_path = _resolve_junit_path(
            args.junit_path,
            hook_artifacts_dir=os.environ.get("HOOK_ARTIFACTS_DIR"),
            stage=args.stage,
            corpus=args.corpus if args.stage == matrix.STAGING_AI_OCR_STAGE else None,
        )
        if (
            args.stage == matrix.STAGING_AI_OCR_STAGE
            and args.corpus in {"canary", "audit_replay"}
            and (gate := read_provider_rate_limit()) is not None
        ):
            error_code = str(gate.get("error_code") or "provider_rate_limited")
            status_code = gate.get("status_code", 429)
            detail = (
                f"HTTP {status_code} {error_code}: {gate.get('detail', '')}".strip()
            )
            print(
                f"[test-selection] FAST-FAIL: skipping {args.stage}/{args.corpus} ({detail})",
                file=sys.stderr,
                flush=True,
            )
            if junit_path is not None:
                resolved_junit = (
                    junit_path if junit_path.is_absolute() else ROOT_DIR / junit_path
                )
                resolved_junit.parent.mkdir(parents=True, exist_ok=True)
                case_name = escape(f"{args.stage}_{args.corpus}_rate_limit_fast_fail")
                msg_attr = escape(detail)
                resolved_junit.write_text(
                    '<?xml version="1.0" encoding="utf-8"?>\n'
                    '<testsuites><testsuite name="pytest" tests="1" errors="0" failures="1" skipped="0">'
                    f'<testcase classname="common.testing.test_selection" name="{case_name}" time="0.0">'
                    f'<failure message="{msg_attr}">{msg_attr}</failure>'
                    "</testcase></testsuite></testsuites>\n",
                    encoding="utf-8",
                )
            return 1
        return run_pytest(
            nodes,
            marker,
            junit_path=junit_path,
            workers=matrix.stage_parallelism(args.stage),
            split_file=args.stage in matrix.SPLIT_FILE_STAGES,
            options=matrix.stage_pytest_options(args.stage),
            runner=runner,
        )

    nodes = (
        selection(args.corpus)
        if args.stage == matrix.STAGING_AI_OCR_STAGE
        else selection()
    )
    for node in nodes:
        print(node)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
