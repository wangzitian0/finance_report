from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

import pytest

from common.meta.base.layering import PACKAGE_LAYER
from common.meta.base.user_case_proof import (
    CORRUPT_XML_SENTINEL,
    ContractStatus,
    LiveVerdict,
    ProofMode,
    UCLevel,
    derive_contract_status,
    evaluate_uc_live_verdict,
    format_contract_status_cell,
    normalize_test_ref_file,
    summarize_registry_contracts,
)
from common.meta.extension.generate_user_cases_doc import render_user_cases_doc
from common.testing.invariant_core import INVARIANT_CORE_PILLARS
from common.testing.preflight import NON_UI_OPERATION_ALLOWLIST

GAP_ISSUE_PATTERN = re.compile(r"#\d+(?:, #\d+)*")
EXPECTED_DOMAIN_IDS = [
    "identity",
    "ledger",
    "extraction",
    "reconciliation",
    "portfolio",
    "pricing",
    "reporting",
    "advisor",
    "workflow",
    "security",
    "platform",
]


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


def _assert_real_test_file(repo_root: Path, rel_ref: str, label: str) -> None:
    rel_path = normalize_test_ref_file(rel_ref)
    assert rel_path is not None, f"{label} empty reference: {rel_ref!r}"
    target = repo_root / rel_path
    assert target.exists(), f"{label} missing: {rel_path}"
    content = target.read_text(encoding="utf-8")
    _, _, node_name = rel_ref.partition("::")
    if rel_path.endswith(".py"):
        assert re.search(r"^\s*(?:async\s+)?def\s+test_", content, re.MULTILINE), (
            f"{label} contains no Python test definition: {rel_path}"
        )
        if node_name.strip():
            assert re.search(
                rf"^\s*(?:async\s+)?def\s+{re.escape(node_name.strip())}\b",
                content,
                re.MULTILINE,
            ), f"{label} missing Python test node {node_name.strip()!r}: {rel_path}"
    else:
        assert re.search(r"\b(?:it|test)\s*\(", content), (
            f"{label} contains no frontend test case: {rel_path}"
        )


