"""Generate the live, freshness-tracked finance_report quality dashboard.

Builds `site/board/index.html` and `site/board/data.json` from `infra2_sdk.delivery`
(`RuntimeHooksManifest`, `CELL_POLICIES`), repo SSOTs, and GitHub Actions telemetry.
"""

from __future__ import annotations

import argparse
import html
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from infra2_sdk.delivery import CELL_POLICIES, RuntimeHooksManifest
from infra2_sdk.http import create_http_client

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common.meta.base.user_case_proof import (  # noqa: E402
    LIVE_VERDICT_ORDER,
    DomainKind,
    LiveVerdict,
    evaluate_uc_live_verdict,
    summarize_domain_contracts,
    summarize_registry_contracts,
)
from common.testing.invariant_core import (  # noqa: E402
    ALL_INVARIANT_CORE_FILES,
    INVARIANT_CORE_PILLARS,
)

CORRUPT_XML_SENTINEL = "__corrupt_xml__"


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
        out[rel_file] = {**bucket, "total": total, "status": status}
    return out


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


USER_AGENT = "finance-report-quality-board/1.0"
GITHUB_API_BASE = "https://api.github.com"

UTC8 = timedelta(hours=8)
WARN_AUDIT_AGE_HOURS = 36.0
CRITICAL_AUDIT_AGE_HOURS = 72.0
WARN_CI_AGE_HOURS = 48.0
CRITICAL_CI_AGE_HOURS = 96.0

DEFAULT_FINANCE_REPO = "wangzitian0/finance_report"
DEFAULT_INFRA2_REPO = "wangzitian0/infra2"
DEFAULT_STAGING_HEALTH_URL = "https://report-staging.zitian.party/api/health"
DEFAULT_PROD_HEALTH_URL = "https://report.zitian.party/api/health"
RATCHET_POLICY_REL_PATH = Path("tests/fixtures/benchmarks/ratchet_policy.json")

_SCHEDULED_AUDIT_STAGE_PREFIX = f"stage-{CELL_POLICIES['scheduled_audit'].stage_id}-"
_STAGING_POST_STAGE_PREFIX = f"stage-{CELL_POLICIES['staging.post'].stage_id}-post-"
_PROD_STAGE_PREFIXES = (
    f"stage-{CELL_POLICIES['prod.post'].stage_id}-post-",
    f"stage-{CELL_POLICIES['prod.operation'].stage_id}-operation-",
)

HttpOpener = Callable[[urllib.request.Request, float], Any]


def default_opener(request: urllib.request.Request, timeout: float = 15.0) -> Any:
    """Default HTTP opener sentinel; `_fetch_bytes` routes default calls through `infra2_sdk.http.create_http_client`."""
    headers = {k: v for k, v in request.header_items()}
    with create_http_client(timeout=timeout, follow_redirects=False) as client:
        return client.request(request.get_method(), request.full_url, headers=headers)


def _github_headers(token: str) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"
    return headers


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def format_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_utc8(dt: datetime) -> str:
    return (dt.astimezone(UTC) + UTC8).strftime("%Y-%m-%d %H:%M:%S UTC+8")


def _fetch_bytes(
    url: str,
    *,
    headers: Mapping[str, str],
    opener: HttpOpener = default_opener,
    timeout: float = 15.0,
) -> tuple[int, dict[str, str], bytes]:
    if opener is default_opener:
        with create_http_client(timeout=timeout, follow_redirects=False) as client:
            resp = client.get(url, headers=dict(headers))
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location") or resp.headers.get("Location")
                if not location:
                    resp.raise_for_status()
                # Signed Azure blob / GitHub release redirect target rejects Authorization headers.
                stripped_headers = {
                    "User-Agent": headers.get("User-Agent", USER_AGENT)
                }
                resp = client.get(location, headers=stripped_headers)
            resp.raise_for_status()
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status_code), resp_headers, bytes(resp.content)

    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with opener(request, timeout) as resp:
            status = int(getattr(resp, "status", resp.getcode()))
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return status, resp_headers, resp.read()
    except urllib.error.HTTPError as err:
        if err.code in (301, 302, 303, 307, 308):
            location = err.headers.get("Location") if err.headers else None
            if not location:
                raise
            # Signed Azure blob / GitHub release redirect target rejects Authorization headers.
            stripped_headers = {"User-Agent": headers.get("User-Agent", USER_AGENT)}
            redirect_req = urllib.request.Request(
                location, headers=stripped_headers, method="GET"
            )
            with opener(redirect_req, timeout) as resp2:
                status2 = int(getattr(resp2, "status", resp2.getcode()))
                headers2 = {k.lower(): v for k, v in resp2.headers.items()}
                return status2, headers2, resp2.read()
        raise


def fetch_github_json(
    path: str,
    *,
    token: str = "",
    opener: HttpOpener = default_opener,
    timeout: float = 15.0,
) -> Any:
    url = path if path.startswith("http") else f"{GITHUB_API_BASE}{path}"
    _status, _headers, body = _fetch_bytes(
        url, headers=_github_headers(token), opener=opener, timeout=timeout
    )
    return json.loads(body.decode("utf-8"))


def download_artifact_files(
    archive_url: str,
    *,
    token: str = "",
    opener: HttpOpener = default_opener,
    timeout: float = 30.0,
) -> dict[str, bytes]:
    """Download a GitHub Actions artifact zip archive into `{member_name: raw_bytes}`."""
    _status, _headers, payload = _fetch_bytes(
        archive_url, headers=_github_headers(token), opener=opener, timeout=timeout
    )
    out: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(payload)) as zf:
        for info in zf.infolist():
            if not info.is_dir():
                out[info.filename] = zf.read(info.filename)
    return out


def expected_scheduled_audit_checks(manifest_path: Path) -> tuple[str, ...]:
    """Derive active `scheduled_audit` check IDs from `infra2_sdk.delivery.RuntimeHooksManifest`."""
    manifest = RuntimeHooksManifest.from_file(manifest_path)
    return tuple(
        c.id
        for c in manifest.checks
        if c.id != "smoke" and "scheduled_audit" in c.resolve_cells()
    )


_FAILED_JOB_RESULTS = frozenset(
    {"failure", "cancelled", "timed_out", "action_required"}
)


def _is_failing_junit_record(record: Any) -> bool:
    if not isinstance(record, Mapping):
        return False
    return (
        str(record.get("status") or "").strip().lower() == "fail"
        or int(record.get("failed") or 0) > 0
        or int(record.get("errors") or 0) > 0
        or int(record.get("skipped") or 0) > 0
    )


