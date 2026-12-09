"""Static contract and live JUnit evaluation for the Domain + UC SSOT."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any


class UCLevel(StrEnum):
    CORE = "core"
    EDGE = "edge"


class ProofMode(StrEnum):
    DETERMINISTIC_E2E = "deterministic_e2e"
    LLM_SEMANTIC_E2E = "llm_semantic_e2e"


class DomainKind(StrEnum):
    BUSINESS = "business"
    CQRS_PROJECTION = "cqrs_projection"
    FOUNDATION = "foundation"


class ContractStatus(StrEnum):
    READY = "READY"
    PARTIAL = "PARTIAL"
    GAP = "GAP"


class LiveVerdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    STALE = "STALE"
    GAP = "GAP"


CONTRACT_STATUS_ORDER: tuple[ContractStatus, ...] = (
    ContractStatus.READY,
    ContractStatus.PARTIAL,
    ContractStatus.GAP,
)

LIVE_VERDICT_ORDER: tuple[LiveVerdict, ...] = (
    LiveVerdict.PASS,
    LiveVerdict.FAIL,
    LiveVerdict.STALE,
    LiveVerdict.GAP,
)


CORRUPT_XML_SENTINEL = "__corrupt_xml__"


def normalize_test_ref_file(ref: str | None) -> str | None:
    """Normalize a single UC test reference to its repo-relative file path."""
    raw = str(ref or "").strip()
    if not raw:
        return None
    file_part = raw.split("::", 1)[0].strip().replace("\\", "/")
    while file_part.startswith("./"):
        file_part = file_part[2:]
    return file_part or None


def normalize_test_ref_node(ref: str | None) -> str | None:
    """Normalize a `file::test_name` UC reference, returning `None` if no node is specified."""
    raw = str(ref or "").strip()
    if "::" not in raw:
        return None
    file_part, node_part = raw.split("::", 1)
    norm_file = normalize_test_ref_file(file_part)
    norm_node = node_part.strip()
    if not norm_file or not norm_node:
        return None
    return f"{norm_file}::{norm_node}"


def derive_contract_status(uc: Mapping[str, Any]) -> ContractStatus:
    """Derive static SSOT contract readiness without reading legacy proof tiers."""
    if uc.get("gap_issue"):
        gap_kind = str(uc.get("gap_kind") or "").strip().lower()
        return ContractStatus.GAP if gap_kind == "gap" else ContractStatus.PARTIAL

    has_be = bool(normalize_test_ref_file(uc.get("backend_test_ref")))
    has_fe = bool(normalize_test_ref_file(uc.get("frontend_test_ref")))
    has_e2e = bool(normalize_test_ref_file(uc.get("e2e_test_ref")))
    proof_mode = str(uc.get("required_proof_mode") or "").strip()
    needs_bench = proof_mode == ProofMode.LLM_SEMANTIC_E2E.value
    has_bench = bool(uc.get("benchmark_cases"))

    if has_be and has_fe and has_e2e and (not needs_bench or has_bench):
        return ContractStatus.READY
    return ContractStatus.GAP


def format_contract_status_cell(uc: Mapping[str, Any]) -> str:
    """Format static contract readiness cell, including any open gap issue."""
    status = derive_contract_status(uc)
    gap_issue = str(uc.get("gap_issue") or "").strip()
    return f"{status.value} ({gap_issue})" if gap_issue else status.value


def _has_corrupt_xml(results: Mapping[str, Mapping[str, Any]] | None) -> bool:
    if not isinstance(results, Mapping):
        return False
    rec = results.get(CORRUPT_XML_SENTINEL)
    if not isinstance(rec, Mapping):
        return False
    return (
        str(rec.get("status") or "").lower() == "fail"
        or int(rec.get("errors") or 0) > 0
    )


def _junit_record_status(
    record: Mapping[str, Any] | None,
    *,
    fresh: bool,
    corrupt_xml: bool = False,
) -> tuple[str, str]:
    if record is None:
        if corrupt_xml:
            return ("fail", "corrupt JUnit XML telemetry")
        return ("missing", "not reported in latest JUnit telemetry")
    failed = int(record.get("failed") or 0)
    errors = int(record.get("errors") or 0)
    skipped = int(record.get("skipped") or 0)
    passed = int(record.get("passed") or 0)
    if failed > 0 or errors > 0 or skipped > 0:
        return (
            "fail",
            f"failed={failed}, errors={errors}, skipped={skipped}",
        )
    if passed <= 0:
        return ("stale", "passed=0 in JUnit telemetry")
    if not fresh:
        return ("stale", "latest run is stale")
    return ("pass", "ok")


def _lookup_junit_record(
    ref: str | None,
    file_results: Mapping[str, Mapping[str, Any]],
    node_results: Mapping[str, Mapping[str, Any]] | None,
) -> Mapping[str, Any] | None:
    node_ref = normalize_test_ref_node(ref)
    if node_ref is not None:
        if node_results is not None:
            return node_results.get(node_ref)
        return file_results.get(node_ref)
    file_ref = normalize_test_ref_file(ref)
    return file_results.get(file_ref) if file_ref else None


def evaluate_uc_live_verdict(
    uc: Mapping[str, Any],
    *,
    ci_file_results: Mapping[str, Mapping[str, Any]],
    ci_fresh: bool,
    e2e_file_results: Mapping[str, Mapping[str, Any]],
    benchmark_case_verdicts: Mapping[str, str],
    audit_fresh: bool,
    ci_node_results: Mapping[str, Mapping[str, Any]] | None = None,
    e2e_node_results: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate a UC's live execution verdict (`PASS`/`FAIL`/`STALE`/`GAP`)."""
    gap_issue = str(uc.get("gap_issue") or "").strip()
    proof_mode = str(uc.get("required_proof_mode") or ProofMode.DETERMINISTIC_E2E.value)
    needs_bench = proof_mode == ProofMode.LLM_SEMANTIC_E2E.value

    be_ref = str(uc.get("backend_test_ref") or "").strip() or None
    fe_ref = str(uc.get("frontend_test_ref") or "").strip() or None
    e2e_ref = str(uc.get("e2e_test_ref") or "").strip() or None
    bench_cases = [str(c) for c in (uc.get("benchmark_cases") or ()) if str(c)]

    ci_corrupt = _has_corrupt_xml(ci_file_results) or _has_corrupt_xml(ci_node_results)
    e2e_corrupt = _has_corrupt_xml(e2e_file_results) or _has_corrupt_xml(
        e2e_node_results
    )

    be_status, be_detail = (
        _junit_record_status(
            _lookup_junit_record(be_ref, ci_file_results, ci_node_results),
            fresh=ci_fresh,
            corrupt_xml=ci_corrupt,
        )
        if normalize_test_ref_file(be_ref)
        else ("gap", "missing backend_test_ref")
    )
    fe_status, fe_detail = (
        _junit_record_status(
            _lookup_junit_record(fe_ref, ci_file_results, ci_node_results),
            fresh=ci_fresh,
            corrupt_xml=ci_corrupt,
        )
        if normalize_test_ref_file(fe_ref)
        else ("gap", "missing frontend_test_ref")
    )
    if not normalize_test_ref_file(e2e_ref):
        e2e_status, e2e_detail = ("gap", "missing unmocked e2e_test_ref")
    else:
        e2e_rec = _lookup_junit_record(e2e_ref, e2e_file_results, e2e_node_results)
        e2e_status, e2e_detail = _junit_record_status(
            e2e_rec,
            fresh=audit_fresh,
            corrupt_xml=e2e_corrupt,
        )

    if not needs_bench and not bench_cases:
        bench_status, bench_detail = ("not_required", "deterministic_e2e mode")
    elif needs_bench and not bench_cases:
        bench_status, bench_detail = (
            "gap",
            "missing benchmark_cases for llm_semantic_e2e",
        )
    else:
        case_states = [
            str(benchmark_case_verdicts.get(cid) or "MISSING").upper()
            for cid in bench_cases
        ]
        if any(st in {"FAIL", "FAILED", "ERROR", "SKIPPED"} for st in case_states):
            failing = [
                cid
                for cid, st in zip(bench_cases, case_states, strict=True)
                if st in {"FAIL", "FAILED", "ERROR", "SKIPPED"}
            ]
            bench_status, bench_detail = (
                "fail",
                f"benchmark FAIL: {', '.join(failing)}",
            )
        elif any(st != "PASS" for st in case_states):
            missing = [
                cid
                for cid, st in zip(bench_cases, case_states, strict=True)
                if st != "PASS"
            ]
            bench_status, bench_detail = (
                "stale",
                f"benchmark unmeasured: {', '.join(missing)}",
            )
        elif not audit_fresh:
            bench_status, bench_detail = ("stale", "latest scheduled_audit is stale")
        else:
            bench_status, bench_detail = ("pass", "ok")

    fails = [
        f"{label} ({detail})"
        for label, st, detail in (
            ("backend", be_status, be_detail),
            ("frontend", fe_status, fe_detail),
            ("e2e", e2e_status, e2e_detail),
            ("benchmark", bench_status, bench_detail),
        )
        if st == "fail"
    ]
    if fails:
        return {
            "verdict": LiveVerdict.FAIL.value,
            "reason": "; ".join(fails),
            "backend_status": be_status,
            "frontend_status": fe_status,
            "e2e_status": e2e_status,
            "benchmark_status": bench_status,
        }

    if gap_issue:
        return {
            "verdict": LiveVerdict.GAP.value,
            "reason": f"open gap {gap_issue}",
            "backend_status": be_status,
            "frontend_status": fe_status,
            "e2e_status": e2e_status,
            "benchmark_status": bench_status,
        }

    if "gap" in (be_status, fe_status, e2e_status, bench_status):
        gaps = [
            label
            for label, st, detail in (
                ("backend", be_status, be_detail),
                ("frontend", fe_status, fe_detail),
                ("e2e", e2e_status, e2e_detail),
                ("benchmark", bench_status, bench_detail),
            )
            if st == "gap"
        ]
        reason = "; ".join(
            f"{label}: {detail}"
            for label, st, detail in (
                ("backend", be_status, be_detail),
                ("frontend", fe_status, fe_detail),
                ("e2e", e2e_status, e2e_detail),
                ("benchmark", bench_status, bench_detail),
            )
            if st == "gap" and label in gaps
        )
        return {
            "verdict": LiveVerdict.GAP.value,
            "reason": reason,
            "backend_status": be_status,
            "frontend_status": fe_status,
            "e2e_status": e2e_status,
            "benchmark_status": bench_status,
        }

    stales = [
        f"{label} ({detail})"
        for label, st, detail in (
            ("backend", be_status, be_detail),
            ("frontend", fe_status, fe_detail),
            ("e2e", e2e_status, e2e_detail),
            ("benchmark", bench_status, bench_detail),
        )
        if st in {"missing", "stale"}
    ]
    if stales:
        return {
            "verdict": LiveVerdict.STALE.value,
            "reason": "; ".join(stales),
            "backend_status": be_status,
            "frontend_status": fe_status,
            "e2e_status": e2e_status,
            "benchmark_status": bench_status,
        }

    return {
        "verdict": LiveVerdict.PASS.value,
        "reason": f"all required live proofs passed ({proof_mode})",
        "backend_status": be_status,
        "frontend_status": fe_status,
        "e2e_status": e2e_status,
        "benchmark_status": bench_status,
    }