def test_ssot_registry_completeness_and_doc_sync() -> None:
    data = _load_ssot_registry()
    domains = data.get("domains", [])
    assert [d["id"] for d in domains] == EXPECTED_DOMAIN_IDS

    for domain in domains:
        kind = domain.get("kind")
        dom_cases = domain.get("user_cases", [])
        if kind == "foundation":
            assert dom_cases == [], (
                f"Foundation domain {domain['id']} must not invent UCs"
            )
            pillars = domain.get("invariant_pillars") or []
            assert pillars, (
                f"Foundation domain {domain['id']} missing invariant_pillars"
            )
            assert set(pillars).issubset(INVARIANT_CORE_PILLARS)
        else:
            assert kind in {"business", "cqrs_projection"}
            assert dom_cases, f"Domain {domain['id']} has no user cases"

    cases = _all_user_cases()
    assert len(cases) == 50, f"Expected 50 user cases, got {len(cases)}"
    ordered_by_id = sorted(cases, key=lambda c: int(c["uc_id"].split("-")[1]))
    assert [c["uc_id"] for c in ordered_by_id] == [f"UC-{i:02d}" for i in range(1, 51)]

    seen_triples: dict[tuple[str, str, str], str] = {}
    for uc in cases:
        assert ("legacy_" + "flow_id") not in uc and ("owning_" + "packages") not in uc
        triple = (uc["ui_surface"], uc["component"], uc["backend_endpoint"])
        assert triple not in seen_triples, (
            f"{uc['uc_id']} duplicates (ui_surface, component, backend_endpoint) triple {triple} from {seen_triples[triple]}"
        )
        seen_triples[triple] = uc["uc_id"]

    by_id = {c["uc_id"]: c for c in cases}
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
    assert derive_contract_status(by_id["UC-43"]) == ContractStatus.READY
    assert derive_contract_status(by_id["UC-05"]) == ContractStatus.READY
    assert "Accounting Equation" in by_id["UC-43"]["name"]
    assert (
        by_id["UC-47"]["backend_endpoint"]
        == "GET /reports/package/snapshots/{snapshot_id}/exports"
    )
    assert by_id["UC-33"]["backend_endpoint"] == "POST /portfolio/trades"
    assert by_id["UC-33"]["gap_issue"] is None and not by_id["UC-33"].get("gap_kind")
    assert (
        by_id["UC-34"]["component"] == "HoldingDetail"
        and by_id["UC-34"]["backend_endpoint"] == "POST /portfolio/{ticker}/dividends"
        and by_id["UC-34"]["gap_issue"] is None
    )
    assert by_id["UC-39"]["gap_issue"] is None and not by_id["UC-39"].get("gap_kind")
    assert (
        by_id["UC-31"]["component"] == "Workbench"
        and by_id["UC-31"]["backend_endpoint"] == "POST /reconciliation/adjustments"
        and by_id["UC-31"]["gap_issue"] is None
    )
    assert (
        by_id["UC-12"]["ui_surface"] == "/upload?mode=receipt"
        and by_id["UC-12"]["component"] == "StatementUploader"
        and by_id["UC-12"]["gap_issue"] is None
    )

    md_path = _repo_root() / "docs/reference/user-cases.md"
    assert md_path.exists(), f"Reference doc missing at {md_path}"
    md_text = md_path.read_text(encoding="utf-8")
    assert md_text == render_user_cases_doc(data), (
        "docs/reference/user-cases.md is out of sync with common/meta/extension/generate_user_cases_doc.py"
    )
    row_pattern = re.compile(
        r"^\|\s*\*\*(UC-\d{2})\*\*\s*\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|\s*(.*?)\s*\|\s*[^|]*\|\s*`([^`]+)`\s*·\s*`([^`]+)`\s*\|\s*\[`([^`]+)`\]\([^)]+\)\s*\|\s*`([^`]+)`\s*\|$"
    )
    parsed_rows: dict[str, dict[str, str]] = {}
    for line in md_text.splitlines():
        match = row_pattern.match(line.strip())
        if not match:
            continue
        uc_id = match.group(1)
        name_match = re.match(r"^(.*?)<br>\*\((.*?)\)\*$", match.group(4))
        assert name_match is not None, (
            f"{uc_id} markdown name cell malformed: {match.group(4)}"
        )
        parsed_rows[uc_id] = {
            "level": match.group(2),
            "required_proof_mode": match.group(3),
            "name": name_match.group(1),
            "title": name_match.group(2),
            "ui_surface": match.group(5),
            "backend_endpoint": match.group(6),
            "backend_test_ref": match.group(7),
            "contract_cell": match.group(8),
        }

    assert set(parsed_rows.keys()) == set(by_id.keys())
    for uc_id, ssot_uc in sorted(by_id.items()):
        md_row = parsed_rows[uc_id]
        for field in (
            "level",
            "required_proof_mode",
            "name",
            "title",
            "ui_surface",
            "backend_endpoint",
            "backend_test_ref",
        ):
            assert md_row[field] == ssot_uc[field], (
                f"{uc_id} markdown field '{field}' drifted: md={md_row[field]!r} vs ssot={ssot_uc[field]!r}"
            )
        expected_contract = format_contract_status_cell(ssot_uc)
        assert md_row["contract_cell"] == expected_contract, (
            f"{uc_id} markdown contract drifted: md={md_row['contract_cell']!r} vs expected={expected_contract!r}"
        )


def test_core_journey_checkpoints_map_to_valid_user_cases() -> None:
    checkpoints_path = (
        _repo_root() / "common/testing/data/core-journey-checkpoints.json"
    )
    assert checkpoints_path.is_file(), f"Missing {checkpoints_path}"
    payload = json.loads(checkpoints_path.read_text(encoding="utf-8"))
    by_id = {c["uc_id"] for c in _all_user_cases()}
    assert payload.get("version") == 2 and "checkpoints" not in payload
    proofs = payload.get("proofs") or []
    assert proofs, "core-journey-checkpoints.json must declare proofs"
    for proof in proofs:
        assert "reaches" not in proof
        uc_ids = proof.get("uc_ids")
        assert isinstance(uc_ids, list) and uc_ids, (
            f"Proof {proof.get('test')} missing non-empty uc_ids"
        )
        unknown = [uid for uid in uc_ids if uid not in by_id]
        assert not unknown, (
            f"Proof {proof.get('test')} references unknown UC IDs: {unknown}"
        )

    from common.testing.quality_board import _expected_domain_invariant_files
    from common.testing.invariant_core import ALL_INVARIANT_CORE_FILES

    domains = _load_ssot_registry().get("domains", [])
    covered = set().union(*(_expected_domain_invariant_files(d) for d in domains))
    assert ALL_INVARIANT_CORE_FILES <= covered, (
        f"Orphaned ALL_INVARIANT_CORE_FILES: {sorted(ALL_INVARIANT_CORE_FILES - covered)}"
    )


