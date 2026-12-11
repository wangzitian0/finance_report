"""Single source of truth for the L3 financial and security invariant core."""

from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path
from typing import Any

INVARIANT_CORE_PILLARS: dict[str, tuple[str, ...]] = {
    "double_entry_conservation": (
        "apps/backend/tests/ledger/test_accounting_equation.py",
        "apps/backend/tests/ledger/test_entry_and_balance_unit.py",
        "apps/backend/tests/ledger/test_accounting_integration.py",
        "apps/backend/tests/ledger/test_opening_input_guards.py",
        "apps/backend/tests/ledger/test_multicurrency_integrity.py",
        "apps/backend/tests/ledger/test_ledger_authority_boundary.py",
        "apps/backend/tests/extraction/test_validation.py",
        "apps/backend/tests/ledger/test_fx_transfer.py",
        "apps/backend/tests/reporting/test_balance_sheet_invariants.py",
        "apps/backend/tests/reporting/test_equation_diagnostics.py",
    ),
    "decimal_precision": (
        "apps/backend/tests/audit/money/test_money.py",
        "apps/backend/tests/audit/money/test_money_adopt.py",
        "apps/backend/tests/schemas/test_schemas.py",
        "apps/backend/tests/reporting/test_balance_sheet_translation_rounding.py",
        "apps/backend/tests/reporting/test_pure_reporting_calculators.py",
        "apps/backend/tests/reporting/test_report_csv.py",
        "apps/backend/tests/portfolio/test_pure_valuation_calculator.py",
        "apps/frontend/src/lib/audit/money/money.conformance.test.ts",
        "apps/frontend/src/lib/audit/money/format.test.ts",
        "apps/frontend/src/lib/audit/money/currency.test.ts",
        "apps/frontend/src/lib/audit/quantity/quantity.conformance.test.ts",
        "apps/frontend/src/lib/audit/ratio/ratio.conformance.test.ts",
        "apps/frontend/src/lib/audit/ratio/format.test.ts",
        "apps/frontend/src/__tests__/contractTypes.test.ts",
    ),
    "three_statement_articulation": (
        "apps/backend/tests/reporting/test_bench_articulation_matrix.py",
        "apps/backend/tests/reporting/test_cash_flow_invariants.py",
        "apps/backend/tests/reporting/test_net_worth_one_definition.py",
        "apps/backend/tests/reporting/test_cross_endpoint_parity.py",
        "apps/backend/tests/reporting/test_financial_logic_audit.py",
        "apps/backend/tests/reporting/test_cash_event_projection.py",
        "apps/backend/tests/reporting/test_net_income_average_rates.py",
        "apps/backend/tests/reporting/test_report_integrity.py",
        "apps/backend/tests/integration/test_three_statement_seam_invariants.py",
    ),
    "ledger_and_fact_schema_invariants": (
        "apps/backend/tests/ledger/test_ledger_schema_invariants.py",
        "apps/backend/tests/infra/test_financial_fact_schema_invariants.py",
        "apps/backend/tests/infra/test_audit_anchor_schema_invariants.py",
        "apps/backend/tests/schema_migrations/test_trigger_function_drift.py",
        "apps/backend/tests/infra/test_schema_guardrails.py",
        "apps/backend/tests/platform/test_outbox_atomicity.py",
    ),
    "multi_tenant_isolation": (
        "apps/backend/tests/integration/test_cross_user_report_isolation_e2e.py",
        "apps/backend/tests/api/test_multi_tenant_idor_matrix.py",
        "apps/backend/tests/ledger/test_account_parent_ownership.py",
        "apps/backend/tests/identity/test_account_purge.py",
        "apps/backend/tests/api/test_evidence_lineage_router.py",
    ),
    "authz_and_route_boundaries": (
        "apps/backend/tests/identity/test_auth_router.py",
        "apps/backend/tests/infra/test_rate_limit.py",
        "apps/backend/tests/infra/test_router_contract.py",
        "apps/frontend/src/__tests__/auth.test.ts",
        "apps/frontend/src/__tests__/middleware.test.ts",
    ),
    "pii_redaction_and_sanitization": (
        "apps/backend/tests/ai/test_pii_redaction.py",
        "apps/backend/tests/infra/test_snapshot_anonymizer.py",
        "apps/backend/tests/infra/test_logger.py",
    ),
}

ALL_INVARIANT_CORE_FILES: frozenset[str] = frozenset(
    path for paths in INVARIANT_CORE_PILLARS.values() for path in paths
)
BACKEND_INVARIANT_CORE_FILES: frozenset[str] = frozenset(
    path for path in ALL_INVARIANT_CORE_FILES if path.startswith("apps/backend/")
)
BACKEND_INVARIANT_CORE_REL_FILES: frozenset[str] = frozenset(
    path.removeprefix("apps/backend/") for path in BACKEND_INVARIANT_CORE_FILES
)
FRONTEND_INVARIANT_CORE_FILES: frozenset[str] = frozenset(
    path for path in ALL_INVARIANT_CORE_FILES if path.startswith("apps/frontend/")
)
FRONTEND_INVARIANT_CORE_REL_FILES: frozenset[str] = frozenset(
    path.removeprefix("apps/frontend/") for path in FRONTEND_INVARIANT_CORE_FILES
)