def _filter_fail_only_junit(results: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(results, Mapping):
        return {}
    return {k: v for k, v in results.items() if _is_failing_junit_record(v)}


def _is_audit_fresh(
    *,
    audit_age: Any,
    audit_latest: Any,
    runtime_health: Mapping[str, Mapping[str, Any]] | None,
    benchmark_ratchet: Mapping[str, Mapping[str, Any]] | None,
) -> bool:
    if not (
        isinstance(audit_age, (int, float))
        and not isinstance(audit_age, bool)
        and audit_age <= WARN_AUDIT_AGE_HOURS
    ):
        return False
    if not isinstance(audit_latest, Mapping):
        return False
    if str(audit_latest.get("status") or "").strip().lower() != "pass":
        return False

    staging_version = str(
        ((runtime_health or {}).get("staging") or {}).get("version") or ""
    ).strip()
    if staging_version and staging_version != "unknown":
        audit_version = str(audit_latest.get("version_ref") or "").strip()
        if (
            not audit_version
            or audit_version in ("unknown", "main")
            or audit_version != staging_version
        ):
            return False

    if isinstance(benchmark_ratchet, Mapping) and benchmark_ratchet:
        for entry in benchmark_ratchet.values():
            if (
                not isinstance(entry, Mapping)
                or entry.get("hard_invariant_ok") is not True
            ):
                return False
    else:
        oracles = audit_latest.get("oracle_summaries")
        if isinstance(oracles, Mapping):
            for summary in oracles.values():
                if not isinstance(summary, Mapping):
                    continue
                ratchet = summary.get("ratchet")
                if (
                    isinstance(ratchet, Mapping)
                    and ratchet.get("hard_invariant_ok") is not True
                ):
                    return False

    return True


def collect_user_cases(
    ssot_path: Path,
    *,
    ci_post: Mapping[str, Any] | None = None,
    scheduled_audit: Mapping[str, Any] | None = None,
    freshness: Mapping[str, Any] | None = None,
    runtime_health: Mapping[str, Mapping[str, Any]] | None = None,
    benchmark_ratchet: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate dual-axis Domain + UC contracts joined with live CI & audit JUnit truth."""
    data = json.loads(ssot_path.read_text(encoding="utf-8"))
    domains = data.get("domains", [])
    contract_rows = summarize_domain_contracts(domains)
    contract_totals = summarize_registry_contracts(domains)

    ci_latest = (ci_post or {}).get("latest")
    ci_file_results: Mapping[str, Any] = (
        ci_latest.get("test_files")
        if isinstance(ci_latest, Mapping)
        and isinstance(ci_latest.get("test_files"), Mapping)
        else {}
    )
    ci_node_results: Mapping[str, Any] = (
        ci_latest.get("test_nodes")
        if isinstance(ci_latest, Mapping)
        and isinstance(ci_latest.get("test_nodes"), Mapping)
        else {}
    )
    ci_age = (freshness or {}).get("ci_age_hours")
    ci_fresh = (
        isinstance(ci_age, (int, float))
        and not isinstance(ci_age, bool)
        and ci_age <= WARN_CI_AGE_HOURS
    )

    ci_run_failed = False
    if isinstance(ci_latest, Mapping):
        if bool(ci_latest.get("run_failed")):
            ci_run_failed = True
        elif any(
            str(v).strip().lower() in _FAILED_JOB_RESULTS
            for v in (ci_latest.get("jobs") or {}).values()
        ):
            ci_run_failed = True
        else:
            latest_run_id = str(ci_latest.get("run_id") or "")
            if latest_run_id:
                for mr in (ci_post or {}).get("recent_main_runs") or ():
                    if (
                        isinstance(mr, Mapping)
                        and str(mr.get("id") or "") == latest_run_id
                        and str(mr.get("conclusion") or "").strip().lower()
                        in _FAILED_JOB_RESULTS
                    ):
                        ci_run_failed = True
                        break
    if ci_run_failed:
        ci_fresh = False
        ci_file_results = _filter_fail_only_junit(ci_file_results)
        ci_node_results = _filter_fail_only_junit(ci_node_results)

    audit_latest = (scheduled_audit or {}).get("latest")
    e2e_file_results = (
        audit_latest.get("e2e_test_files")
        if isinstance(audit_latest, Mapping)
        and isinstance(audit_latest.get("e2e_test_files"), Mapping)
        else {}
    )
    e2e_node_results = (
        audit_latest.get("e2e_test_nodes")
        if isinstance(audit_latest, Mapping)
        and isinstance(audit_latest.get("e2e_test_nodes"), Mapping)
        else {}
    )
    benchmark_case_verdicts = (
        audit_latest.get("benchmark_case_verdicts")
        if isinstance(audit_latest, Mapping)
        and isinstance(audit_latest.get("benchmark_case_verdicts"), Mapping)
        else {}
    )
    audit_age = (freshness or {}).get("audit_age_hours")
    audit_fresh = _is_audit_fresh(
        audit_age=audit_age,
        audit_latest=audit_latest,
        runtime_health=runtime_health,
        benchmark_ratchet=benchmark_ratchet,
    )

    domains_out: list[dict[str, Any]] = []
    cases_out: list[dict[str, Any]] = []
    verdict_totals = {v.value: 0 for v in LIVE_VERDICT_ORDER}
    core_verdicts = {v.value: 0 for v in LIVE_VERDICT_ORDER}
    ref_counts: dict[str, int] = {
        "backend_test_ref": 0,
        "frontend_test_ref": 0,
        "e2e_test_ref": 0,
        "benchmark_cases": 0,
    }
    for domain, crow in zip(domains, contract_rows, strict=True):
        cases = domain.get("user_cases", [])
        dom_verdicts = {v.value: 0 for v in LIVE_VERDICT_ORDER}
        dom_core_pass = 0
        e2e_cnt = 0
        bench_cnt = 0
        for uc in cases:
            for field in ("backend_test_ref", "frontend_test_ref", "e2e_test_ref"):
                if uc.get(field):
                    ref_counts[field] += 1
            if uc.get("e2e_test_ref"):
                e2e_cnt += 1
            if uc.get("benchmark_cases"):
                ref_counts["benchmark_cases"] += 1
                bench_cnt += 1
            evaluated = evaluate_uc_live_verdict(
                uc,
                ci_file_results=ci_file_results,
                ci_fresh=ci_fresh,
                e2e_file_results=e2e_file_results,
                benchmark_case_verdicts=benchmark_case_verdicts,
                audit_fresh=audit_fresh,
                ci_node_results=ci_node_results,
                e2e_node_results=e2e_node_results,
            )
            verdict = evaluated["verdict"]
            dom_verdicts[verdict] += 1
            verdict_totals[verdict] += 1
            is_core = uc.get("level") == "core"
            if is_core:
                core_verdicts[verdict] += 1
                if verdict == LiveVerdict.PASS.value:
                    dom_core_pass += 1
            cases_out.append(
                {
                    "uc_id": str(uc["uc_id"]),
                    "name": str(uc.get("name") or ""),
                    "title": str(uc.get("title") or ""),
                    "driving_domain": str(uc.get("driving_domain") or domain["id"]),
                    "supporting_domains": list(uc.get("supporting_domains") or ()),
                    "level": str(uc.get("level") or "edge"),
                    "required_proof_mode": str(
                        uc.get("required_proof_mode") or "deterministic_e2e"
                    ),
                    "gap_issue": uc.get("gap_issue"),
                    **evaluated,
                }
            )
        domains_out.append(
            {
                **{
                    k: v
                    for k, v in crow.items()
                    if k not in {"READY", "PARTIAL", "GAP"}
                },
                "contract_statuses": {s: crow[s] for s in ("READY", "PARTIAL", "GAP")},
                **dom_verdicts,
                "core_pass": dom_core_pass,
                "e2e_linked": e2e_cnt,
                "benchmark_linked": bench_cnt,
                "invariant_pillars": list(domain.get("invariant_pillars") or ()),
            }
        )
    return {
        "version": str(data.get("version") or ""),
        "total": contract_totals["total"],
        "core_total": contract_totals["core"],
        "edge_total": contract_totals["edge"],
        "deterministic_e2e": contract_totals["deterministic_e2e"],
        "llm_semantic_e2e": contract_totals["llm_semantic_e2e"],
        "contract_statuses": {
            "READY": contract_totals["READY"],
            "PARTIAL": contract_totals["PARTIAL"],
            "GAP": contract_totals["GAP"],
        },
        "verdicts": verdict_totals,
        "core_verdicts": core_verdicts,
        "refs": ref_counts,
        "domains": domains_out,
        "cases": sorted(cases_out, key=lambda c: int(c["uc_id"].split("-")[1])),
    }


def _expected_domain_invariant_files(domain: Mapping[str, Any]) -> list[str]:
    dom_id = str(domain.get("id") or "")
    pillars = domain.get("invariant_pillars") or ()
    if pillars:
        expected = {
            path
            for pillar in pillars
            for path in INVARIANT_CORE_PILLARS.get(str(pillar), ())
        }
        return sorted(expected)
    prefix = f"apps/backend/tests/{dom_id}/"
    expected = {path for path in ALL_INVARIANT_CORE_FILES if path.startswith(prefix)}
    if dom_id == "advisor":
        expected.update(
            path
            for path in ALL_INVARIANT_CORE_FILES
            if path.startswith("apps/backend/tests/ai/")
        )
    return sorted(expected)


def build_domain_health_matrix(
    ssot_path: Path,
    *,
    user_cases: Mapping[str, Any],
    ci_post: Mapping[str, Any] | None,
    freshness: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build live Domain Health Matrix across all 11 canonical Domains."""
    raw = json.loads(ssot_path.read_text(encoding="utf-8"))
    dom_meta = {str(d["id"]): d for d in raw.get("domains", [])}

    ci_latest = (ci_post or {}).get("latest")
    ci_present = isinstance(ci_latest, Mapping)
    ci_age = (freshness or {}).get("ci_age_hours")
    ci_fresh = (
        isinstance(ci_age, (int, float))
        and not isinstance(ci_age, bool)
        and ci_age <= WARN_CI_AGE_HOURS
    )
    ic_latest = (
        ci_latest.get("invariant_core")
        if ci_present and isinstance(ci_latest.get("invariant_core"), Mapping)
        else {}
    )
    covered_set = {str(f) for f in (ic_latest.get("files_covered") or ())}
    test_files = (
        ci_latest.get("test_files")
        if ci_present and isinstance(ci_latest.get("test_files"), Mapping)
        else {}
    )

    domains_rows: list[dict[str, Any]] = []
    counts = {"PASS": 0, "DEGRADED": 0, "FAIL": 0}
    for dom_row in user_cases.get("domains") or ():
        dom_id = str(dom_row["id"])
        dom_kind = str(dom_row.get("kind") or DomainKind.BUSINESS.value)
        expected_files = _expected_domain_invariant_files(dom_meta.get(dom_id, dom_row))
        covered_n = 0
        failed_invariants: list[str] = []
        for path in expected_files:
            rel_backend = path.removeprefix("apps/backend/")
            rel_frontend = path.removeprefix("apps/frontend/")
            if (
                path in covered_set
                or rel_backend in covered_set
                or rel_frontend in covered_set
            ):
                covered_n += 1
            file_rec = test_files.get(path)
            if isinstance(file_rec, Mapping) and file_rec.get("status") == "fail":
                failed_invariants.append(path)

        uc_total = int(dom_row.get("total") or 0)
        uc_pass = int(dom_row.get("PASS") or 0)
        uc_fail = int(dom_row.get("FAIL") or 0)
        uc_stale = int(dom_row.get("STALE") or 0)
        uc_gap = int(dom_row.get("GAP") or 0)
        truth_pct = round(100.0 * uc_pass / uc_total, 1) if uc_total > 0 else None

        ic_global_fail = bool(
            ci_present
            and ic_latest
            and ic_latest.get("ok") is False
            and expected_files
            and not test_files
        )
        if uc_fail > 0 or failed_invariants or ic_global_fail:
            health = "FAIL"
        elif (
            not ci_present
            or not ci_fresh
            or (expected_files and covered_n < len(expected_files))
            or uc_stale > 0
            or uc_gap > 0
        ):
            health = "DEGRADED"
        else:
            health = "PASS"

        counts[health] += 1
        entry: dict[str, Any] = {
            "id": dom_id,
            "name": str(dom_row.get("name") or ""),
            "kind": dom_kind,
            "invariant_covered": covered_n,
            "invariant_expected": len(expected_files),
            "uc_total": uc_total,
            "core_total": int(dom_row.get("core") or 0),
            "uc_pass": uc_pass,
            "uc_fail": uc_fail,
            "uc_stale": uc_stale,
            "uc_gap": uc_gap,
            "truth_pct": truth_pct,
            "health": health,
        }
        if dom_id == "platform" and ci_present:
            entry["ci_execution_seconds"] = ci_latest.get("execution_seconds")
            entry["ci_budget_seconds"] = ci_latest.get("budget_seconds")
            entry["ci_budget_state"] = ci_latest.get("budget_state")
        domains_rows.append(entry)

    return {
        "total_domains": len(domains_rows),
        "counts": counts,
        "domains": domains_rows,
    }


def probe_runtime_health(
    url: str,
    *,
    label: str,
    opener: HttpOpener = default_opener,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Read-only probe of `/api/health`; never suppresses errors."""
    started = time.monotonic()
    try:
        status_code, _headers, raw = _fetch_bytes(
            url, headers={"User-Agent": USER_AGENT}, opener=opener, timeout=timeout
        )
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        payload = json.loads(raw.decode("utf-8"))
        raw_checks = payload.get("checks") or {}
        raw_advisory = payload.get("advisory_checks") or {}
        checks_out: dict[str, dict[str, Any]] = {}
        for is_required, source_map in ((True, raw_checks), (False, raw_advisory)):
            if not isinstance(source_map, Mapping):
                continue
            for name, entry in sorted(source_map.items()):
                if isinstance(entry, Mapping):
                    raw_status = entry.get("status")
                    if raw_status is None and isinstance(entry.get("ok"), bool):
                        raw_status = "present" if entry["ok"] else "absent"
                    checks_out[str(name)] = {
                        "status": str(raw_status or "unknown"),
                        "required": bool(entry.get("required", is_required)),
                        "detail": str(entry.get("detail") or "")[:180],
                        "duration_ms": round(float(entry.get("duration_ms") or 0.0), 1),
                    }
        return {
            "env": label,
            "url": url,
            "reachable": True,
            "http_status": status_code,
            "status": str(payload.get("status") or "unknown"),
            "version": str(payload.get("version") or "unknown"),
            "timestamp": str(payload.get("timestamp") or ""),
            "latency_ms": latency_ms,
            "checks": checks_out,
            "reasons": list(payload.get("reasons") or ()),
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001 - network/HTTP/JSON failures surface honestly
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        return {
            "env": label,
            "url": url,
            "reachable": False,
            "http_status": None,
            "status": "error",
            "version": "unknown",
            "timestamp": "",
            "latency_ms": latency_ms,
            "checks": {},
            "reasons": [],
            "error": f"{type(exc).__name__}: {exc}",
        }


def collect_ci_post(
    repo: str,
    *,
    token: str = "",
    opener: HttpOpener = default_opener,
    limit: int = 15,
) -> dict[str, Any]:
    """Collect recent `ci-post-telemetry` artifacts and fallback `main` CI run summaries."""
    runs: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        main_artifacts: list[dict[str, Any]] = []
        for page in range(1, 11):
            listing = fetch_github_json(
                f"/repos/{repo}/actions/artifacts?name=ci-post-telemetry&per_page=100&page={page}",
                token=token,
                opener=opener,
            )
            raw_page = listing.get("artifacts") or ()
            if not raw_page:
                break
            for art in raw_page:
                if art.get("expired"):
                    continue
                if (art.get("workflow_run") or {}).get("head_branch") in (None, "main"):
                    main_artifacts.append(art)
            if len(main_artifacts) >= limit or len(raw_page) < 100:
                break
        selected = main_artifacts[:limit]
        for art in selected:
            try:
                files = download_artifact_files(
                    str(art["archive_download_url"]), token=token, opener=opener
                )
                raw = files.get("ci-post-telemetry.json")
                if raw is None:
                    raw = next(
                        (v for k, v in files.items() if k.endswith(".json")), None
                    )
                if raw is None:
                    continue
                payload = json.loads(raw.decode("utf-8"))
                timing = payload.get("timing") or {}
                budget = timing.get("budget") or {}
                cov = payload.get("coverage") or {}
                runs.append(
                    {
                        "run_id": str(
                            payload.get("run_id")
                            or (art.get("workflow_run") or {}).get("id")
                            or ""
                        ),
                        "run_url": str(payload.get("run_url") or ""),
                        "sha": str(payload.get("sha") or "")[:7],
                        "ref": str(payload.get("ref") or ""),
                        "generated_at_utc": str(
                            payload.get("generated_at_utc")
                            or art.get("created_at")
                            or ""
                        ),
                        "execution_seconds": timing.get("execution_seconds"),
                        "budget_seconds": budget.get("budget_seconds"),
                        "budget_state": budget.get("state"),
                        "backend": cov.get("backend"),
                        "frontend": cov.get("frontend"),
                        "jobs": payload.get("jobs") or {},
                        "invariant_core": payload.get("invariant_core"),
                        "test_files": (
                            dict(payload["test_files"])
                            if isinstance(payload.get("test_files"), Mapping)
                            else {}
                        ),
                        "test_nodes": (
                            dict(payload["test_nodes"])
                            if isinstance(payload.get("test_nodes"), Mapping)
                            else {}
                        ),
                    }
                )
            except Exception as exc:  # noqa: BLE001 - continue collecting remaining runs
                errors.append(f"artifact {art.get('id')}: {type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"ci-post-telemetry listing failed: {type(exc).__name__}: {exc}")

    recent_main_runs: list[dict[str, Any]] = []
    try:
        wf = fetch_github_json(
            f"/repos/{repo}/actions/workflows/ci.yml/runs?branch=main&status=completed&per_page=8",
            token=token,
            opener=opener,
        )
        for r in wf.get("workflow_runs") or ():
            recent_main_runs.append(
                {
                    "id": str(r.get("id") or ""),
                    "sha": str(r.get("head_sha") or "")[:7],
                    "conclusion": str(r.get("conclusion") or "unknown"),
                    "created_at": str(r.get("created_at") or ""),
                    "updated_at": str(r.get("updated_at") or ""),
                    "url": str(r.get("html_url") or ""),
                }
            )
    except Exception as exc:  # noqa: BLE001
        errors.append(f"ci.yml runs query failed: {type(exc).__name__}: {exc}")

    main_conclusions = {
        r["id"]: r["conclusion"].lower() for r in recent_main_runs if r.get("id")
    }
    for run_entry in runs:
        run_conclusion = main_conclusions.get(str(run_entry.get("run_id") or ""), "")
        has_failed_job = any(
            str(v).strip().lower() in _FAILED_JOB_RESULTS
            for v in (run_entry.get("jobs") or {}).values()
        )
        run_failed = has_failed_job or (run_conclusion in _FAILED_JOB_RESULTS)
        run_entry["run_failed"] = run_failed
        if run_failed:
            run_entry["test_files"] = _filter_fail_only_junit(
                run_entry.get("test_files")
            )
            run_entry["test_nodes"] = _filter_fail_only_junit(
                run_entry.get("test_nodes")
            )

    latest_ts = runs[0]["generated_at_utc"] if runs else None
    return {
        "repo": repo,
        "artifacts_count": len(runs),
        "latest_at_utc": latest_ts,
        "latest": runs[0] if runs else None,
        "runs": runs,
        "recent_main_runs": recent_main_runs,
        "errors": errors,
    }


def _find_finance_audit_entry(
    audit_json: Mapping[str, Any],
) -> Mapping[str, Any] | None:
    for item in audit_json.get("scheduled_audit_results") or ():
        if isinstance(item, Mapping) and item.get("service") == "finance_report/app":
            return item
    return None


def collect_scheduled_audit(
    infra2_repo: str,
    *,
    expected_checks: Sequence[str],
    token: str = "",
    opener: HttpOpener = default_opener,
    limit: int = 7,
) -> dict[str, Any]:
    """Collect recent `scheduled-audit-results` artifacts and stage records from `infra2`."""
    runs: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        listing = fetch_github_json(
            f"/repos/{infra2_repo}/actions/artifacts?name=scheduled-audit-results&per_page=15",
            token=token,
            opener=opener,
        )
        artifacts = [
            a for a in (listing.get("artifacts") or ()) if not a.get("expired")
        ][:limit]
        for art in artifacts:
            wf_run = art.get("workflow_run") or {}
            run_id = str(wf_run.get("id") or "")
            run_url = (
                f"https://github.com/{infra2_repo}/actions/runs/{run_id}"
                if run_id
                else ""
            )
            try:
                files = download_artifact_files(
                    str(art["archive_download_url"]), token=token, opener=opener
                )
                raw_result = files.get("scheduled-audit-result.json")
                if raw_result is None:
                    for fname, fbytes in sorted(files.items()):
                        if fname.endswith("/scheduled-audit-result.json"):
                            raw_result = fbytes
                            break
                audit_payload = (
                    json.loads(raw_result.decode("utf-8")) if raw_result else {}
                )
                guard_report = None
                raw_guard = files.get("deploy-guard-audit-report.json")
                if raw_guard is None:
                    for fname, fbytes in sorted(files.items()):
                        if fname.endswith("/deploy-guard-audit-report.json"):
                            raw_guard = fbytes
                            break
                if raw_guard:
                    try:
                        guard_report = json.loads(raw_guard.decode("utf-8"))
                    except ValueError:
                        guard_report = None
                entry = _find_finance_audit_entry(audit_payload) or {}
                raw_checks = [
                    {
                        "name": str(c.get("name") or ""),
                        "ok": False if c.get("skipped") else bool(c.get("ok")),
                        "skipped": bool(c.get("skipped")),
                        "seconds": round(float(c.get("seconds") or 0.0), 2),
                        "detail": str(c.get("detail") or "")[:200],
                    }
                    for c in (entry.get("checks") or ())
                    if isinstance(c, Mapping)
                ]
                if not raw_checks and isinstance(guard_report, Mapping):
                    for gc in guard_report.get("checks") or ():
                        if (
                            isinstance(gc, Mapping)
                            and str(gc.get("name") or "") in expected_checks
                        ):
                            raw_checks.append(
                                {
                                    "name": str(gc["name"]),
                                    "ok": gc.get("outcome") == "pass",
                                    "skipped": gc.get("outcome") == "skipped",
                                    "seconds": round(
                                        float(gc.get("seconds") or 0.0), 2
                                    ),
                                    "detail": str(gc.get("detail") or "")[:200],
                                }
                            )
                oracle_summaries = dict(entry.get("oracle_summaries") or {})
                junit_blobs: dict[str, bytes] = {}
                for fname, raw_bytes in sorted(files.items()):
                    if (
                        "finance_report_app/" in fname
                        and fname.endswith(".json")
                        and "summary" in Path(fname).name
                    ):
                        stem = Path(fname).stem
                        if stem not in oracle_summaries:
                            try:
                                oracle_summaries[stem] = json.loads(
                                    raw_bytes.decode("utf-8")
                                )
                            except ValueError:
                                pass
                    elif "finance_report_app/" in fname and fname.endswith(".xml"):
                        junit_blobs[fname] = raw_bytes
                e2e_test_files = (
                    summarize_junit_xml_bytes(junit_blobs, repo_root=REPO_ROOT)
                    if junit_blobs
                    else {}
                )
                e2e_test_nodes = (
                    summarize_junit_xml_bytes_nodes(junit_blobs, repo_root=REPO_ROOT)
                    if junit_blobs
                    else {}
                )
                benchmark_case_verdicts: dict[str, str] = {}
                scen_sum = oracle_summaries.get("financial_scenario_benchmark_summary")
                if isinstance(scen_sum, Mapping) and isinstance(
                    scen_sum.get("case_verdicts"), Mapping
                ):
                    benchmark_case_verdicts = {
                        str(k).removeprefix("case_"): str(v).upper()
                        for k, v in scen_sum["case_verdicts"].items()
                    }
                else:
                    raw_scen_bytes = files.get(
                        "finance_report_app/financial_scenario_benchmark.json"
                    )
                    if raw_scen_bytes is None:
                        for fname, fbytes in sorted(files.items()):
                            if fname.endswith(
                                "/finance_report_app/financial_scenario_benchmark.json"
                            ):
                                raw_scen_bytes = fbytes
                                break
                    if raw_scen_bytes is not None:
                        try:
                            raw_scen = json.loads(raw_scen_bytes.decode("utf-8"))
                            for res in raw_scen.get("results") or ():
                                if isinstance(res, Mapping) and res.get("case_id"):
                                    cid = str(res["case_id"]).removeprefix("case_")
                                    st = str(res.get("status") or "UNKNOWN").upper()
                                    benchmark_case_verdicts[cid] = (
                                        "PASS"
                                        if st == "PASSED"
                                        else (
                                            "FAIL"
                                            if st
                                            in {"FAIL", "FAILED", "ERROR", "SKIPPED"}
                                            else st
                                        )
                                    )
                        except ValueError:
                            pass
                stage_record_status: str | None = None
                if run_id:
                    try:
                        run_arts = fetch_github_json(
                            f"/repos/{infra2_repo}/actions/runs/{run_id}/artifacts",
                            token=token,
                            opener=opener,
                        )
                        for ra in run_arts.get("artifacts") or ():
                            if str(ra.get("name") or "").startswith(
                                _SCHEDULED_AUDIT_STAGE_PREFIX
                            ) and not ra.get("expired"):
                                rec_files = download_artifact_files(
                                    str(ra["archive_download_url"]),
                                    token=token,
                                    opener=opener,
                                )
                                first_rec = next(iter(rec_files.values()), None)
                                if first_rec:
                                    rec_json = json.loads(first_rec.decode("utf-8"))
                                    stage_record_status = str(
                                        rec_json.get("verdict") or ""
                                    )
                                break
                    except Exception:  # noqa: BLE001 - stage record is supplemental here
                        pass

                completed_names = {
                    c["name"]
                    for c in raw_checks
                    if c["name"] and c.get("ok") is True and not c.get("skipped")
                }
                expected_set = set(expected_checks)
                completed_count = (
                    len(completed_names & expected_set)
                    if expected_set
                    else len(completed_names)
                )
                runs.append(
                    {
                        "run_id": run_id,
                        "run_url": run_url,
                        "created_at": str(art.get("created_at") or ""),
                        "version_ref": str(entry.get("version_ref") or "unknown"),
                        "status": str(entry.get("status") or "unknown"),
                        "summary": str(entry.get("summary") or "")[:240],
                        "duration_seconds": entry.get("duration_seconds"),
                        "completed_checks": completed_count,
                        "expected_checks": len(expected_checks),
                        "checks": raw_checks,
                        "oracle_summaries": oracle_summaries,
                        "e2e_test_files": e2e_test_files,
                        "e2e_test_nodes": e2e_test_nodes,
                        "benchmark_case_verdicts": benchmark_case_verdicts,
                        "stage_record_verdict": stage_record_status,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"artifact {art.get('id')}: {type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001
        errors.append(
            f"scheduled-audit-results listing failed: {type(exc).__name__}: {exc}"
        )

    latest = runs[0] if runs else None
    completed = int(latest["completed_checks"]) if latest else 0
    expected = len(expected_checks)
    ratio = round(completed / expected, 4) if expected > 0 else 0.0
    return {
        "repo": infra2_repo,
        "expected_check_ids": list(expected_checks),
        "artifacts_count": len(runs),
        "latest_at_utc": latest["created_at"] if latest else None,
        "completeness": {
            "completed": completed,
            "expected": expected,
            "ratio": ratio,
        },
        "latest": latest,
        "runs": runs,
        "errors": errors,
    }


def _extract_finance_stage_record(
    artifact_name: str,
    rec: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Return a stage record only when it belongs to `finance_report`."""
    owner_fields = [
        str(rec.get(k) or "").strip() for k in ("service", "app", "repo") if rec.get(k)
    ]
    if owner_fields and not any("finance_report" in val for val in owner_fields):
        return None

    fr_checks = [
        c
        for c in (rec.get("checks") or ())
        if isinstance(c, Mapping) and "finance_report" in str(c.get("name") or "")
    ]
    units = [str(u) for u in (rec.get("units") or ())]
    has_fr_unit = any("finance_report" in u for u in units)
    if not owner_fields and not fr_checks and not has_fr_unit:
        return None

    subject = str(rec.get("subject") or "")
    verdict = str(rec.get("verdict") or "")
    if fr_checks:
        verdict = "pass" if all(bool(c.get("ok")) for c in fr_checks) else "fail"
        for c in fr_checks:
            detail = str(c.get("detail") or "")
            m = re.match(r"^\[([^\]]+)\]", detail)
            if m:
                subject = f"tag:{m.group(1)}"
                break

    return {
        "artifact_name": artifact_name,
        "env": str(rec.get("env") or ""),
        "subject": subject,
        "verdict": verdict,
        "finished_at": str(rec.get("finished_at") or ""),
        "run_url": str(rec.get("run_url") or ""),
    }


def _latest_stage_record_for(
    infra2_repo: str,
    *,
    prefix: str | Sequence[str],
    token: str,
    opener: HttpOpener,
) -> dict[str, Any] | None:
    prefixes = (prefix,) if isinstance(prefix, str) else tuple(prefix)
    try:
        wf = fetch_github_json(
            f"/repos/{infra2_repo}/actions/workflows/reconcile-iac-inputs.yml/runs?status=completed&per_page=20",
            token=token,
            opener=opener,
        )
        for run in wf.get("workflow_runs") or ():
            rid = str(run.get("id") or "")
            arts = fetch_github_json(
                f"/repos/{infra2_repo}/actions/runs/{rid}/artifacts",
                token=token,
                opener=opener,
            )
            artifacts = arts.get("artifacts") or ()
            for candidate_prefix in prefixes:
                for art in artifacts:
                    art_name = str(art.get("name") or "")
                    if art_name.startswith(candidate_prefix) and not art.get("expired"):
                        files = download_artifact_files(
                            str(art["archive_download_url"]),
                            token=token,
                            opener=opener,
                        )
                        first = next(iter(files.values()), None)
                        if not first:
                            continue
                        rec = json.loads(first.decode("utf-8"))
                        extracted = _extract_finance_stage_record(art_name, rec)
                        if extracted is not None:
                            return extracted
    except Exception:  # noqa: BLE001
        return None
    return None


def compute_freshness(
    *,
    now: datetime,
    ci_post: Mapping[str, Any],
    scheduled_audit: Mapping[str, Any],
    runtime_health: Mapping[str, Mapping[str, Any]],
    benchmark_ratchet: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute strict `FRESH` / `STALE_WARN` / `STALE_CRITICAL` verdict (never green while empty)."""
    critical_reasons: list[str] = []
    warn_reasons: list[str] = []

    comp = scheduled_audit.get("completeness") or {}
    completed = int(comp.get("completed") or 0)
    expected = int(comp.get("expected") or 0)
    audit_count = int(scheduled_audit.get("artifacts_count") or 0)
    audit_dt = parse_iso_utc(scheduled_audit.get("latest_at_utc"))
    audit_age_hours = (
        round((now - audit_dt).total_seconds() / 3600.0, 2) if audit_dt else None
    )

    if expected <= 0:
        critical_reasons.append(
            "No scheduled_audit checks declared in manifest (0 expected)"
        )
    if audit_count <= 0:
        critical_reasons.append("No scheduled-audit-results artifacts available")
    elif completed <= 0:
        critical_reasons.append(f"Latest scheduled_audit completed 0/{expected} checks")
    elif completed < expected:
        warn_reasons.append(
            f"Partial scheduled_audit completeness: {completed}/{expected}"
        )

    if audit_dt is None and audit_count > 0:
        critical_reasons.append("Latest scheduled_audit timestamp is unparseable")
    elif audit_age_hours is not None:
        if audit_age_hours > CRITICAL_AUDIT_AGE_HOURS:
            critical_reasons.append(
                f"Latest scheduled_audit is {audit_age_hours:.1f}h old (> {CRITICAL_AUDIT_AGE_HOURS:.0f}h)"
            )
        elif audit_age_hours > WARN_AUDIT_AGE_HOURS:
            warn_reasons.append(
                f"Latest scheduled_audit is {audit_age_hours:.1f}h old (> {WARN_AUDIT_AGE_HOURS:.0f}h)"
            )

    ci_count = int(ci_post.get("artifacts_count") or 0)
    ci_dt = parse_iso_utc(ci_post.get("latest_at_utc"))
    ci_age_hours = round((now - ci_dt).total_seconds() / 3600.0, 2) if ci_dt else None
    if ci_count <= 0:
        warn_reasons.append("No ci-post-telemetry artifacts available yet")
    elif ci_dt is None:
        warn_reasons.append(
            "Latest ci.post telemetry timestamp is missing or unparseable"
        )
    elif ci_age_hours is not None:
        if ci_age_hours > CRITICAL_CI_AGE_HOURS:
            critical_reasons.append(
                f"Latest ci.post telemetry is {ci_age_hours:.1f}h old (> {CRITICAL_CI_AGE_HOURS:.0f}h)"
            )
        elif ci_age_hours > WARN_CI_AGE_HOURS:
            warn_reasons.append(
                f"Latest ci.post telemetry is {ci_age_hours:.1f}h old (> {WARN_CI_AGE_HOURS:.0f}h)"
            )

    staging_health = runtime_health.get("staging") or {}
    prod_health = runtime_health.get("production") or {}
    staging_ok = bool(
        staging_health.get("reachable") and staging_health.get("status") == "healthy"
    )
    prod_ok = bool(
        prod_health.get("reachable") and prod_health.get("status") == "healthy"
    )
    if not staging_health.get("reachable") and not prod_health.get("reachable"):
        critical_reasons.append("Both Staging and Production /api/health probes failed")
    else:
        if not staging_ok:
            warn_reasons.append(
                f"Staging health is {staging_health.get('status', 'unknown')}"
            )
        if not prod_ok:
            critical_reasons.append(
                f"Production health is {prod_health.get('status', 'unknown')}"
            )

    latest_audit = scheduled_audit.get("latest") or {}
    audit_version = str(latest_audit.get("version_ref") or "").strip()
    staging_version = str(staging_health.get("version") or "").strip()
    if (
        audit_version
        and audit_version not in ("unknown", "main")
        and staging_version
        and staging_version != "unknown"
        and audit_version != staging_version
    ):
        warn_reasons.append(
            f"Scheduled audit version ({audit_version}) != staging version ({staging_version})"
        )

    for suite_name, entry in sorted((benchmark_ratchet or {}).items()):
        if not isinstance(entry, Mapping):
            continue
        m_state = str(entry.get("measurement_state") or "unmeasured")
        if m_state != "measured_fresh":
            warn_reasons.append(f"{suite_name} measurement state is {m_state}")

    if critical_reasons:
        status = "STALE_CRITICAL"
    elif warn_reasons:
        status = "STALE_WARN"
    else:
        status = "FRESH"

    return {
        "status": status,
        "reasons": [*critical_reasons, *warn_reasons],
        "audit_age_hours": audit_age_hours,
        "ci_age_hours": ci_age_hours,
        "completeness": {"completed": completed, "expected": expected},
    }


def compute_capability_verdict(
    *,
    scheduled_audit: Mapping[str, Any],
    benchmark_ratchet: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute strict `PASS` / `DEGRADED` / `FAIL` capability verdict."""
    fail_reasons: list[str] = []
    degraded_reasons: list[str] = []

    comp = scheduled_audit.get("completeness") or {}
    completed = int(comp.get("completed") or 0)
    expected = int(comp.get("expected") or 0)
    latest = scheduled_audit.get("latest") or {}
    audit_status = str(latest.get("status") or "unknown")

    if expected <= 0:
        fail_reasons.append("No scheduled_audit checks declared")
    elif completed < expected:
        fail_reasons.append(f"Scheduled audit completed {completed}/{expected} checks")
    if audit_status != "pass":
        fail_reasons.append(f"Latest scheduled_audit status is {audit_status}")

    for suite_name, entry in sorted((benchmark_ratchet or {}).items()):
        if not isinstance(entry, Mapping):
            continue
        passed = int(entry.get("passed") or 0)
        total = int(entry.get("total") or 0)
        floor_passed = int(entry.get("floor_passed") or 0)
        hard_ok = bool(entry.get("hard_invariant_ok", False))
        m_state = str(entry.get("measurement_state") or "unmeasured")
        if m_state == "unmeasured" or total <= 0:
            fail_reasons.append(f"{suite_name} is {m_state}")
        elif not hard_ok:
            fail_reasons.append(f"{suite_name} hard_invariant_ok is False")
        elif passed < floor_passed:
            fail_reasons.append(
                f"{suite_name} passed {passed}/{total} (< floor {floor_passed})"
            )
        elif passed < total:
            degraded_reasons.append(
                f"{suite_name} passed {passed}/{total} (< 100%, floor {floor_passed})"
            )

    if fail_reasons:
        status = "FAIL"
    elif degraded_reasons:
        status = "DEGRADED"
    else:
        status = "PASS"

    return {
        "status": status,
        "reasons": [*fail_reasons, *degraded_reasons],
    }


def build_dashboard_data(
    *,
    repo_root: Path = REPO_ROOT,
    finance_repo: str = DEFAULT_FINANCE_REPO,
    infra2_repo: str = "",
    staging_health_url: str = DEFAULT_STAGING_HEALTH_URL,
    prod_health_url: str = DEFAULT_PROD_HEALTH_URL,
    finance_token: str = "",
    infra2_token: str = "",
    opener: HttpOpener = default_opener,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Collect live dashboard JSON payload from all quality and runtime sources."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    manifest_path = repo_root / "runtime-hooks.manifest.json"
    ssot_path = repo_root / "common" / "meta" / "flows" / "user_cases_ssot.json"

    expected_checks = expected_scheduled_audit_checks(manifest_path)
    ci_post = collect_ci_post(finance_repo, token=finance_token, opener=opener)
    infra2_slug = infra2_repo.strip()
    if infra2_slug:
        scheduled_audit = collect_scheduled_audit(
            infra2_slug,
            expected_checks=expected_checks,
            token=infra2_token or finance_token,
            opener=opener,
        )
        stage_records = {
            "staging": _latest_stage_record_for(
                infra2_slug,
                prefix=_STAGING_POST_STAGE_PREFIX,
                token=infra2_token or finance_token,
                opener=opener,
            ),
            "production": _latest_stage_record_for(
                infra2_slug,
                prefix=_PROD_STAGE_PREFIXES,
                token=infra2_token or finance_token,
                opener=opener,
            ),
        }
    else:
        scheduled_audit = {"repo": "", "runs": [], "latest": None, "errors": []}
        stage_records = {"staging": None, "production": None}
    runtime_health = {
        "staging": probe_runtime_health(
            staging_health_url, label="staging", opener=opener
        ),
        "production": probe_runtime_health(
            prod_health_url, label="production", opener=opener
        ),
    }
    benchmark_ratchet = _extract_benchmark_ratchet(
        repo_root, scheduled_audit, now=current
    )
    freshness = compute_freshness(
        now=current,
        ci_post=ci_post,
        scheduled_audit=scheduled_audit,
        runtime_health=runtime_health,
        benchmark_ratchet=benchmark_ratchet,
    )
    capability_verdict = compute_capability_verdict(
        scheduled_audit=scheduled_audit,
        benchmark_ratchet=benchmark_ratchet,
    )
    user_cases = collect_user_cases(
        ssot_path,
        ci_post=ci_post,
        scheduled_audit=scheduled_audit,
        freshness=freshness,
        runtime_health=runtime_health,
        benchmark_ratchet=benchmark_ratchet,
    )
    domain_health = build_domain_health_matrix(
        ssot_path,
        user_cases=user_cases,
        ci_post=ci_post,
        freshness=freshness,
    )
    return {
        "schema_version": 1,
        "generated_at_utc": format_utc(current),
        "generated_at_utc8": format_utc8(current),
        "freshness": freshness,
        "capability_verdict": capability_verdict,
        "runtime_health": runtime_health,
        "stage_records": stage_records,
        "scheduled_audit": scheduled_audit,
        "benchmark_ratchet": benchmark_ratchet,
        "ci_post": ci_post,
        "domain_health": domain_health,
        "user_cases": user_cases,
    }


def _resolve_suite_ratchet(
    *,
    runs: Sequence[Mapping[str, Any]],
    latest: Mapping[str, Any],
    summary_key: str,
    passed_key: str,
    total_key: str,
    policy: Mapping[str, Any],
    default_expected: int,
    current_now: datetime,
    include_coverage: bool = False,
) -> dict[str, Any]:
    expected_total = int(
        policy.get("total_expected", default_expected) or default_expected
    )
    floor_default = int(policy.get("floor_passed", 0) or 0)

    def _is_nonempty(summary: Any) -> bool:
        return isinstance(summary, Mapping) and (
            summary.get(passed_key) is not None
            or summary.get("passed") is not None
            or summary.get(total_key) is not None
        )

    latest_oracles = latest.get("oracle_summaries") or {}
    latest_sum = (
        latest_oracles.get(summary_key) if isinstance(latest_oracles, Mapping) else None
    )
    latest_has = _is_nonempty(latest_sum)

    prior_run: Mapping[str, Any] | None = None
    prior_sum: Mapping[str, Any] | None = None
    for cand in runs:
        oracles = cand.get("oracle_summaries") or {}
        cand_sum = oracles.get(summary_key) if isinstance(oracles, Mapping) else None
        if not _is_nonempty(cand_sum):
            continue
        assert isinstance(cand_sum, Mapping)
        cand_total = int(cand_sum.get(total_key, expected_total) or 0)
        if cand is not latest and (prior_sum is None or cand_total >= expected_total):
            prior_run = cand
            prior_sum = cand_sum
            if cand_total >= expected_total:
                break

    if latest_has:
        assert isinstance(latest_sum, Mapping)
        obs_total = int(latest_sum.get(total_key, expected_total) or 0)
        created_at = str(latest.get("created_at") or "") or None
        dt = parse_iso_utc(created_at)
        age_hours = (
            round((current_now - dt).total_seconds() / 3600.0, 2) if dt else None
        )
        if obs_total <= 0:
            state = "unmeasured"
        elif dt is None:
            state = "measured_stale"
        elif obs_total < expected_total:
            state = "running_partial"
        elif age_hours is not None and age_hours > WARN_AUDIT_AGE_HOURS:
            state = "measured_stale"
        else:
            state = "measured_fresh"
        chosen_sum = latest_sum
        last_completed_at = (
            created_at
            if state not in ("running_partial", "unmeasured")
            else (str(prior_run.get("created_at") or "") or None if prior_run else None)
        )
    elif prior_sum is not None and prior_run is not None:
        obs_total = int(prior_sum.get(total_key, expected_total) or 0)
        chosen_sum = prior_sum
        if obs_total <= 0:
            state = "unmeasured"
            last_completed_at = None
        else:
            state = "measured_stale"
            last_completed_at = str(prior_run.get("created_at") or "") or None
    else:
        chosen_sum = {}
        state = "unmeasured"
        last_completed_at = None

    passed = int(chosen_sum.get(passed_key, chosen_sum.get("passed", 0)) or 0)
    total = int(
        chosen_sum.get(total_key, policy.get("total_expected", default_expected)) or 0
    )
    ratchet_info = (
        chosen_sum.get("ratchet")
        if isinstance(chosen_sum.get("ratchet"), Mapping)
        else {}
    )
    if (
        state == "unmeasured"
        or not ratchet_info
        or "hard_invariant_ok" not in ratchet_info
    ):
        hard_invariant_ok = False
    else:
        hard_invariant_ok = bool(ratchet_info.get("hard_invariant_ok"))

    raw_artifact_floor = (ratchet_info or {}).get("floor_passed")
    artifact_floor_passed = (
        int(raw_artifact_floor) if raw_artifact_floor is not None else None
    )

    out: dict[str, Any] = {
        "passed": passed,
        "total": total,
        "floor_passed": floor_default,
        "hard_invariant_ok": hard_invariant_ok,
        "p50_seconds": chosen_sum.get("p50_seconds"),
        "p95_seconds": chosen_sum.get("p95_seconds"),
        "error_code_counts": dict(chosen_sum.get("error_code_counts") or {}),
        "measurement_state": state,
        "last_completed_at_utc": last_completed_at,
    }
    if artifact_floor_passed is not None:
        out["artifact_floor_passed"] = artifact_floor_passed
    if state == "running_partial" and prior_sum is not None and prior_run is not None:
        out["last_completed"] = {
            "passed": int(prior_sum.get(passed_key, prior_sum.get("passed", 0)) or 0),
            "total": int(prior_sum.get(total_key, expected_total) or 0),
            "created_at_utc": str(prior_run.get("created_at") or "") or None,
        }
    if include_coverage:
        out["uc_coverage"] = str(chosen_sum.get("uc_coverage") or "0/0")
    if isinstance(chosen_sum.get("confidence_curve"), Mapping):
        out["confidence_curve"] = dict(chosen_sum["confidence_curve"])
    return out


def _extract_benchmark_ratchet(
    repo_root: Path,
    scheduled_audit: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Combine static ratchet policy floors with 4-state scheduled_audit oracle metrics."""
    policy_path = repo_root / RATCHET_POLICY_REL_PATH
    policy: dict[str, Any] = {}
    if policy_path.is_file():
        try:
            policy = json.loads(policy_path.read_text(encoding="utf-8"))
        except ValueError:
            policy = {}
    current_now = (now or datetime.now(UTC)).astimezone(UTC)
    runs = list(scheduled_audit.get("runs") or ())
    latest = scheduled_audit.get("latest") or (runs[0] if runs else {})
    pdf_pol = policy.get("pdf_corpus_oracle") or {}
    scen_pol = policy.get("financial_scenario_benchmark") or {}
    return {
        "pdf_corpus_oracle": _resolve_suite_ratchet(
            runs=runs,
            latest=latest,
            summary_key="pdf_corpus_oracle_summary",
            passed_key="fixtures_passed",
            total_key="fixtures_total",
            policy=pdf_pol,
            default_expected=20,
            current_now=current_now,
        ),
        "financial_scenario_benchmark": _resolve_suite_ratchet(
            runs=runs,
            latest=latest,
            summary_key="financial_scenario_benchmark_summary",
            passed_key="cases_passed",
            total_key="cases_total",
            policy=scen_pol,
            default_expected=6,
            current_now=current_now,
            include_coverage=True,
        ),
    }


def _svg_sparkline(values: Sequence[object], *, stroke: str, unit: str = "") -> str:
    clean = [
        float(v)
        for v in reversed(values)
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    ]
    if len(clean) < 2:
        return '<span class="muted">Insufficient trend points</span>'
    w, h, pad = 220, 44, 6
    lo, hi = min(clean), max(clean)
    span = hi - lo or 1.0
    pts = []
    for idx, val in enumerate(clean):
        x = pad + (w - 2 * pad) * (idx / (len(clean) - 1))
        y = h - pad - ((val - lo) / span) * (h - 2 * pad)
        pts.append(f"{x:.1f},{y:.1f}")
    latest_text = html.escape(f"{clean[-1]:.1f}{unit}")
    return (
        f'<svg class="spark" viewBox="0 0 {w} {h}" aria-label="Trend ending {latest_text}">'
        f'<polyline fill="none" stroke="{html.escape(stroke)}" stroke-width="2" '
        f'points="{" ".join(pts)}" /></svg>'
    )


def _badge(label: str, kind: str) -> str:
    cls = {
        "ok": "badge-ok",
        "warn": "badge-warn",
        "bad": "badge-bad",
    }.get(kind, "badge-muted")
    return f'<span class="badge {cls}">{html.escape(label)}</span>'


def _health_card(env_data: Mapping[str, Any]) -> str:
    env_name = html.escape(str(env_data.get("env") or "").upper())
    status = str(env_data.get("status") or "error")
    version = html.escape(str(env_data.get("version") or "unknown"))
    latency = env_data.get("latency_ms")
    badge_kind = (
        "ok" if status == "healthy" else ("warn" if status == "degraded" else "bad")
    )
    rows = []
    for cname, cinfo in sorted((env_data.get("checks") or {}).items()):
        cstatus = str(cinfo.get("status") or "unknown")
        ckind = "ok" if cstatus == "present" else "bad"
        rows.append(
            "<tr>"
            f"<td><code>{html.escape(cname)}</code></td>"
            f"<td>{_badge(cstatus, ckind)}</td>"
            f"<td>{html.escape(str(cinfo.get('detail') or ''))}</td>"
            f'<td class="num">{cinfo.get("duration_ms", 0):.1f} ms</td>'
            "</tr>"
        )
    if env_data.get("error"):
        err_html = f'<p class="err">{html.escape(str(env_data["error"]))}</p>'
    else:
        err_html = ""
    table_html = (
        "<table><thead><tr><th>Dependency</th><th>Status</th><th>Detail</th><th>Latency</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
        if rows
        else '<p class="muted">No dependency checks returned.</p>'
    )
    lat_str = f"{latency:.1f} ms" if isinstance(latency, (int, float)) else "n/a"
    return (
        '<div class="card">'
        f'<div class="card-head"><h3>{env_name} · <code>{version}</code></h3>'
        f'<div>{_badge(status, badge_kind)} <span class="muted">{lat_str}</span></div></div>'
        f"{err_html}{table_html}</div>"
    )


def _safe_http_url(url: object) -> str:
    s = str(url or "").strip()
    if s.startswith(("https://", "http://")):
        return html.escape(s)
    return "#"


def _stage_record_card(env_label: str, rec: Any) -> str:
    title = html.escape(env_label.upper())
    if not isinstance(rec, Mapping):
        return (
            '<div class="card">'
            f'<div class="card-head"><h3>{title} Release Stage</h3>'
            f"{_badge('unrecorded', 'muted')}</div>"
            '<p class="muted">No infra2 stage record observed.</p>'
            "</div>"
        )
    subject = html.escape(str(rec.get("subject") or "n/a"))
    verdict = str(rec.get("verdict") or "unknown")
    verdict_kind = (
        "ok" if verdict == "pass" else ("bad" if verdict == "fail" else "warn")
    )
    raw_finished = str(rec.get("finished_at") or "")
    dt = parse_iso_utc(raw_finished)
    finished_utc8 = format_utc8(dt) if dt is not None else (raw_finished or "n/a")
    raw_url = str(rec.get("run_url") or "").strip()
    run_link = (
        f'<a href="{_safe_http_url(raw_url)}">infra2 run</a>'
        if raw_url.startswith(("https://", "http://"))
        else '<span class="muted">no run link</span>'
    )
    return (
        '<div class="card">'
        f'<div class="card-head"><h3>{title} · <code>{subject}</code></h3>'
        f"<div>{_badge(verdict, verdict_kind)}</div></div>"
        f'<p class="muted">Finished: {html.escape(finished_utc8)} · {run_link}</p>'
        "</div>"
    )


def render_html(data: Mapping[str, Any]) -> str:
    """Render a standalone HTML dashboard with explicit freshness + capability verdicts and XSS escaping."""
    fresh = data.get("freshness") or {}
    f_status = str(fresh.get("status") or "STALE_CRITICAL")
    cap = data.get("capability_verdict")
    if not isinstance(cap, Mapping):
        cap = compute_capability_verdict(
            scheduled_audit=data.get("scheduled_audit") or {},
            benchmark_ratchet=data.get("benchmark_ratchet") or {},
        )
    c_status = str(cap.get("status") or "FAIL")

    if f_status == "FRESH" and c_status == "PASS":
        banner_cls = "banner-fresh"
    elif f_status == "STALE_CRITICAL" or c_status == "FAIL":
        banner_cls = "banner-critical"
    else:
        banner_cls = "banner-warn"

    comp = (data.get("scheduled_audit") or {}).get("completeness") or {}
    comp_text = f"{int(comp.get('completed') or 0)}/{int(comp.get('expected') or 0)}"
    all_reasons: list[str] = []
    for r in [*(fresh.get("reasons") or ()), *(cap.get("reasons") or ())]:
        rs = str(r)
        if rs not in all_reasons:
            all_reasons.append(rs)
    reasons = [f"<li>{html.escape(r)}</li>" for r in all_reasons]
    reasons_html = (
        f"<ul>{''.join(reasons)}</ul>"
        if reasons
        else "<p>All nightly, benchmark, and CI signals fresh and passing.</p>"
    )

    runtime = data.get("runtime_health") or {}
    health_html = _health_card(runtime.get("staging") or {}) + _health_card(
        runtime.get("production") or {}
    )
    stage_records = data.get("stage_records") or {}
    stage_html = _stage_record_card(
        "staging", stage_records.get("staging")
    ) + _stage_record_card("production", stage_records.get("production"))

    audit = data.get("scheduled_audit") or {}
    audit_rows = []
    for run in audit.get("runs") or ():
        checks = run.get("checks") or []
        checks_badges = " ".join(
            _badge(
                c["name"],
                "warn" if c.get("skipped") else ("ok" if c.get("ok") else "bad"),
            )
            for c in checks
        )
        run_link = _safe_http_url(run.get("run_url"))
        rid = html.escape(str(run.get("run_id") or "?"))
        st = str(run.get("status") or "unknown")
        st_kind = "ok" if st == "pass" else "bad"
        raw_oracle = json.dumps(run.get("oracle_summaries") or {}, sort_keys=True)
        oracle_text = html.escape(raw_oracle[:180])
        audit_rows.append(
            "<tr>"
            f'<td><a href="{run_link}">{rid}</a></td>'
            f"<td>{html.escape(str(run.get('created_at') or ''))}</td>"
            f"<td><code>{html.escape(str(run.get('version_ref') or ''))}</code></td>"
            f"<td>{_badge(st, st_kind)}</td>"
            f"<td>{int(run.get('completed_checks') or 0)}/{int(run.get('expected_checks') or 0)}</td>"
            f"<td>{checks_badges or '<span class="muted">none</span>'}</td>"
            f'<td class="mono">{oracle_text}</td>'
            "</tr>"
        )

    ci_post = data.get("ci_post") or {}
    ci_runs = ci_post.get("runs") or []
    be_vals = [(r.get("backend") or {}).get("percent_covered") for r in ci_runs]
    fe_vals = [(r.get("frontend") or {}).get("lines_pct") for r in ci_runs]
    dur_vals = [r.get("execution_seconds") for r in ci_runs]

    ci_rows = []
    for r in ci_runs:
        rurl = _safe_http_url(r.get("run_url"))
        sha = html.escape(str(r.get("sha") or ""))
        be = (r.get("backend") or {}).get("percent_covered")
        fe = (r.get("frontend") or {}).get("lines_pct")
        fe_branches = (r.get("frontend") or {}).get("branches_pct")
        ic = (
            r.get("invariant_core")
            if isinstance(r.get("invariant_core"), Mapping)
            else None
        )
        ic_status = str(ic.get("status") or "") if ic else ""
        ic_badge = (
            _badge(ic_status, "ok" if ic_status == "pass" else "bad")
            if ic_status
            else _badge("n/a", "muted")
        )
        ex_s = r.get("execution_seconds")
        bu_s = r.get("budget_seconds")
        dur_text = (
            f"{ex_s}s / {bu_s}s"
            if isinstance(ex_s, (int, float))
            and not isinstance(ex_s, bool)
            and isinstance(bu_s, (int, float))
            and not isinstance(bu_s, bool)
            and bu_s > 0
            else "n/a"
        )
        st = str(r.get("budget_state") or "n/a")
        st_kind = "ok" if st == "within" else ("warn" if st == "OVER" else "muted")
        ci_rows.append(
            "<tr>"
            f'<td><a href="{rurl}"><code>{sha}</code></a></td>'
            f"<td>{html.escape(str(r.get('generated_at_utc') or ''))}</td>"
            f'<td class="num">{dur_text}</td>'
            f"<td>{_badge(st, st_kind)}</td>"
            f'<td class="num">{f"{be:.2f}%" if isinstance(be, (int, float)) else "n/a"}</td>'
            f'<td class="num">{f"{fe:.2f}%" if isinstance(fe, (int, float)) else "n/a"}</td>'
            f'<td class="num">{f"{fe_branches:.2f}%" if isinstance(fe_branches, (int, float)) else "n/a"}</td>'
            f"<td>{ic_badge}</td>"
            "</tr>"
        )

    domain_health = data.get("domain_health") or {}
    domain_health_rows = []
    for dh in domain_health.get("domains") or ():
        h_status = str(dh.get("health") or "DEGRADED")
        h_kind = (
            "ok" if h_status == "PASS" else ("bad" if h_status == "FAIL" else "warn")
        )
        inv_exp = int(dh.get("invariant_expected") or 0)
        inv_cov = int(dh.get("invariant_covered") or 0)
        inv_text = f"{inv_cov}/{inv_exp}" if inv_exp > 0 else "—"
        tp = dh.get("truth_pct")
        tp_text = f"{tp:.1f}%" if isinstance(tp, (int, float)) else "—"
        domain_health_rows.append(
            "<tr>"
            f"<td><strong><code>{html.escape(str(dh.get('id') or ''))}</code></strong> "
            f'<span class="muted">{html.escape(str(dh.get("name") or ""))}</span></td>'
            f"<td><code>{html.escape(str(dh.get('kind') or ''))}</code></td>"
            f'<td class="num">{inv_text}</td>'
            f'<td class="num">{int(dh.get("uc_total") or 0)} ({int(dh.get("core_total") or 0)} core)</td>'
            f'<td class="num">{int(dh.get("uc_pass") or 0)}</td>'
            f'<td class="num">{int(dh.get("uc_fail") or 0)}</td>'
            f'<td class="num">{int(dh.get("uc_stale") or 0)}</td>'
            f'<td class="num">{int(dh.get("uc_gap") or 0)}</td>'
            f'<td class="num">{tp_text}</td>'
            f"<td>{_badge(h_status, h_kind)}</td>"
            "</tr>"
        )

    uc = data.get("user_cases") or {}
    uc_rows = []
    for dom in uc.get("domains") or ():
        verdict_cells = "".join(
            f'<td class="num">{int(dom.get(v.value) or 0)}</td>'
            for v in LIVE_VERDICT_ORDER
        )
        uc_rows.append(
            "<tr>"
            f"<td><strong><code>{html.escape(str(dom.get('id') or ''))}</code>: {html.escape(str(dom.get('name') or ''))}</strong></td>"
            f'<td class="num">{int(dom.get("total") or 0)}</td>'
            f'<td class="num">{int(dom.get("core") or 0)}</td>'
            f"{verdict_cells}"
            f'<td class="num">{int(dom.get("e2e_linked") or 0)}</td>'
            f'<td class="num">{int(dom.get("benchmark_linked") or 0)}</td>'
            "</tr>"
        )
    uc_verdicts = uc.get("verdicts") or {}
    uc_refs = uc.get("refs") or {}
    if uc_rows:
        total_verdict_cells = "".join(
            f'<td class="num"><strong>{int(uc_verdicts.get(v.value) or 0)}</strong></td>'
            for v in LIVE_VERDICT_ORDER
        )
        uc_rows.append(
            "<tr>"
            "<td><strong>Total</strong></td>"
            f'<td class="num"><strong>{int(uc.get("total") or 0)}</strong></td>'
            f'<td class="num"><strong>{int(uc.get("core_total") or 0)}</strong></td>'
            f"{total_verdict_cells}"
            f'<td class="num"><strong>{int(uc_refs.get("e2e_test_ref") or 0)}</strong></td>'
            f'<td class="num"><strong>{int(uc_refs.get("benchmark_cases") or 0)}</strong></td>'
            "</tr>"
        )

    uc_detail_rows = []
    for case in uc.get("cases") or ():
        cv = str(case.get("verdict") or "GAP")
        cv_kind = "ok" if cv == "PASS" else ("bad" if cv in ("FAIL", "GAP") else "warn")
        uc_detail_rows.append(
            "<tr>"
            f"<td><code>{html.escape(str(case.get('uc_id') or ''))}</code></td>"
            f"<td><code>{html.escape(str(case.get('driving_domain') or ''))}</code></td>"
            f"<td><code>{html.escape(str(case.get('level') or ''))}</code></td>"
            f"<td><code>{html.escape(str(case.get('required_proof_mode') or ''))}</code></td>"
            f"<td>{_badge(cv, cv_kind)}</td>"
            f'<td class="muted">{html.escape(str(case.get("reason") or ""))}</td>'
            "</tr>"
        )

    ratchet = data.get("benchmark_ratchet") or {}
    ratchet_cards = []
    for title, key in (
        ("PDF Corpus Oracle", "pdf_corpus_oracle"),
        ("Scenario Benchmarks", "financial_scenario_benchmark"),
    ):
        entry = ratchet.get(key) or {}
        passed_n = int(entry.get("passed") or 0)
        total_n = int(entry.get("total") or 0)
        floor_n = int(entry.get("floor_passed") or 0)
        hard_ok = bool(entry.get("hard_invariant_ok", False))
        m_state = str(entry.get("measurement_state") or "")
        last_completed_ts = str(entry.get("last_completed_at_utc") or "")
        if m_state == "unmeasured" or total_n <= 0:
            score_badge = _badge(
                "unmeasured" if m_state == "unmeasured" else f"{passed_n} / {total_n}",
                "bad",
            )
        elif not hard_ok or passed_n < floor_n:
            score_badge = _badge(f"{passed_n} / {total_n}", "bad")
        elif passed_n == total_n and m_state == "measured_fresh":
            score_badge = _badge(f"{passed_n} / {total_n}", "ok")
        else:
            score_badge = _badge(f"{passed_n} / {total_n}", "warn")
        state_badge = (
            f" {_badge(m_state, 'ok' if m_state == 'measured_fresh' else ('warn' if m_state in ('measured_stale', 'running_partial') else 'bad'))}"
            if m_state
            else ""
        )
        p50 = entry.get("p50_seconds")
        p95 = entry.get("p95_seconds")
        lat_parts = [
            f"P50: {p50}s · P95: {p95}s"
            if isinstance(p50, (int, float)) and isinstance(p95, (int, float))
            else "Latency: n/a"
        ]
        if last_completed_ts:
            lat_parts.append(f"Last completed: {last_completed_ts}")
        cov_uc = entry.get("uc_coverage")
        if cov_uc:
            lat_parts.append(f"UC coverage: {cov_uc}")
        lat_line = " · ".join(lat_parts)
        raw_art_floor = entry.get("artifact_floor_passed")
        floor_text = f"Floor: {floor_n}"
        if (
            isinstance(raw_art_floor, int)
            and not isinstance(raw_art_floor, bool)
            and raw_art_floor != floor_n
        ):
            floor_text += f" (artifact floor: {raw_art_floor})"
        errs = entry.get("error_code_counts") or {}
        err_badges = (
            " ".join(_badge(f"{k}: {v}", "warn") for k, v in sorted(errs.items()))
            or '<span class="muted">No recorded errors</span>'
        )
        ratchet_cards.append(
            '<div class="card">'
            f'<div class="card-head"><h3>{html.escape(title)}</h3>'
            f"<div>{score_badge}{state_badge} "
            f'<span class="muted">{html.escape(floor_text)}</span></div></div>'
            f'<p class="muted">{html.escape(lat_line)}</p>'
            f"<div>{err_badges}</div>"
            "</div>"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Finance Report — Live Quality Board</title>
  <style>
    :root {{ color-scheme: light dark; font-family: system-ui, -apple-system, sans-serif; }}
    body {{ max-width: 1200px; margin: 0 auto; padding: 1.5rem; line-height: 1.45; }}
    .banner {{ padding: 1rem 1.25rem; border-radius: 10px; margin-bottom: 1.25rem; border: 1px solid transparent; }}
    .banner-fresh {{ background: #dcfce7; border-color: #16a34a; color: #14532d; }}
    .banner-warn {{ background: #fef3c7; border-color: #d97706; color: #78350f; }}
    .banner-critical {{ background: #fee2e2; border-color: #dc2626; color: #7f1d1d; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 1rem; margin-bottom: 1.25rem; }}
    .card {{ border: 1px solid #cbd5e1; border-radius: 10px; padding: 1rem; }}
    .card-head {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 0.5rem; gap: 0.5rem; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.9rem; margin-bottom: 1rem; }}
    th, td {{ border-bottom: 1px solid #e2e8f0; padding: 0.4rem 0.5rem; text-align: left; vertical-align: top; }}
    th {{ font-weight: 600; }}
    .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
    .badge {{ display: inline-block; padding: 0.15rem 0.45rem; border-radius: 999px; font-size: 0.78rem; font-weight: 600; margin: 1px; }}
    .badge-ok {{ background: #dcfce7; color: #166534; }}
    .badge-warn {{ background: #fef3c7; color: #92400e; }}
    .badge-bad {{ background: #fee2e2; color: #991b1b; }}
    .badge-muted {{ background: #e2e8f0; color: #334155; }}
    .muted {{ opacity: 0.75; font-size: 0.85rem; }}
    .err {{ color: #b91c1c; font-weight: 600; }}
    .mono {{ font-family: ui-monospace, monospace; font-size: 0.8rem; word-break: break-word; }}
    .spark {{ width: 220px; height: 44px; display: block; }}
  </style>
</head>
<body>
  <header>
    <h1>Finance Report — Live Quality Board</h1>
    <p class="muted">Machine data: <a href="./data.json"><code>data.json</code></a> · Back to <a href="../">docs</a></p>
  </header>

  <section class="banner {banner_cls}" data-freshness="{html.escape(f_status)}" data-capability="{html.escape(c_status)}">
    <div class="card-head">
      <div>
        <strong>Freshness Heartbeat: {html.escape(f_status)}</strong> ·
        <strong>Capability Verdict: {html.escape(c_status)}</strong>
      </div>
      <span>Nightly Completeness: <strong>{html.escape(comp_text)}</strong></span>
    </div>
    <div>Last updated: <strong>{html.escape(str(data.get("generated_at_utc8") or ""))}</strong> (<code>{html.escape(str(data.get("generated_at_utc") or ""))}</code>)</div>
    {reasons_html}
  </section>

  <h2>1. Runtime Dependencies (/api/health)</h2>
  <section class="grid">{health_html}</section>

  <h2>1b. Release Stage Records (infra2)</h2>
  <section class="grid">{stage_html}</section>

  <h2>2. Nightly scheduled_audit &amp; Oracle Verdicts</h2>
  <table>
    <thead><tr><th>Run</th><th>Created (UTC)</th><th>Version</th><th>Status</th><th>Complete</th><th>Checks</th><th>Oracle Summary</th></tr></thead>
    <tbody>{"".join(audit_rows) or '<tr><td colspan="7" class="muted">No scheduled_audit runs observed.</td></tr>'}</tbody>
  </table>

  <h2>2b. Benchmark Capability &amp; Ratchet Gate</h2>
  <section class="grid">{"".join(ratchet_cards)}</section>

  <h2>3. CI Timing &amp; Coverage Trends (ci.post)</h2>
  <section class="grid">
    <div class="card"><h3>Execution Window (s)</h3>{_svg_sparkline(dur_vals, stroke="#2563eb", unit="s")}</div>
    <div class="card"><h3>Backend Coverage (%)</h3>{_svg_sparkline(be_vals, stroke="#16a34a", unit="%")}</div>
    <div class="card"><h3>Frontend Lines (%)</h3>{_svg_sparkline(fe_vals, stroke="#7c3aed", unit="%")}</div>
  </section>
  <table>
    <thead><tr><th>SHA</th><th>Timestamp (UTC)</th><th>Execution / Budget</th><th>Budget</th><th>Backend</th><th>Frontend Lines</th><th>Frontend Branches</th><th>Invariant Core</th></tr></thead>
    <tbody>{"".join(ci_rows) or '<tr><td colspan="8" class="muted">No ci-post-telemetry artifacts observed yet.</td></tr>'}</tbody>
  </table>

  <h2>4. Domain Health Matrix ({int(domain_health.get("total_domains") or 0)} Canonical Domains)</h2>
  <table>
    <thead><tr><th>Domain</th><th>Kind</th><th class="num">Invariant Core</th><th class="num">UCs</th><th class="num"><code>PASS</code></th><th class="num"><code>FAIL</code></th><th class="num"><code>STALE</code></th><th class="num"><code>GAP</code></th><th class="num">Truth %</th><th>Health</th></tr></thead>
    <tbody>{"".join(domain_health_rows) or '<tr><td colspan="10" class="muted">No domain data available.</td></tr>'}</tbody>
  </table>

  <h2>4b. Live User Case Truth by Domain ({int(uc.get("total") or 0)} total · {int(uc.get("core_total") or 0)} core)</h2>
  <table>
    <thead><tr><th>Domain</th><th class="num">Total</th><th class="num">Core</th>{"".join(f'<th class="num"><code>{html.escape(v.value)}</code></th>' for v in LIVE_VERDICT_ORDER)}<th class="num">E2E Linked</th><th class="num">Benchmark Linked</th></tr></thead>
    <tbody>{"".join(uc_rows)}</tbody>
  </table>

  <h2>4c. Live User Case Execution Ledger (UC-01–UC-50)</h2>
  <table>
    <thead><tr><th>UC ID</th><th>Driving Domain</th><th>Level</th><th>Proof Mode</th><th>Live Verdict</th><th>Reason</th></tr></thead>
    <tbody>{"".join(uc_detail_rows) or '<tr><td colspan="6" class="muted">No user cases observed.</td></tr>'}</tbody>
  </table>
</body>
</html>
"""


def write_dashboard(
    *,
    output_dir: Path,
    repo_root: Path = REPO_ROOT,
    finance_repo: str = DEFAULT_FINANCE_REPO,
    infra2_repo: str = "",
    staging_health_url: str = DEFAULT_STAGING_HEALTH_URL,
    prod_health_url: str = DEFAULT_PROD_HEALTH_URL,
    finance_token: str = "",
    infra2_token: str = "",
    opener: HttpOpener = default_opener,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Generate and write `data.json` and `index.html` into `output_dir`."""
    data = build_dashboard_data(
        repo_root=repo_root,
        finance_repo=finance_repo,
        infra2_repo=infra2_repo,
        staging_health_url=staging_health_url,
        prod_health_url=prod_health_url,
        finance_token=finance_token,
        infra2_token=infra2_token,
        opener=opener,
        now=now,
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "data.json").write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (output_dir / "index.html").write_text(render_html(data), encoding="utf-8")
    return data


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the live freshness-tracked quality dashboard"
    )
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--finance-repo", default=DEFAULT_FINANCE_REPO)
    parser.add_argument("--staging-health-url", default=DEFAULT_STAGING_HEALTH_URL)
    parser.add_argument("--prod-health-url", default=DEFAULT_PROD_HEALTH_URL)
    args = parser.parse_args(argv)

    finance_token = (
        os.environ.get("GITHUB_TOKEN", "").strip()
        or os.environ.get("GH_TOKEN", "").strip()
    )
    data = write_dashboard(
        output_dir=args.output_dir,
        repo_root=args.repo_root.resolve(),
        finance_repo=args.finance_repo,
        staging_health_url=args.staging_health_url,
        prod_health_url=args.prod_health_url,
        finance_token=finance_token,
    )
    fresh = data["freshness"]
    cap = data["capability_verdict"]
    print(
        f"Wrote quality dashboard to {args.output_dir} "
        f"(freshness={fresh['status']}, capability={cap['status']}, "
        f"completeness={fresh['completeness']['completed']}/{fresh['completeness']['expected']})"
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
