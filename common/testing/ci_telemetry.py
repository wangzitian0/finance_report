"""Assemble ci.post telemetry artifact payloads and per-file JUnit summaries (#3215, #3327)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _read_json_or_none(path: Path | None) -> Any:
    if path is None or not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(
            f"::warning::ignoring unreadable telemetry JSON {path}: {exc}",
            file=sys.stderr,
        )
        return None


def _normalize_rel_test_path(raw: str, *, repo_root: Path | None = None) -> str | None:
    text = raw.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text:
        return None
    if text.startswith(("apps/backend/", "apps/frontend/", "tests/e2e/")):
        return text
    if text.startswith("tests/"):
        if repo_root is not None and (repo_root / "apps" / "backend" / text).is_file():
            return f"apps/backend/{text}"
        return f"apps/backend/{text}" if not text.startswith("tests/tooling/") else text
    if text.startswith("src/"):
        return f"apps/frontend/{text}"
    if text.endswith(".spec.ts"):
        if text.startswith("playwright/"):
            return f"apps/frontend/{text}"
        return f"apps/frontend/playwright/{text}"
    return None


def normalize_junit_testcase_file(
    classname: str,
    file_attr: str,
    *,
    repo_root: Path | None = None,
) -> str | None:
    """Resolve a JUnit `<testcase>` `file`/`classname` attribute to a repo-relative path."""
    if file_attr:
        resolved = _normalize_rel_test_path(file_attr, repo_root=repo_root)
        if resolved is not None:
            return resolved
    if classname:
        resolved = _normalize_rel_test_path(classname, repo_root=repo_root)
        if resolved is not None:
            return resolved
        parts = [p for p in classname.split(".") if p]
        if parts and parts[0] == "tests":
            for idx in range(len(parts), 1, -1):
                candidate = "/".join(parts[:idx]) + ".py"
                if parts[1] == "e2e":
                    if repo_root is None:
                        if parts[idx - 1].startswith("test_"):
                            return candidate
                    elif (repo_root / candidate).is_file():
                        return candidate
                else:
                    be_cand = f"apps/backend/{candidate}"
                    if repo_root is None:
                        if parts[idx - 1].startswith("test_"):
                            return be_cand
                    elif (repo_root / be_cand).is_file():
                        return be_cand
                    elif (repo_root / candidate).is_file():
                        return candidate
    return None


CORRUPT_XML_SENTINEL = "__corrupt_xml__"


def _record_corrupt_xml(counts: dict[str, dict[str, int]]) -> None:
    bucket = counts.setdefault(
        CORRUPT_XML_SENTINEL, {"passed": 0, "failed": 0, "skipped": 0, "errors": 0}
    )
    bucket["errors"] += 1


def _accumulate_case_outcome(
    counts: dict[str, dict[str, int]],
    key: str,
    case: ET.Element,
) -> None:
    bucket = counts.setdefault(
        key, {"passed": 0, "failed": 0, "skipped": 0, "errors": 0}
    )
    if case.find("failure") is not None:
        bucket["failed"] += 1
    elif case.find("error") is not None:
        bucket["errors"] += 1
    elif case.find("skipped") is not None:
        bucket["skipped"] += 1
    else:
        bucket["passed"] += 1


def _accumulate_junit_root(
    root: ET.Element,
    counts: dict[str, dict[str, int]],
    *,
    repo_root: Path | None = None,
) -> None:
    for case in root.iter("testcase"):
        rel_file = normalize_junit_testcase_file(
            case.get("classname") or "",
            case.get("file") or "",
            repo_root=repo_root,
        )
        if rel_file is None:
            continue
        _accumulate_case_outcome(counts, rel_file, case)


def _accumulate_junit_nodes(
    root: ET.Element,
    counts: dict[str, dict[str, int]],
    *,
    repo_root: Path | None = None,
) -> None:
    for case in root.iter("testcase"):
        rel_file = normalize_junit_testcase_file(
            case.get("classname") or "",
            case.get("file") or "",
            repo_root=repo_root,
        )
        raw_name = (case.get("name") or "").strip()
        if rel_file is None or not raw_name:
            continue
        _accumulate_case_outcome(counts, f"{rel_file}::{raw_name}", case)
        if "[" in raw_name:
            base_name = raw_name.split("[", 1)[0].strip()
            if base_name:
                _accumulate_case_outcome(counts, f"{rel_file}::{base_name}", case)


def _finalize_junit_counts(
    counts: dict[str, dict[str, int]],
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for rel_file, bucket in sorted(counts.items()):
        total = (
            bucket["passed"] + bucket["failed"] + bucket["skipped"] + bucket["errors"]
        )
        status = (
            "pass"
            if bucket["failed"] == 0
            and bucket["errors"] == 0
            and bucket["skipped"] == 0
            and bucket["passed"] > 0
            else "fail"
        )
        out[rel_file] = {
            **bucket,
            "total": total,
            "status": status,
        }
    return out


def _summarize_junit_paths(
    xml_paths: Sequence[Path],
    *,
    repo_root: Path | None = None,
    accumulator: Any,
) -> dict[str, dict[str, Any]]:
    counts: dict[str, dict[str, int]] = {}
    for path in sorted(xml_paths):
        if not path.is_file():
            continue
        try:
            tree = ET.parse(path)
        except (ET.ParseError, OSError) as exc:
            print(
                f"::warning::ignoring unreadable JUnit XML {path}: {exc}",
                file=sys.stderr,
            )
            _record_corrupt_xml(counts)
            continue
        accumulator(tree.getroot(), counts, repo_root=repo_root)
    return _finalize_junit_counts(counts)


def _summarize_junit_blobs(
    xml_blobs: Mapping[str, bytes],
    *,
    repo_root: Path | None = None,
    accumulator: Any,
) -> dict[str, dict[str, Any]]:
    counts: dict[str, dict[str, int]] = {}
    for name, raw in sorted(xml_blobs.items()):
        try:
            root = ET.fromstring(raw.decode("utf-8", errors="replace"))
        except ET.ParseError as exc:
            print(
                f"::warning::ignoring unreadable JUnit XML blob {name}: {exc}",
                file=sys.stderr,
            )
            _record_corrupt_xml(counts)
            continue
        accumulator(root, counts, repo_root=repo_root)
    return _finalize_junit_counts(counts)


def summarize_junit_files(
    xml_paths: Sequence[Path], *, repo_root: Path | None = None
) -> dict[str, dict[str, Any]]:
    """Aggregate pass/fail/skip/error counts per repo-relative test file from JUnit XMLs."""
    return _summarize_junit_paths(
        xml_paths, repo_root=repo_root, accumulator=_accumulate_junit_root
    )


def summarize_junit_nodes(
    xml_paths: Sequence[Path], *, repo_root: Path | None = None
) -> dict[str, dict[str, Any]]:
    """Aggregate pass/fail/skip/error counts per `file::test_name` node from JUnit XMLs."""
    return _summarize_junit_paths(
        xml_paths, repo_root=repo_root, accumulator=_accumulate_junit_nodes
    )


def summarize_junit_xml_bytes(
    xml_blobs: Mapping[str, bytes], *, repo_root: Path | None = None
) -> dict[str, dict[str, Any]]:
    """Aggregate pass/fail/skip/error counts per repo-relative test file from in-memory JUnit XMLs."""
    return _summarize_junit_blobs(
        xml_blobs, repo_root=repo_root, accumulator=_accumulate_junit_root
    )


def summarize_junit_xml_bytes_nodes(
    xml_blobs: Mapping[str, bytes], *, repo_root: Path | None = None
) -> dict[str, dict[str, Any]]:
    """Aggregate pass/fail/skip/error counts per `file::test_name` node from in-memory JUnit XMLs."""
    return _summarize_junit_blobs(
        xml_blobs, repo_root=repo_root, accumulator=_accumulate_junit_nodes
    )


def extract_backend_coverage(payload: Any) -> dict[str, Any] | None:
    """Normalize pytest/coverage.py JSON or summary JSON into compact metrics."""
    if not isinstance(payload, Mapping):
        return None
    raw = (
        payload.get("totals") if isinstance(payload.get("totals"), Mapping) else payload
    )
    if not isinstance(raw, Mapping) or "percent_covered" not in raw:
        return None
    try:
        return {
            "percent_covered": round(float(raw["percent_covered"]), 2),
            "covered_lines": int(raw.get("covered_lines") or 0),
            "num_statements": int(raw.get("num_statements") or 0),
            "missing_lines": int(raw.get("missing_lines") or 0),
        }
    except (TypeError, ValueError):
        return None


def extract_frontend_coverage(payload: Any) -> dict[str, float] | None:
    """Extract Vitest `json-summary` totals (`lines`, `statements`, `functions`, `branches`)."""
    if not isinstance(payload, Mapping):
        return None
    total = payload.get("total")
    if not isinstance(total, Mapping):
        return None
    keys = ("lines", "statements", "functions", "branches")
    extracted: dict[str, float] = {}
    for key in keys:
        entry = total.get(key)
        if not isinstance(entry, Mapping) or "pct" not in entry:
            return None
        try:
            extracted[f"{key}_pct"] = round(float(entry["pct"]), 2)
        except (TypeError, ValueError):
            return None
    return extracted


def extract_job_results(raw_needs: Any) -> dict[str, str]:
    """Normalize GitHub Actions `needs` JSON mapping into `{job_id: result}`."""
    if isinstance(raw_needs, str):
        if not raw_needs.strip():
            return {}
        try:
            raw_needs = json.loads(raw_needs)
        except ValueError as exc:
            print(
                f"::warning::ignoring invalid needs JSON: {exc}",
                file=sys.stderr,
            )
            return {}
    if not isinstance(raw_needs, Mapping):
        return {}
    results: dict[str, str] = {}
    for job_id, info in sorted(raw_needs.items()):
        if isinstance(info, Mapping):
            results[str(job_id)] = str(info.get("result") or "unknown")
        elif info is not None:
            results[str(job_id)] = str(info)
    return results


def extract_invariant_core(payload: Any) -> dict[str, Any] | None:
    """Normalize optional L3 invariant_core summary into `{status, ok, ...}`."""
    if not isinstance(payload, Mapping):
        return None
    raw_status = str(payload.get("status") or "").strip().lower()
    ok_flag = payload.get("ok")
    passed_val = payload.get("passed")
    total_val = payload.get("total")
    failed_val = payload.get("failed")
    errors_val = payload.get("errors")
    skipped_val = payload.get("skipped")
    files_covered = payload.get("files_covered")

    errors_int = (
        int(errors_val)
        if isinstance(errors_val, int) and not isinstance(errors_val, bool)
        else 0
    )

    if isinstance(ok_flag, bool):
        status = "pass" if ok_flag else "fail"
    elif isinstance(passed_val, bool):
        status = "pass" if passed_val else "fail"
    elif raw_status in {"pass", "passed", "success", "ok"}:
        status = "pass"
    elif raw_status in {"fail", "failed", "failure", "error"}:
        status = "fail"
    elif isinstance(failed_val, int) and not isinstance(failed_val, bool):
        total_int = (
            int(total_val)
            if isinstance(total_val, int) and not isinstance(total_val, bool)
            else 0
        )
        status = (
            "pass" if failed_val == 0 and errors_int == 0 and total_int > 0 else "fail"
        )
    else:
        return None

    out: dict[str, Any] = {"status": status, "ok": status == "pass"}
    for key, val in (
        ("passed", passed_val),
        ("total", total_val),
        ("failed", failed_val),
        ("skipped", skipped_val),
        ("errors", errors_val),
    ):
        if isinstance(val, int) and not isinstance(val, bool):
            out[key] = val
    if isinstance(files_covered, list):
        out["files_covered"] = [str(f) for f in files_covered]
    return out


def build_ci_telemetry_payload(
    *,
    sha: str,
    ref: str,
    event_name: str,
    run_id: str,
    run_url: str,
    timing: Any = None,
    backend_coverage: Any = None,
    frontend_coverage: Any = None,
    needs: Any = None,
    invariant_core: Any = None,
    test_files: Mapping[str, Any] | None = None,
    test_nodes: Mapping[str, Any] | None = None,
    generated_at_utc: str | None = None,
) -> dict[str, Any]:
    """Assemble the non-blocking `ci.post` telemetry document."""
    timestamp = generated_at_utc or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "schema_version": 1,
        "generated_at_utc": timestamp,
        "sha": sha,
        "ref": ref,
        "event_name": event_name,
        "run_id": run_id,
        "run_url": run_url,
        "timing": timing if isinstance(timing, Mapping) else None,
        "coverage": {
            "backend": extract_backend_coverage(backend_coverage),
            "frontend": extract_frontend_coverage(frontend_coverage),
        },
        "jobs": extract_job_results(needs),
        "invariant_core": extract_invariant_core(invariant_core),
        "test_files": dict(test_files) if isinstance(test_files, Mapping) else {},
        "test_nodes": dict(test_nodes) if isinstance(test_nodes, Mapping) else {},
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Assemble ci-post-telemetry.json from workflow artifacts"
    )
    parser.add_argument("--timing-json", type=Path, default=None)
    parser.add_argument("--backend-coverage-json", type=Path, default=None)
    parser.add_argument("--frontend-coverage-json", type=Path, default=None)
    parser.add_argument("--invariant-core-json", type=Path, default=None)
    parser.add_argument("--junit-dir", type=Path, default=None)
    parser.add_argument("--needs-json", default="")
    parser.add_argument("--needs-json-env", default="")
    parser.add_argument("--sha", required=True)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--event-name", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--run-url", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    needs_raw = args.needs_json
    if not needs_raw and args.needs_json_env:
        needs_raw = os.environ.get(args.needs_json_env, "")

    repo_root = Path(__file__).resolve().parents[2]
    test_files: dict[str, dict[str, Any]] = {}
    test_nodes: dict[str, dict[str, Any]] = {}
    if args.junit_dir is not None and args.junit_dir.is_dir():
        xml_paths = sorted(args.junit_dir.rglob("*.xml"))
        test_files = summarize_junit_files(xml_paths, repo_root=repo_root)
        test_nodes = summarize_junit_nodes(xml_paths, repo_root=repo_root)

    payload = build_ci_telemetry_payload(
        sha=args.sha,
        ref=args.ref,
        event_name=args.event_name,
        run_id=args.run_id,
        run_url=args.run_url,
        timing=_read_json_or_none(args.timing_json),
        backend_coverage=_read_json_or_none(args.backend_coverage_json),
        frontend_coverage=_read_json_or_none(args.frontend_coverage_json),
        needs=needs_raw,
        invariant_core=_read_json_or_none(args.invariant_core_json),
        test_files=test_files,
        test_nodes=test_nodes,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(f"Wrote CI telemetry JSON to {args.output}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