SCHEMA_MIGRATION_INVARIANT_REL_FILES: frozenset[str] = frozenset(
    path
    for path in BACKEND_INVARIANT_CORE_REL_FILES
    if path.startswith("tests/schema_migrations/")
)
BACKEND_INTEGRATION_INVARIANT_REL_FILES: frozenset[str] = frozenset(
    path
    for path in BACKEND_INVARIANT_CORE_REL_FILES
    if path.startswith("tests/integration/")
)
BACKEND_UNIT_INVARIANT_REL_FILES: frozenset[str] = frozenset(
    BACKEND_INVARIANT_CORE_REL_FILES
    - SCHEMA_MIGRATION_INVARIANT_REL_FILES
    - BACKEND_INTEGRATION_INVARIANT_REL_FILES
)

LANE_EXPECTED_FILES: dict[str, frozenset[str]] = {
    "schema-migrations": SCHEMA_MIGRATION_INVARIANT_REL_FILES,
    "backend": BACKEND_UNIT_INVARIANT_REL_FILES,
    "backend-integration": BACKEND_INTEGRATION_INVARIANT_REL_FILES,
    "frontend-vitest": FRONTEND_INVARIANT_CORE_REL_FILES,
}

_REL_FILE_TO_MODULE: dict[str, str] = {
    rel: rel.removesuffix(".py").replace("/", ".")
    for rel in sorted(BACKEND_INVARIANT_CORE_REL_FILES)
}


def _matching_invariant_file(classname: str, file_attr: str) -> str | None:
    if file_attr:
        normalized = file_attr.replace("\\", "/")
        backend_rel = normalized.removeprefix("apps/backend/")
        if backend_rel in _REL_FILE_TO_MODULE:
            return backend_rel
        frontend_rel = normalized.removeprefix("apps/frontend/")
        if frontend_rel in FRONTEND_INVARIANT_CORE_REL_FILES:
            return frontend_rel
    norm_cls = classname.replace("\\", "/").removeprefix("apps/frontend/")
    if norm_cls in FRONTEND_INVARIANT_CORE_REL_FILES:
        return norm_cls
    for rel, mod in _REL_FILE_TO_MODULE.items():
        if classname == mod or classname.startswith(mod + "."):
            return rel
    return None


def summarize_junit_xmls(
    xml_paths: Sequence[Path],
    *,
    expected_lanes: Sequence[str] = (),
) -> dict[str, Any] | None:
    """Aggregate pytest and Vitest JUnit XML results filtered to L3 invariant_core files."""
    passed = 0
    failed = 0
    skipped = 0
    errors = 0
    files_covered: set[str] = set()
    unreadable_xmls: list[str] = []

    unknown_lanes = [lane for lane in expected_lanes if lane not in LANE_EXPECTED_FILES]
    if unknown_lanes:
        raise ValueError(f"Unknown invariant_core lane(s): {unknown_lanes}")

    expected_files = sorted(
        {f for lane in expected_lanes for f in LANE_EXPECTED_FILES[lane]}
    )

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
            unreadable_xmls.append(path.as_posix())
            continue
        for case in tree.getroot().iter("testcase"):
            matched = _matching_invariant_file(
                case.get("classname") or "",
                case.get("file") or "",
            )
            if matched is None:
                continue
            files_covered.add(matched)
            if case.find("failure") is not None:
                failed += 1
            elif case.find("error") is not None:
                errors += 1
            elif case.find("skipped") is not None:
                skipped += 1
            else:
                passed += 1

    total = passed + failed + skipped + errors
    missing_files = sorted(set(expected_files) - files_covered)
    if total == 0 and not expected_files and not unreadable_xmls:
        return None
    ok = (
        failed == 0
        and errors == 0
        and skipped == 0
        and passed > 0
        and not unreadable_xmls
        and not missing_files
    )
    return {
        "ok": ok,
        "status": "pass" if ok else "fail",
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "errors": errors,
        "total": total,
        "files_covered": sorted(files_covered),
        "expected_lanes": list(expected_lanes),
        "missing_files": missing_files,
        "unreadable_xmls": unreadable_xmls,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Summarize backend and frontend L3 invariant_core tests from JUnit XML files."
    )
    parser.add_argument("--junit-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--expect-lane",
        action="append",
        choices=sorted(LANE_EXPECTED_FILES),
        default=[],
        help="Require every invariant_core file in the given CI lane to appear with passed tests.",
    )
    parser.add_argument(
        "--fail-on-error",
        action="store_true",
        help="Exit non-zero when no invariant_core testcases match, files are missing, any fail/error/skip, or XML is unreadable.",
    )
    args = parser.parse_args(argv)

    xml_paths = sorted(args.junit_dir.rglob("*.xml")) if args.junit_dir.is_dir() else []
    summary = summarize_junit_xmls(xml_paths, expected_lanes=args.expect_lane)
    if summary is None:
        print(
            f"No invariant_core JUnit testcases found under {args.junit_dir}; skipping output."
        )
        return 1 if args.fail_on_error else 0
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(f"Wrote invariant_core summary to {args.output}")
    if args.fail_on_error and not summary["ok"]:
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
