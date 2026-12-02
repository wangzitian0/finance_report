from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

import pytest

from common.meta.base.layering import PACKAGE_LAYER
from common.meta.base.user_case_proof import (
    ProofTier,
    derive_evidence_tier,
    derive_proof_tier,
    format_proof_tier_cell,
    summarize_registry_totals,
)
from common.meta.extension.generate_user_cases_doc import render_user_cases_doc
from common.testing.preflight import NON_UI_OPERATION_ALLOWLIST

GAP_ISSUE_PATTERN = re.compile(r"#\d+(?:, #\d+)*")


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_ssot_registry() -> dict:
    ssot_path = _repo_root() / "common/meta/flows/user_cases_ssot.json"
    assert ssot_path.exists(), f"SSOT registry missing at {ssot_path}"
    with open(ssot_path, encoding="utf-8") as f:
        return json.load(f)


def _all_user_cases() -> list[dict]:
    data = _load_ssot_registry()
    cases: list[dict] = []
    for domain in data.get("domains", []):
        for uc in domain.get("user_cases", []):
            cases.append(
                {**uc, "domain_id": domain["id"], "domain_name": domain["name"]}
            )
    return cases


def _normalize_openapi_path(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{param}", path)


@lru_cache(maxsize=1)
def _load_normalized_openapi_paths() -> dict[str, set[str]]:
    openapi_path = _repo_root() / "apps/frontend/openapi.json"
    assert openapi_path.exists(), f"OpenAPI spec missing at {openapi_path}"
    spec = json.loads(openapi_path.read_text(encoding="utf-8"))
    normalized: dict[str, set[str]] = {}
    for raw_path, methods in spec.get("paths", {}).items():
        norm_key = _normalize_openapi_path(raw_path)
        normalized.setdefault(norm_key, set()).update(m.lower() for m in methods.keys())
    return normalized


@lru_cache(maxsize=1)
def _load_frontend_component_index() -> tuple[set[str], str]:
    fe_src = _repo_root() / "apps/frontend/src"
    files = list(fe_src.rglob("*.tsx")) + list(fe_src.rglob("*.ts"))
    stems = {p.stem for p in files}
    combined_source = "\n".join(
        p.read_text(encoding="utf-8", errors="ignore") for p in files
    )
    return stems, combined_source


def _resolve_fe_import(fe_src: Path, cur: Path, spec: str) -> list[Path]:
    if spec.startswith("@/"):
        base = fe_src / spec[2:]
    elif spec.startswith("."):
        base = (cur.parent / spec).resolve()
    else:
        return []
    candidates = [
        base,
        base.with_suffix(".ts"),
        base.with_suffix(".tsx"),
        base / "index.ts",
        base / "index.tsx",
    ]
    return [c.resolve() for c in candidates if c.is_file()]


@lru_cache(maxsize=128)
def _frontend_transitive_source(entry_rel: str) -> str:
    repo_root = _repo_root()
    fe_src = (repo_root / "apps/frontend/src").resolve()
    entry = (repo_root / entry_rel).resolve()
    seen: set[Path] = set()
    stack: list[Path] = [entry]
    chunks: list[str] = []
    while stack:
        current = stack.pop()
        if current in seen or not current.is_file():
            continue
        seen.add(current)
        text = current.read_text(encoding="utf-8", errors="ignore")
        chunks.append(f"{current.stem}\n{text}")
        for spec in re.findall(r"""from\s+["']([^"']+)["']""", text):
            stack.extend(_resolve_fe_import(fe_src, current, spec))
    return "\n".join(chunks)


def _assert_real_test_file(repo_root: Path, rel_path: str, label: str) -> None:
    target = repo_root / rel_path
    assert target.exists(), f"{label} missing: {rel_path}"
    content = target.read_text(encoding="utf-8")
    if rel_path.endswith(".py"):
        assert re.search(r"^\s*(?:async\s+)?def\s+test_", content, re.MULTILINE), (
            f"{label} contains no Python test definition: {rel_path}"
        )
    else:
        assert re.search(r"\b(?:it|test)\s*\(", content), (
            f"{label} contains no frontend test case: {rel_path}"
        )


def test_ssot_registry_completeness_and_doc_sync() -> None:
    data = _load_ssot_registry()
    domains = data.get("domains", [])
    assert len(domains) == 8, f"Expected 8 domains, got {len(domains)}"
    assert [d["id"] for d in domains] == list(range(1, 9)), (
        "Domain IDs must be contiguous 1..8"
    )

    cases = _all_user_cases()
    assert len(cases) >= 45, f"Expected at least 45 user cases, got {len(cases)}"
    assert [c["id"] for c in cases] == [f"UC-{i:02d}" for i in range(1, len(cases) + 1)]

    ordered_domain_ids: list[str] = []
    for domain in domains:
        dom_cases = domain.get("user_cases", [])
        assert dom_cases, f"Domain {domain['id']} has no user cases"
        ordered_domain_ids.extend(u["id"] for u in dom_cases)
    assert ordered_domain_ids == [c["id"] for c in cases], (
        "Domain UC IDs must stay contiguous in order"
    )

    legacy_ids = sorted(
        c["legacy_flow_id"] for c in cases if c.get("legacy_flow_id") is not None
    )
    assert legacy_ids == list(range(1, 31)), (
        "Legacy flow IDs 1..30 must be preserved 1:1"
    )

    seen_triples: dict[tuple[str, str, str], str] = {}
    for uc in cases:
        triple = (uc["ui_surface"], uc["component"], uc["backend_endpoint"])
        assert triple not in seen_triples, (
            f"{uc['id']} duplicates (ui_surface, component, backend_endpoint) triple {triple} from {seen_triples[triple]}"
        )
        seen_triples[triple] = uc["id"]

    by_id = {c["id"]: c for c in cases}
    assert (
        by_id["UC-45"]["frontend_test_ref"]
        == "apps/frontend/src/__tests__/cashFlowPage.test.tsx"
    )
    assert (
        by_id["UC-50"]["backend_test_ref"]
        == "apps/backend/tests/ai/test_ai_advisor_service.py"
    )
    assert "LowConfidenceReviewModal" in by_id["UC-14"]["component"]
    assert "UnmatchedBoard" in by_id["UC-21"]["component"]
    assert "Stage2ReviewQueue" in by_id["UC-23"]["component"]
    assert (
        by_id["UC-15"]["backend_endpoint"]
        == "POST /statements/{statement_id}/conflict-resolutions"
    )
    assert by_id["UC-43"]["gap_issue"] is None and not by_id["UC-43"].get("gap_kind")
    assert derive_proof_tier(by_id["UC-43"]) == ProofTier.L4_FULL_PROOF
    assert derive_proof_tier(by_id["UC-05"]) == ProofTier.L4_FULL_PROOF
    assert "Accounting Equation" in by_id["UC-43"]["name"]
    assert (
        by_id["UC-47"]["backend_endpoint"]
        == "GET /reports/package/snapshots/{snapshot_id}/exports"
    )
    assert by_id["UC-33"]["backend_endpoint"] == "POST /portfolio/trades"
    assert by_id["UC-33"]["gap_issue"] is None and not by_id["UC-33"].get("gap_kind")
    assert derive_proof_tier(by_id["UC-33"]) != ProofTier.L1_PARTIAL
    assert (
        by_id["UC-34"]["component"] == "HoldingDetail"
        and by_id["UC-34"]["backend_endpoint"] == "POST /portfolio/{ticker}/dividends"
        and by_id["UC-34"]["gap_issue"] is None
        and not by_id["UC-34"].get("gap_kind")
    )
    assert derive_proof_tier(by_id["UC-34"]) == ProofTier.L4_FULL_PROOF
    assert derive_proof_tier(by_id["UC-32"]) == ProofTier.L4_FULL_PROOF
    assert by_id["UC-39"]["gap_issue"] is None and not by_id["UC-39"].get("gap_kind")
    assert derive_proof_tier(by_id["UC-39"]) != ProofTier.L1_PARTIAL
    assert (
        by_id["UC-31"]["component"] == "Workbench"
        and by_id["UC-31"]["backend_endpoint"] == "POST /reconciliation/adjustments"
        and by_id["UC-31"]["gap_issue"] is None
        and not by_id["UC-31"].get("gap_kind")
    )
    assert derive_proof_tier(by_id["UC-31"]) == ProofTier.L4_FULL_PROOF
    assert by_id["UC-24"]["gap_issue"] is None and not by_id["UC-24"].get("gap_kind")
    assert derive_proof_tier(by_id["UC-24"]) == ProofTier.L4_FULL_PROOF
    assert (
        by_id["UC-12"]["ui_surface"] == "/upload?mode=receipt"
        and by_id["UC-12"]["component"] == "StatementUploader"
        and by_id["UC-12"]["gap_issue"] is None
        and not by_id["UC-12"].get("gap_kind")
    )
    assert derive_proof_tier(by_id["UC-12"]) == ProofTier.L4_FULL_PROOF

    md_path = _repo_root() / "docs/reference/user-cases.md"
    assert md_path.exists(), f"Reference doc missing at {md_path}"
    md_text = md_path.read_text(encoding="utf-8")
    assert md_text == render_user_cases_doc(data), (
        "docs/reference/user-cases.md is out of sync with common/meta/extension/generate_user_cases_doc.py"
    )
    row_pattern = re.compile(
        r"^\|\s*\*\*(UC-\d{2})\*\*\s*\|\s*(.*?)\s*\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|\s*\[`([^`]+)`\]"
    )
    parsed_rows: dict[str, dict[str, str]] = {}
    for line in md_text.splitlines():
        match = row_pattern.match(line.strip())
        if not match:
            continue
        uc_id = match.group(1)
        name_match = re.match(r"^(.*?)<br>\*\((.*?)\)\*$", match.group(2))
        assert name_match is not None, (
            f"{uc_id} markdown name cell malformed: {match.group(2)}"
        )
        parsed_rows[uc_id] = {
            "name": name_match.group(1),
            "title": name_match.group(2),
            "ui_surface": match.group(3),
            "component": match.group(4),
            "backend_endpoint": match.group(5),
            "invariant": match.group(6),
            "status_cell": match.group(7),
            "backend_test_ref": match.group(8),
        }

    assert set(parsed_rows.keys()) == set(by_id.keys())
    for uc_id, ssot_uc in sorted(by_id.items()):
        md_row = parsed_rows[uc_id]
        for field in (
            "name",
            "title",
            "ui_surface",
            "component",
            "backend_endpoint",
            "invariant",
            "backend_test_ref",
        ):
            assert md_row[field] == ssot_uc[field], (
                f"{uc_id} markdown field '{field}' drifted: md={md_row[field]!r} vs ssot={ssot_uc[field]!r}"
            )
        expected_tier_cell = format_proof_tier_cell(ssot_uc)
        assert md_row["status_cell"] == expected_tier_cell, (
            f"{uc_id} markdown proof tier drifted: md={md_row['status_cell']!r} vs expected={expected_tier_cell!r}"
        )


def test_core_journey_checkpoints_map_to_valid_user_cases() -> None:
    checkpoints_path = (
        _repo_root() / "common/testing/data/core-journey-checkpoints.json"
    )
    assert checkpoints_path.is_file(), f"Missing {checkpoints_path}"
    payload = json.loads(checkpoints_path.read_text(encoding="utf-8"))
    by_id = {c["id"] for c in _all_user_cases()}
    checkpoints = payload.get("checkpoints") or []
    assert [c["id"] for c in checkpoints] == [f"U{i}" for i in range(1, 16)]
    for cp in checkpoints:
        uc_ids = cp.get("uc_ids")
        assert isinstance(uc_ids, list) and uc_ids, (
            f"Checkpoint {cp['id']} missing non-empty uc_ids"
        )
        unknown = [uid for uid in uc_ids if uid not in by_id]
        assert not unknown, (
            f"Checkpoint {cp['id']} references unknown UC IDs: {unknown}"
        )


def test_user_case_proof_tier_board_and_doc_sync() -> None:
    repo_root = _repo_root()
    data = _load_ssot_registry()
    domains = data.get("domains", [])
    totals = summarize_registry_totals(domains)
    assert totals["total"] == len(_all_user_cases())
    assert totals[ProofTier.L0_GAP.value] == 0

    assert derive_proof_tier({"gap_issue": "#1", "gap_kind": "gap"}) == ProofTier.L0_GAP
    assert (
        derive_proof_tier({"gap_issue": "#1", "gap_kind": "partial"})
        == ProofTier.L1_PARTIAL
    )
    full_with_gap = {
        "gap_issue": "#1",
        "gap_kind": "partial",
        "e2e_test_ref": "tests/e2e/x.py",
        "benchmark_cases": ["1"],
    }
    assert derive_proof_tier(full_with_gap) == ProofTier.L1_PARTIAL
    assert derive_evidence_tier(full_with_gap) == ProofTier.L4_FULL_PROOF
    assert (
        derive_proof_tier({"e2e_test_ref": None, "benchmark_cases": []})
        == ProofTier.L2_SURFACE_CONTRACT
    )
    assert (
        derive_proof_tier({"e2e_test_ref": None, "benchmark_cases": ["1"]})
        == ProofTier.L3_BENCH_PROVEN
    )
    assert (
        derive_proof_tier({"e2e_test_ref": "tests/e2e/x.py", "benchmark_cases": []})
        == ProofTier.L3_E2E_PROVEN
    )
    assert (
        derive_proof_tier({"e2e_test_ref": "tests/e2e/x.py", "benchmark_cases": ["1"]})
        == ProofTier.L4_FULL_PROOF
    )

    md_text = (repo_root / "docs/reference/user-cases.md").read_text(encoding="utf-8")
    assert "## 2. Derived Proof-Tier Coverage Matrix" in md_text
    expected_total_row = (
        f"| **Total** | **{totals['total']}** "
        f"| **{totals[ProofTier.L4_FULL_PROOF.value]}** "
        f"| **{totals[ProofTier.L3_E2E_PROVEN.value]}** "
        f"| **{totals[ProofTier.L3_BENCH_PROVEN.value]}** "
        f"| **{totals[ProofTier.L2_SURFACE_CONTRACT.value]}** "
        f"| **{totals[ProofTier.L1_PARTIAL.value]}** "
        f"| **{totals[ProofTier.L0_GAP.value]}** |"
    )
    assert expected_total_row in md_text


@pytest.mark.parametrize(
    "uc", _all_user_cases(), ids=lambda c: f"{c['id']}_{c['name'][:20]}"
)
def test_each_user_case_has_valid_contracts_and_test_evidence(uc: dict) -> None:
    repo_root = _repo_root()
    assert "test_ref" not in uc, f"{uc['id']} must not carry redundant test_ref key"
    assert "status" not in uc, (
        f"{uc['id']} must not carry hand-authored status key; tier is derived"
    )
    assert uc["name"].strip(), f"{uc['id']} missing name"
    assert uc["title"].strip(), f"{uc['id']} missing title"
    assert uc["ui_surface"].startswith("/"), f"{uc['id']} invalid ui_surface"
    assert uc["backend_endpoint"].strip(), f"{uc['id']} missing backend_endpoint"
    assert uc["invariant"].strip(), f"{uc['id']} missing invariant"
    assert uc["owning_packages"], f"{uc['id']} missing owning_packages"
    assert set(uc["owning_packages"]).issubset(PACKAGE_LAYER), (
        f"{uc['id']} unknown owning_packages"
    )

    gap_issue = uc.get("gap_issue")
    if gap_issue is not None:
        assert isinstance(gap_issue, str) and GAP_ISSUE_PATTERN.fullmatch(gap_issue), (
            f"{uc['id']} gap_issue must read '#N' or '#N, #M': {gap_issue!r}"
        )
        assert uc.get("gap_kind") in {"partial", "gap"}, (
            f"{uc['id']} gap_issue requires gap_kind"
        )
        assert derive_proof_tier(uc) in {ProofTier.L0_GAP, ProofTier.L1_PARTIAL}
    else:
        assert "gap_kind" not in uc, (
            f"{uc['id']} must not set gap_kind without gap_issue"
        )
        assert derive_proof_tier(uc) not in {ProofTier.L0_GAP, ProofTier.L1_PARTIAL}

    method, raw_path = uc["backend_endpoint"].split(" ", 1)
    norm_path = _normalize_openapi_path(raw_path)
    norm_api_path = _normalize_openapi_path(f"/api{raw_path}")
    openapi_paths = _load_normalized_openapi_paths()
    matched_methods = openapi_paths.get(norm_path, set()) | openapi_paths.get(
        norm_api_path, set()
    )
    assert method.lower() in matched_methods, (
        f"{uc['id']} backend_endpoint '{uc['backend_endpoint']}' not found in apps/frontend/openapi.json"
    )

    comp = uc["component"].strip()
    assert comp, f"{uc['id']} missing component"
    stems, combined_source = _load_frontend_component_index()
    has_component = (
        comp in stems
        or f"function {comp}" in combined_source
        or f"const {comp}" in combined_source
    )
    assert has_component, (
        f"{uc['id']} component '{comp}' not found under apps/frontend/src/"
    )

    assert uc["backend_test_ref"].startswith("apps/backend/tests/"), (
        f"{uc['id']} backend_test_ref must live under apps/backend/tests/: {uc['backend_test_ref']}"
    )
    assert uc["frontend_test_ref"].startswith("apps/frontend/src/"), (
        f"{uc['id']} frontend_test_ref must live under apps/frontend/src/: {uc['frontend_test_ref']}"
    )

    for ref_key in ("backend_test_ref", "frontend_test_ref"):
        ref_val = uc.get(ref_key)
        assert ref_val and ref_val.strip(), f"{uc['id']} missing {ref_key}"
        _assert_real_test_file(repo_root, ref_val, f"{uc['id']} {ref_key}")

    e2e_ref = uc.get("e2e_test_ref")
    if e2e_ref:
        _assert_real_test_file(repo_root, e2e_ref, f"{uc['id']} e2e_test_ref")

    for bench_case in uc.get("benchmark_cases", []):
        assert isinstance(bench_case, str) and bench_case.strip(), (
            f"{uc['id']} invalid benchmark_cases entry"
        )
        bench_file = repo_root / "tests/benchmarks/cases" / f"case_{bench_case}.py"
        assert bench_file.exists(), (
            f"{uc['id']} benchmark case file missing: {bench_file}"
        )


def _runner_method_endpoints(repo_root: Path) -> dict[str, set[str]]:
    runner_txt = (
        repo_root / "tests/benchmarks/run_financial_scenario_benchmark.py"
    ).read_text(encoding="utf-8")
    methods: dict[str, set[str]] = {}
    current: str | None = None
    for line in runner_txt.splitlines():
        m = re.match(r"    def (\w+)\(", line)
        if m:
            current = m.group(1)
            methods[current] = set()
        elif current:
            for ep in re.findall(r'[f]?"(/api/[^"?{]*(?:\{[^}]+\}[^"?]*)*)', line):
                norm = _normalize_openapi_path(ep.removeprefix("/api").split("{_qs")[0])
                methods[current].add(norm)
    return methods


def _case_endpoints(
    repo_root: Path, case_id: str, runner_endpoints: dict[str, set[str]]
) -> set[str]:
    ctext = (repo_root / "tests/benchmarks/cases" / f"case_{case_id}.py").read_text(
        encoding="utf-8"
    )
    eps: set[str] = set()
    for mname in re.findall(r"runner\.(\w+)\(", ctext):
        eps |= runner_endpoints.get(mname, set())
    for ep in re.findall(r'[f]?"(/api/[^"?]+)', ctext):
        eps.add(_normalize_openapi_path(ep.removeprefix("/api")))
    return eps


def test_user_cases_semantic_alignment_and_no_self_mocking() -> None:
    """Ban vi.mock of a proven UC's own declared component and verify audited UC semantic/endpoint bindings."""
    repo_root = _repo_root()
    cases = _all_user_cases()
    by_id = {c["id"]: c for c in cases}

    for uc in cases:
        if uc.get("gap_kind") in {"gap", "partial"}:
            continue
        comp = uc["component"].strip()
        fe_ref = repo_root / uc["frontend_test_ref"]
        fe_text = fe_ref.read_text(encoding="utf-8")
        mock_pattern = re.compile(rf"""vi\.mock\(\s*["'][^"']*/{re.escape(comp)}["']""")
        assert not mock_pattern.search(fe_text), (
            f"{uc['id']} frontend_test_ref {uc['frontend_test_ref']} mocks its own declared component {comp}"
        )
        assert comp in _frontend_transitive_source(uc["frontend_test_ref"]), (
            f"{uc['id']} frontend_test_ref {uc['frontend_test_ref']} never reaches declared component {comp}"
        )
        method, raw_path = uc["backend_endpoint"].split(" ", 1)
        assert (method.upper(), raw_path) not in NON_UI_OPERATION_ALLOWLIST, (
            f"{uc['id']} endpoint '{uc['backend_endpoint']}' is still in NON_UI_OPERATION_ALLOWLIST without gap_issue"
        )

    assert by_id["UC-50"]["benchmark_cases"] == ["1"]
    assert (
        by_id["UC-50"]["frontend_test_ref"]
        == "apps/frontend/src/__tests__/chatPage.test.tsx"
    )
    assert derive_proof_tier(by_id["UC-50"]) == ProofTier.L4_FULL_PROOF
    chat_page_test = (repo_root / by_id["UC-50"]["frontend_test_ref"]).read_text(
        encoding="utf-8"
    )
    assert (
        "ChatPage" in chat_page_test
        and "ChatPageClient"
        in _frontend_transitive_source(by_id["UC-50"]["frontend_test_ref"])
    )

    assert by_id["UC-17"]["benchmark_cases"] == []
    assert by_id["UC-15"]["benchmark_cases"] == []

    assert (
        by_id["UC-05"]["frontend_test_ref"]
        == "apps/frontend/src/__tests__/StatementUploader.test.tsx"
    )
    uploader_test = (repo_root / by_id["UC-05"]["frontend_test_ref"]).read_text(
        encoding="utf-8"
    )
    assert "StatementUploader" in uploader_test
    assert (
        by_id["UC-09"]["frontend_test_ref"]
        == "apps/frontend/src/__tests__/uploadPage.test.tsx"
    )
    upload_page_test = (repo_root / by_id["UC-09"]["frontend_test_ref"]).read_text(
        encoding="utf-8"
    )
    assert "UploadPage" in upload_page_test

    assert (
        by_id["UC-16"]["frontend_test_ref"]
        == "apps/frontend/src/__tests__/statementDetailReview.test.tsx"
    )
    assert by_id["UC-16"]["benchmark_cases"] == ["2"]
    detail_review_test = (repo_root / by_id["UC-16"]["frontend_test_ref"]).read_text(
        encoding="utf-8"
    )
    assert "reject" in detail_review_test.lower()

    assert by_id["UC-24"]["benchmark_cases"] == ["5"]

    runner_eps = _runner_method_endpoints(repo_root)
    for uc_id in ("UC-07", "UC-15", "UC-16", "UC-17", "UC-24", "UC-34", "UC-50"):
        uc = by_id[uc_id]
        _, raw_path = uc["backend_endpoint"].split(" ", 1)
        norm_path = _normalize_openapi_path(raw_path)
        for cid in uc["benchmark_cases"]:
            eps = _case_endpoints(repo_root, cid, runner_eps)
            assert norm_path in eps, (
                f"{uc_id} benchmark case {cid} does not exercise {uc['backend_endpoint']} (found: {sorted(eps)})"
            )