def test_user_case_contract_evaluator_live_verdicts_and_doc_sync() -> None:
    repo_root = _repo_root()
    data = _load_ssot_registry()
    domains = data.get("domains", [])
    totals = summarize_registry_contracts(domains)
    assert totals["total"] == 50
    assert 12 <= totals["core"] <= 20

    assert (
        derive_contract_status({"gap_issue": "#1", "gap_kind": "gap"})
        == ContractStatus.GAP
    )
    assert (
        derive_contract_status({"gap_issue": "#1", "gap_kind": "partial"})
        == ContractStatus.PARTIAL
    )
    assert (
        derive_contract_status(
            {
                "backend_test_ref": "apps/backend/tests/a.py",
                "frontend_test_ref": "apps/frontend/src/a.test.ts",
                "e2e_test_ref": "tests/e2e/a.py",
                "required_proof_mode": ProofMode.DETERMINISTIC_E2E.value,
                "benchmark_cases": [],
            }
        )
        == ContractStatus.READY
    )
    assert (
        derive_contract_status(
            {
                "backend_test_ref": "apps/backend/tests/a.py",
                "frontend_test_ref": "apps/frontend/src/a.test.ts",
                "e2e_test_ref": "tests/e2e/a.py",
                "required_proof_mode": ProofMode.LLM_SEMANTIC_E2E.value,
                "benchmark_cases": [],
            }
        )
        == ContractStatus.GAP
    )

    det_uc = {
        "backend_test_ref": "apps/backend/tests/be.py",
        "frontend_test_ref": "apps/frontend/src/fe.test.ts",
        "e2e_test_ref": "tests/e2e/e2e.py",
        "required_proof_mode": ProofMode.DETERMINISTIC_E2E.value,
        "benchmark_cases": [],
    }
    pass_rec = {"passed": 2, "failed": 0, "skipped": 0, "errors": 0}
    ci_ok = {
        "apps/backend/tests/be.py": pass_rec,
        "apps/frontend/src/fe.test.ts": pass_rec,
    }
    e2e_ok = {"tests/e2e/e2e.py": pass_rec}

    assert (
        evaluate_uc_live_verdict(
            det_uc,
            ci_file_results=ci_ok,
            ci_fresh=True,
            e2e_file_results=e2e_ok,
            benchmark_case_verdicts={},
            audit_fresh=True,
        )["verdict"]
        == LiveVerdict.PASS.value
    )
    assert (
        evaluate_uc_live_verdict(
            det_uc,
            ci_file_results=ci_ok,
            ci_fresh=False,
            e2e_file_results=e2e_ok,
            benchmark_case_verdicts={},
            audit_fresh=True,
        )["verdict"]
        == LiveVerdict.STALE.value
    )
    assert (
        evaluate_uc_live_verdict(
            det_uc,
            ci_file_results=ci_ok,
            ci_fresh=True,
            e2e_file_results={
                "tests/e2e/e2e.py": {
                    "passed": 1,
                    "failed": 0,
                    "skipped": 1,
                    "errors": 0,
                }
            },
            benchmark_case_verdicts={},
            audit_fresh=True,
        )["verdict"]
        == LiveVerdict.FAIL.value
    )

    llm_uc = {
        **det_uc,
        "required_proof_mode": ProofMode.LLM_SEMANTIC_E2E.value,
        "benchmark_cases": ["1"],
    }
    assert (
        evaluate_uc_live_verdict(
            llm_uc,
            ci_file_results=ci_ok,
            ci_fresh=True,
            e2e_file_results=e2e_ok,
            benchmark_case_verdicts={"1": "PASS"},
            audit_fresh=True,
        )["verdict"]
        == LiveVerdict.PASS.value
    )
    assert (
        evaluate_uc_live_verdict(
            llm_uc,
            ci_file_results=ci_ok,
            ci_fresh=True,
            e2e_file_results=e2e_ok,
            benchmark_case_verdicts={"1": "FAIL"},
            audit_fresh=True,
        )["verdict"]
        == LiveVerdict.FAIL.value
    )
    # E2E proof never falls back to ci_file_results when absent from scheduled_audit e2e_file_results.
    assert (
        evaluate_uc_live_verdict(
            det_uc,
            ci_file_results={**ci_ok, "tests/e2e/e2e.py": pass_rec},
            ci_fresh=True,
            e2e_file_results={},
            benchmark_case_verdicts={},
            audit_fresh=True,
        )["verdict"]
        == LiveVerdict.STALE.value
    )
    # Benchmark cases declared on deterministic_e2e UCs remain enforced and FAIL on ERROR/SKIPPED/FAIL.
    assert (
        evaluate_uc_live_verdict(
            {**det_uc, "benchmark_cases": ["3"]},
            ci_file_results=ci_ok,
            ci_fresh=True,
            e2e_file_results=e2e_ok,
            benchmark_case_verdicts={"3": "FAIL"},
            audit_fresh=True,
        )["verdict"]
        == LiveVerdict.FAIL.value
    )
    for bad_state in ("ERROR", "SKIPPED"):
        assert (
            evaluate_uc_live_verdict(
                {**det_uc, "benchmark_cases": ["3"]},
                ci_file_results=ci_ok,
                ci_fresh=True,
                e2e_file_results=e2e_ok,
                benchmark_case_verdicts={"3": bad_state},
                audit_fresh=True,
            )["verdict"]
            == LiveVerdict.FAIL.value
        )

    assert (
        evaluate_uc_live_verdict(
            {**det_uc, "gap_issue": "#3156", "gap_kind": "partial"},
            ci_file_results=ci_ok,
            ci_fresh=True,
            e2e_file_results=e2e_ok,
            benchmark_case_verdicts={},
            audit_fresh=True,
        )["verdict"]
        == LiveVerdict.GAP.value
    )
    # Active failure must surface as FAIL even when gap_issue is set (UC-02/UC-17 truthfulness).
    assert (
        evaluate_uc_live_verdict(
            {**det_uc, "gap_issue": "#3156", "gap_kind": "partial"},
            ci_file_results={
                **ci_ok,
                "apps/backend/tests/be.py": {
                    "passed": 0,
                    "failed": 1,
                    "skipped": 0,
                    "errors": 0,
                },
            },
            ci_fresh=True,
            e2e_file_results=e2e_ok,
            benchmark_case_verdicts={},
            audit_fresh=True,
        )["verdict"]
        == LiveVerdict.FAIL.value
    )
    # ::node_id references require matching test_nodes entry and never pass from another test in the same file.
    node_uc = {**det_uc, "e2e_test_ref": "tests/e2e/e2e.py::test_specific_uc"}
    assert (
        evaluate_uc_live_verdict(
            node_uc,
            ci_file_results=ci_ok,
            ci_fresh=True,
            e2e_file_results=e2e_ok,
            e2e_node_results={"tests/e2e/e2e.py::test_other": pass_rec},
            benchmark_case_verdicts={},
            audit_fresh=True,
        )["verdict"]
        == LiveVerdict.STALE.value
    )
    assert (
        evaluate_uc_live_verdict(
            node_uc,
            ci_file_results=ci_ok,
            ci_fresh=True,
            e2e_file_results=e2e_ok,
            e2e_node_results={"tests/e2e/e2e.py::test_specific_uc": pass_rec},
            benchmark_case_verdicts={},
            audit_fresh=True,
        )["verdict"]
        == LiveVerdict.PASS.value
    )
    assert (
        evaluate_uc_live_verdict(
            node_uc,
            ci_file_results=ci_ok,
            ci_fresh=True,
            e2e_file_results=e2e_ok,
            e2e_node_results={
                "tests/e2e/e2e.py::test_specific_uc": {
                    "passed": 0,
                    "failed": 1,
                    "skipped": 0,
                    "errors": 0,
                }
            },
            benchmark_case_verdicts={},
            audit_fresh=True,
        )["verdict"]
        == LiveVerdict.FAIL.value
    )
    # Corrupt XML sentinel turns missing legs into FAIL instead of STALE.
    corrupt_rec = {
        "passed": 0,
        "failed": 0,
        "skipped": 0,
        "errors": 1,
        "total": 1,
        "status": "fail",
    }
    assert (
        evaluate_uc_live_verdict(
            det_uc,
            ci_file_results={
                "apps/frontend/src/fe.test.ts": pass_rec,
                CORRUPT_XML_SENTINEL: corrupt_rec,
            },
            ci_fresh=True,
            e2e_file_results=e2e_ok,
            benchmark_case_verdicts={},
            audit_fresh=True,
        )["verdict"]
        == LiveVerdict.FAIL.value
    )
    assert (
        evaluate_uc_live_verdict(
            det_uc,
            ci_file_results=ci_ok,
            ci_fresh=True,
            e2e_file_results={CORRUPT_XML_SENTINEL: corrupt_rec},
            benchmark_case_verdicts={},
            audit_fresh=True,
        )["verdict"]
        == LiveVerdict.FAIL.value
    )

    by_id = {c["uc_id"]: c for c in _all_user_cases()}
    assert (
        by_id["UC-46"]["e2e_test_ref"]
        == "tests/e2e/test_gxs_browser_journey.py::test_gxs_browser_upload_to_saved_package"
    )

    md_text = (repo_root / "docs/reference/user-cases.md").read_text(encoding="utf-8")
    assert "## 2. Domain & Static Contract Readiness Matrix" in md_text
    assert (
        f"| **Total** | **11 Domains** | **{totals['total']}** | **{totals['core']}** | **{totals['edge']}** "
        f"| **{totals[ContractStatus.READY.value]}** | **{totals[ContractStatus.PARTIAL.value]}** | **{totals[ContractStatus.GAP.value]}** |"
        in md_text
    )


