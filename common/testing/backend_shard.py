"""File-level least-duration split for the backend CI shards.

pytest-split balances test *items*, so every shard first imports and collects
the whole backend suite (~3,500 tests) only to keep one eighth of it. On a
2-core hosted runner under ``--cov-branch`` that collection alone took 40-60 s
per shard (#2050). This module assigns whole test *files* to shards with the
same seeded ``least_duration`` rule, so each shard passes pytest only its own
files and collects only those.

Every ``tests/**/test_*.py`` file under the backend root is assigned to exactly
one shard, which is a superset of what ``testpaths = ["tests"]`` plus
``python_files = ["test_*.py"]`` collects; marker deselection still happens in
pytest. Stdlib only: the workflow runs this before any dependency install.
"""

from __future__ import annotations

import argparse
import heapq
import json
import statistics
import sys
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

LEAST_DURATION = "least_duration"
TEST_FILE_GLOB = "test_*.py"


def discover_test_files(
    backend_root: Path,
    tests_dir: str = "tests",
    exclude_subdirs: Sequence[str] = (),
) -> list[str]:
    """Every pytest-collectable test file, as a backend-root-relative POSIX path."""
    root = backend_root / tests_dir
    excluded = frozenset(exclude_subdirs)
    return sorted(
        path.relative_to(backend_root).as_posix()
        for path in root.rglob(TEST_FILE_GLOB)
        if path.is_file()
        and "__pycache__" not in path.parts
        and not (
            excluded
            and len(path.relative_to(root).parts) > 1
            and path.relative_to(root).parts[0] in excluded
        )
    )


def file_durations(durations: Mapping[str, float]) -> dict[str, float]:
    """Sum a pytest-split node-id duration seed per test file."""
    totals: dict[str, float] = {}
    for node_id, seconds in durations.items():
        path = node_id.split("::", 1)[0]
        totals[path] = totals.get(path, 0.0) + float(seconds)
    return totals


def split_files(
    files: Iterable[str],
    durations: Mapping[str, float],
    splits: int,
    *,
    backend_root: Path | None = None,
) -> list[list[str]]:
    """Assign each file to the currently lightest shard, heaviest file first.

    A file absent from the seed weighs the median seeded file, or is weighted by
    file size when ``backend_root`` is given and the file has no seed entry.
    """
    if splits < 1:
        raise ValueError("splits must be at least 1")
    unique_files = sorted(set(files))
    per_file = file_durations(durations)
    seeded = [per_file[path] for path in unique_files if path in per_file]
    default = statistics.median(seeded) if seeded else 1.0

    def _fallback_weight(path: str) -> float:
        if backend_root is not None and not seeded:
            candidate = backend_root / path
            if candidate.is_file():
                return max(0.05, round(candidate.stat().st_size / 2000.0, 4))
        return default

    weight = {path: per_file.get(path, _fallback_weight(path)) for path in unique_files}

    heap = [(0.0, index) for index in range(splits)]
    groups: list[list[str]] = [[] for _ in range(splits)]
    for path in sorted(unique_files, key=lambda item: (-weight[item], item)):
        total, index = heapq.heappop(heap)
        groups[index].append(path)
        heapq.heappush(heap, (total + weight[path], index))
    return [sorted(group) for group in groups]


def _resolve_testcase_file(
    classname: str, backend_root: Path
) -> tuple[str, tuple[str, ...]] | None:
    parts = [part for part in classname.split(".") if part]
    for idx in range(len(parts), 0, -1):
        candidate = backend_root.joinpath(*parts[: idx - 1], f"{parts[idx - 1]}.py")
        if candidate.is_file():
            return candidate.relative_to(backend_root).as_posix(), tuple(parts[idx:])
    return None


def refresh_durations_from_junit(
    junit_dir: Path,
    backend_root: Path,
    *,
    existing_durations: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """Build sorted node-id durations from CI JUnit XML files for every discovered test file."""
    xml_paths = sorted(junit_dir.rglob("*.xml"))
    if not xml_paths:
        raise ValueError(f"No JUnit XML files found under {junit_dir}")

    measured: dict[str, float] = {}
    for xml_path in xml_paths:
        tree = ET.parse(xml_path)
        for case in tree.getroot().iter("testcase"):
            classname = (case.get("classname") or "").strip()
            test_name = (case.get("name") or "").strip()
            if not classname or not test_name:
                continue
            resolved = _resolve_testcase_file(classname, backend_root)
            if resolved is None:
                if classname.startswith("tests."):
                    raise ValueError(
                        f"Could not resolve JUnit classname '{classname}' under {backend_root}"
                    )
                continue
            rel_path, qualifiers = resolved
            node_id = "::".join((rel_path, *qualifiers, test_name))
            duration = max(0.001, round(float(case.get("time") or "0"), 4))
            previous = measured.get(node_id)
            if previous is None or duration > previous:
                measured[node_id] = duration

    represented_files = set(file_durations(measured))
    existing = existing_durations or {}
    for test_file in discover_test_files(backend_root):
        if test_file in represented_files:
            continue
        preserved = {
            k: float(v)
            for k, v in existing.items()
            if k.split("::", 1)[0] == test_file and float(v) > 0
        }
        if not preserved:
            raise ValueError(
                f"Missing JUnit testcases and existing duration seed for {test_file}"
            )
        measured.update(preserved)

    return dict(sorted(measured.items()))


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--splits", type=int, default=None)
    parser.add_argument("--group", type=int, default=None)
    parser.add_argument(
        "--splitting-algorithm", choices=[LEAST_DURATION], default=LEAST_DURATION
    )
    parser.add_argument("--durations-path", type=Path, required=True)
    parser.add_argument(
        "--backend-root",
        type=Path,
        default=Path.cwd(),
        help="Directory containing tests/ and the seed path (default: cwd).",
    )
    parser.add_argument(
        "--exclude-subdir",
        action="append",
        default=[],
        help="Immediate subdirectory under tests/ to exclude from sharded discovery.",
    )
    parser.add_argument(
        "--refresh-from-junit",
        type=Path,
        default=None,
        help="Refresh --durations-path from JUnit XML files under this directory.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    seed_path = args.durations_path
    if not seed_path.is_absolute():
        seed_path = args.backend_root / seed_path
    if args.refresh_from_junit is not None:
        existing = (
            json.loads(seed_path.read_text(encoding="utf-8"))
            if seed_path.is_file()
            else {}
        )
        refreshed = refresh_durations_from_junit(
            args.refresh_from_junit,
            args.backend_root,
            existing_durations=existing,
        )
        seed_path.parent.mkdir(parents=True, exist_ok=True)
        seed_path.write_text(
            json.dumps(refreshed, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(f"Refreshed {len(refreshed)} duration entries in {seed_path}")
        return 0
    if args.splits is None or args.group is None:
        print(
            "--splits and --group are required unless --refresh-from-junit is set",
            file=sys.stderr,
        )
        return 2
    if not 1 <= args.group <= args.splits:
        print(f"--group must be within 1..{args.splits}", file=sys.stderr)
        return 2
    durations = (
        json.loads(seed_path.read_text(encoding="utf-8")) if seed_path.is_file() else {}
    )
    files = discover_test_files(args.backend_root, exclude_subdirs=args.exclude_subdir)
    if not files:
        print(f"no {TEST_FILE_GLOB} files under {args.backend_root}", file=sys.stderr)
        return 1
    for path in split_files(
        files, durations, args.splits, backend_root=args.backend_root
    )[args.group - 1]:
        print(path)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