def summarize_domain_contracts(
    domains: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Return static UC contract and proof-mode summaries per canonical Domain."""
    rows: list[dict[str, Any]] = []
    for domain in domains:
        cases = domain.get("user_cases") or ()
        counts = {status: 0 for status in CONTRACT_STATUS_ORDER}
        core_count = 0
        edge_count = 0
        det_count = 0
        llm_count = 0
        for uc in cases:
            counts[derive_contract_status(uc)] += 1
            if uc.get("level") == UCLevel.CORE.value:
                core_count += 1
            else:
                edge_count += 1
            if uc.get("required_proof_mode") == ProofMode.LLM_SEMANTIC_E2E.value:
                llm_count += 1
            else:
                det_count += 1
        rows.append(
            {
                "id": str(domain["id"]),
                "name": str(domain["name"]),
                "kind": str(domain.get("kind") or DomainKind.BUSINESS.value),
                "total": len(cases),
                "core": core_count,
                "edge": edge_count,
                "deterministic_e2e": det_count,
                "llm_semantic_e2e": llm_count,
                **{status.value: counts[status] for status in CONTRACT_STATUS_ORDER},
            }
        )
    return rows


def summarize_registry_contracts(
    domains: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Return total static UC contract and proof-mode counts across all domains."""
    domain_rows = summarize_domain_contracts(domains)
    totals: dict[str, int] = {
        "total": sum(int(row["total"]) for row in domain_rows),
        "core": sum(int(row["core"]) for row in domain_rows),
        "edge": sum(int(row["edge"]) for row in domain_rows),
        "deterministic_e2e": sum(int(row["deterministic_e2e"]) for row in domain_rows),
        "llm_semantic_e2e": sum(int(row["llm_semantic_e2e"]) for row in domain_rows),
    }
    for status in CONTRACT_STATUS_ORDER:
        totals[status.value] = sum(int(row[status.value]) for row in domain_rows)
    return totals