@pytest.mark.parametrize(
    "uc", _all_user_cases(), ids=lambda c: f"{c['uc_id']}_{c['name'][:20]}"
)
def test_each_user_case_has_valid_contracts_and_test_evidence(uc: dict) -> None:
    repo_root = _repo_root()
    for banned in ("test_ref", "status", "legacy_" + "flow_id", "owning_" + "packages"):
        assert banned not in uc, f"{uc['uc_id']} must not carry {banned}"
    assert uc["level"] in {UCLevel.CORE.value, UCLevel.EDGE.value}
    assert uc["required_proof_mode"] in {
        ProofMode.DETERMINISTIC_E2E.value,
        ProofMode.LLM_SEMANTIC_E2E.value,
    }
    assert uc["driving_domain"] == uc["domain_id"]
    assert uc["driving_domain"] in PACKAGE_LAYER
    assert isinstance(uc["supporting_domains"], list)
    assert set(uc["supporting_domains"]).issubset(PACKAGE_LAYER)
    assert uc["driving_domain"] not in uc["supporting_domains"]

    assert uc["name"].strip(), f"{uc['uc_id']} missing name"
    assert uc["title"].strip(), f"{uc['uc_id']} missing title"
    assert uc["ui_surface"].startswith("/"), f"{uc['uc_id']} invalid ui_surface"
    assert uc["backend_endpoint"].strip(), f"{uc['uc_id']} missing backend_endpoint"
    assert uc["invariant"].strip(), f"{uc['uc_id']} missing invariant"

    gap_issue = uc.get("gap_issue")
    if gap_issue is not None:
        assert isinstance(gap_issue, str) and GAP_ISSUE_PATTERN.fullmatch(gap_issue), (
            f"{uc['uc_id']} gap_issue must read '#N' or '#N, #M': {gap_issue!r}"
        )
        assert uc.get("gap_kind") in {"partial", "gap"}, (
            f"{uc['uc_id']} gap_issue requires gap_kind"
        )
    else:
        assert "gap_kind" not in uc, (
            f"{uc['uc_id']} must not set gap_kind without gap_issue"
        )

    method, raw_path = uc["backend_endpoint"].split(" ", 1)
    norm_path = _normalize_openapi_path(raw_path)
    norm_api_path = _normalize_openapi_path(f"/api{raw_path}")
    openapi_paths = _load_normalized_openapi_paths()
    matched_methods = openapi_paths.get(norm_path, set()) | openapi_paths.get(
        norm_api_path, set()
    )
    assert method.lower() in matched_methods, (
        f"{uc['uc_id']} backend_endpoint '{uc['backend_endpoint']}' not found in apps/frontend/openapi.json"
    )

    comp = uc["component"].strip()
    assert comp, f"{uc['uc_id']} missing component"
    stems, combined_source = _load_frontend_component_index()
    has_component = (
        comp in stems
        or f"function {comp}" in combined_source
        or f"const {comp}" in combined_source
    )
    assert has_component, (
        f"{uc['uc_id']} component '{comp}' not found under apps/frontend/src/"
    )

    assert uc["backend_test_ref"].startswith("apps/backend/tests/"), (
        f"{uc['uc_id']} backend_test_ref must live under apps/backend/tests/: {uc['backend_test_ref']}"
    )
    assert uc["frontend_test_ref"].startswith("apps/frontend/src/"), (
        f"{uc['uc_id']} frontend_test_ref must live under apps/frontend/src/: {uc['frontend_test_ref']}"
    )

    for ref_key in ("backend_test_ref", "frontend_test_ref"):
        ref_val = uc.get(ref_key)
        assert ref_val and ref_val.strip(), f"{uc['uc_id']} missing {ref_key}"
        _assert_real_test_file(repo_root, ref_val, f"{uc['uc_id']} {ref_key}")

    e2e_ref = uc.get("e2e_test_ref")
    if uc["level"] == UCLevel.CORE.value:
        assert e2e_ref and str(e2e_ref).strip(), (
            f"{uc['uc_id']} is core and must declare an unmocked e2e_test_ref"
        )
    if e2e_ref:
        _assert_real_test_file(repo_root, e2e_ref, f"{uc['uc_id']} e2e_test_ref")
        e2e_file = normalize_test_ref_file(e2e_ref)
        assert e2e_file is not None
        e2e_text = (repo_root / e2e_file).read_text(encoding="utf-8")
        for forbidden_mock in ("page.route(", "context.route(", "installApiMocks("):
            assert forbidden_mock not in e2e_text, (
                f"{uc['uc_id']} e2e_test_ref {e2e_ref} uses mocked routing ({forbidden_mock})"
            )
        if uc["required_proof_mode"] == ProofMode.LLM_SEMANTIC_E2E.value:
            assert "@pytest.mark.llm" in e2e_text, (
                f"{uc['uc_id']} declares llm_semantic_e2e but {e2e_ref} lacks @pytest.mark.llm"
            )

    for bench_case in uc.get("benchmark_cases", []):
        assert isinstance(bench_case, str) and bench_case.strip(), (
            f"{uc['uc_id']} invalid benchmark_cases entry"
        )
        bench_file = repo_root / "tests/benchmarks/cases" / f"case_{bench_case}.py"
        assert bench_file.exists(), (
            f"{uc['uc_id']} benchmark case file missing: {bench_file}"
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
                stripped = re.sub(r"\{(?:_qs|q)[^}]*\}", "", ep.removeprefix("/api"))
                norm = _normalize_openapi_path(stripped)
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
    """Ban vi.mock of a proven UC's own declared component and verify all benchmark-linked UC endpoints."""
    repo_root = _repo_root()
    cases = _all_user_cases()
    by_id = {c["uc_id"]: c for c in cases}

    for uc in cases:
        if uc.get("gap_kind") in {"gap", "partial"}:
            continue
        comp = uc["component"].strip()
        fe_ref = repo_root / uc["frontend_test_ref"]
        fe_text = fe_ref.read_text(encoding="utf-8")
        mock_pattern = re.compile(rf"""vi\.mock\(\s*["'][^"']*/{re.escape(comp)}["']""")
        assert not mock_pattern.search(fe_text), (
            f"{uc['uc_id']} frontend_test_ref {uc['frontend_test_ref']} mocks its own declared component {comp}"
        )
        assert comp in _frontend_transitive_source(uc["frontend_test_ref"]), (
            f"{uc['uc_id']} frontend_test_ref {uc['frontend_test_ref']} never reaches declared component {comp}"
        )
        method, raw_path = uc["backend_endpoint"].split(" ", 1)
        assert (method.upper(), raw_path) not in NON_UI_OPERATION_ALLOWLIST, (
            f"{uc['uc_id']} endpoint '{uc['backend_endpoint']}' is still in NON_UI_OPERATION_ALLOWLIST without gap_issue"
        )

    assert by_id["UC-50"]["benchmark_cases"] == ["1"]
    assert (
        by_id["UC-50"]["frontend_test_ref"]
        == "apps/frontend/src/__tests__/chatPage.test.tsx"
    )
    assert derive_contract_status(by_id["UC-50"]) == ContractStatus.READY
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
    checked_bench_ucs = 0
    for uc in cases:
        if not uc.get("benchmark_cases"):
            continue
        checked_bench_ucs += 1
        _, raw_path = uc["backend_endpoint"].split(" ", 1)
        norm_path = _normalize_openapi_path(raw_path)
        for cid in uc["benchmark_cases"]:
            eps = _case_endpoints(repo_root, cid, runner_eps)
            assert norm_path in eps, (
                f"{uc['uc_id']} benchmark case {cid} does not exercise {uc['backend_endpoint']} (found: {sorted(eps)})"
            )
    assert checked_bench_ucs >= 25
