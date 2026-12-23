"""Test execution matrix as code — the SSOT for test placement and selection."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class PathRule:
    """One path-prefix -> execution-stage classification rule."""

    path: str
    stage: str
    ci_required: bool


PATH_RULES: tuple[PathRule, ...] = (
    PathRule("apps/backend/tests/integration/", "backend_integration", True),
    PathRule("apps/backend/tests/", "backend_ci", True),
    PathRule("apps/frontend/src/", "frontend_vitest", True),
    PathRule("tests/tooling/", "tooling_ci", True),
    PathRule("tests/e2e/", "deployment_e2e", True),
)


def classify_stage(path: str) -> str | None:
    """Return the execution stage for a repo-relative test path (first match)."""
    return next((rule.stage for rule in PATH_RULES if path.startswith(rule.path)), None)


@dataclass(frozen=True)
class CiPathLanes:
    """Positive CI lane requirements for a single repository path."""

    heavy_required: bool
    backend_required: bool
    vitest_required: bool
    tooling_required: bool
    frontend_changed: bool
    e2e_smoke_required: bool


CI_LIGHTWEIGHT_EXACT: frozenset[str] = frozenset(
    {
        "AGENTS.md",
        "README.md",
        "vision.md",
        ".github/copilot-instructions.md",
        ".github/workflows/docs.yml",
    }
)
CI_LIGHTWEIGHT_PREFIXES: tuple[str, ...] = ("docs/",)
CI_DEFINITION_PATHS: frozenset[str] = frozenset(
    {
        ".github/workflows/ci.yml",
        "common/testing/change_classifier.py",
        "common/testing/ci_lanes.py",
        "common/testing/image_release.py",
        "common/testing/image_stack.sh",
        "common/testing/matrix.py",
        "common/testing/preflight.py",
    }
)
CI_TOOLING_ONLY_PREFIXES: tuple[str, ...] = ("tests/tooling/", "common/testing/")
CI_BACKEND_PREFIXES: tuple[str, ...] = ("apps/backend/",)
# Read by the backend tests although they live outside apps/backend/.
CI_BACKEND_TEST_INPUT_PREFIXES: tuple[str, ...] = (
    "tests/fixtures/",
    "tests/e2e/fixtures/",
    "common/testing/__init__.py",
    "common/testing/db_isolation.py",
    "tests/benchmarks/oracles.py",
    "common/testing/journey_books.py",
)
# Read by the browser smoke harness.
CI_E2E_INPUT_PREFIXES: tuple[str, ...] = (
    "tests/e2e/",
    "tests/benchmarks/",
    "common/testing/provider_gate.py",
    "common/testing/sse_chat.py",
    "common/testing/test_selection.py",
    "common/testing/test_timing.py",
)
CI_FRONTEND_PREFIXES: tuple[str, ...] = ("apps/frontend/",)
CI_SHARED_FAIL_CLOSED_EXACT: frozenset[str] = frozenset({"runtime-hooks.manifest.json"})
CI_SHARED_FAIL_CLOSED_PREFIXES: tuple[str, ...] = ("common/",)

_FAIL_CLOSED_ALL = CiPathLanes(True, True, True, True, True, True)
_FAIL_CLOSED_SHARED = CiPathLanes(True, True, True, True, False, True)
# No heavy lane, but the tooling contracts still read these (AGENTS.md pin).
_LIGHTWEIGHT_ONLY = CiPathLanes(False, False, False, True, False, False)
_BACKEND_ONLY = CiPathLanes(True, True, False, True, False, True)
_FRONTEND_ONLY = CiPathLanes(True, False, True, True, True, True)
_E2E_ONLY = CiPathLanes(True, False, False, True, False, True)
_TOOLING_ONLY = CiPathLanes(True, False, False, True, False, False)


def classify_ci_path(path: str) -> CiPathLanes:
    """Return positive CI lane flags for one normalized repo-relative path."""
    if path in CI_DEFINITION_PATHS:
        return _FAIL_CLOSED_ALL
    if path in CI_LIGHTWEIGHT_EXACT or path.startswith(CI_LIGHTWEIGHT_PREFIXES):
        return _LIGHTWEIGHT_ONLY
    if path.startswith((*CI_BACKEND_PREFIXES, *CI_BACKEND_TEST_INPUT_PREFIXES)):
        return _BACKEND_ONLY
    if path.startswith(CI_FRONTEND_PREFIXES):
        return _FRONTEND_ONLY
    if path.startswith(CI_E2E_INPUT_PREFIXES):
        return _E2E_ONLY
    if path.startswith(CI_TOOLING_ONLY_PREFIXES):
        return _TOOLING_ONLY
    if path in CI_SHARED_FAIL_CLOSED_EXACT or path.startswith(
        CI_SHARED_FAIL_CLOSED_PREFIXES
    ):
        return _FAIL_CLOSED_SHARED
    return _FAIL_CLOSED_ALL


NEEDS_LLM_PROVIDER = "llm_provider"
NEEDS_MARKET_DATA = "market_data"
NEEDS_DEPLOYED_ENV = "deployed_env"
NEEDS_STATE_SENSITIVE = "state_sensitive"
NEEDS_LOCAL_LLM_STUB = "local_llm_stub"
NEEDS_SOAK = "soak"

SMOKE_DUPLICATE_E2E_FILES: frozenset[str] = frozenset(
    {
        "tests/e2e/test_production_readonly_smoke.py",
    }
)
_DOCUMENT_FLOWS_FILE = "tests/e2e/test_document_type_flows.py"
_SURFACE_SMOKE_FILE = "tests/e2e/test_runtime_surface_smoke.py"
AUDIT_REPLAY_OVERLAP_FILES: frozenset[str] = frozenset(
    {
        "tests/e2e/test_statement_full_journey.py",
        "tests/e2e/test_zero_click_statement_journey.py",
    }
)


@dataclass(frozen=True)
class E2ERow:
    """Named ownership row for one root E2E spec file."""

    file: str
    needs: tuple[str, ...]
    audited: bool
    reason: str
    frontend_paths: tuple[str, ...] = ()

    @property
    def core_e2e(self) -> bool:
        return (
            self.audited
            and NEEDS_LLM_PROVIDER not in self.needs
            and NEEDS_MARKET_DATA not in self.needs
            and NEEDS_LOCAL_LLM_STUB not in self.needs
            and NEEDS_SOAK not in self.needs
            and self.file not in SMOKE_DUPLICATE_E2E_FILES
        )


def _e2e(
    name: str,
    needs: tuple[str, ...] = (),
    reason: str = "Real AI/OCR provider (llm marker); audit-replay corpus.",
    *,
    frontend_paths: tuple[str, ...] = (),
) -> E2ERow:
    return E2ERow(
        f"tests/e2e/{name}",
        needs=needs,
        audited=True,
        reason=reason,
        frontend_paths=frontend_paths,
    )


E2E_ROWS: tuple[E2ERow, ...] = (
    # LPT + pytest-xdist startup-pair order for core_e2e (-n 4):
    # xdist LoadScheduling deals 2 items per worker at startup; interleave one
    # heavy multi-statement journey with one fast single-test spec in each
    # initial pair so the sparse_then_fill journey never shares a worker with another slow one.
    _e2e(
        "test_confidence_metrics_journey.py",
        (NEEDS_DEPLOYED_ENV,),
        "Core-journey proof UC-20 (#2370): deterministic core_e2e.",
    ),
    _e2e(
        "test_sparse_then_fill_journey.py",
        (NEEDS_DEPLOYED_ENV,),
        "Core-journey proof UC-06/UC-42/UC-43/UC-45 (#2976, #2370, #3479): one four-month upload-and-approve journey, deterministic core_e2e.",
    ),
    _e2e(
        "test_auth_flows.py",
        (NEEDS_STATE_SENSITIVE,),
        "Registration/auth state-sensitive workflow; staging responsibility.",
        frontend_paths=(
            "apps/frontend/src/app/login/",
            "apps/frontend/src/app/frontend-version.json/",
        ),
    ),
    _e2e(
        "test_transfer_processing_journey.py",
        (NEEDS_DEPLOYED_ENV,),
        "Core-journey proof UC-27/UC-28 (#2384): deterministic core_e2e.",
    ),
    _e2e(
        "test_opening_balance_browser_journey.py",
        (NEEDS_DEPLOYED_ENV,),
        "Core-journey proof UC-04 (#2383): deterministic core_e2e.",
    ),
    _e2e(
        "test_vision_upload_to_dashboard_hard_gate.py",
        reason="#1547 non-provider upload-to-dashboard hard gate.",
        frontend_paths=(
            "apps/frontend/src/app/(main)/upload/",
            "apps/frontend/src/app/(main)/statements/",
            "apps/frontend/src/components/statements/",
        ),
    ),
    _e2e(
        "test_portfolio_ui_journey.py",
        (NEEDS_STATE_SENSITIVE,),
        "Compact core_e2e proof: /portfolio?panel=trade -> ?panel=prices -> HoldingsTable & InvestmentPerformanceSchedule.",
        frontend_paths=(
            "apps/frontend/src/app/(main)/portfolio/",
            "apps/frontend/src/components/portfolio/",
            "apps/frontend/src/components/pricing/PriceUpdateForm.tsx",
        ),
    ),
    _e2e(
        "test_reports_package_ui_journey.py",
        (NEEDS_STATE_SENSITIVE,),
        "Compact core_e2e proof: /reports?tab=package snapshot freeze + Tax ZIP download + manifest.json SHA-256.",
        frontend_paths=(
            "apps/frontend/src/app/(main)/reports/",
            "apps/frontend/src/components/reports/",
        ),
    ),
    _e2e(
        "test_journal_ui_journey.py",
        (NEEDS_STATE_SENSITIVE,),
        "Journal entry interactive browser UI journey (#2158).",
        frontend_paths=(
            "apps/frontend/src/app/(main)/journal/",
            "apps/frontend/src/components/journal/",
        ),
    ),
    _e2e(
        "test_reconciliation_ui_journey.py",
        (NEEDS_STATE_SENSITIVE,),
        "Reconciliation workbench and unmatched studio interactive journey (#2158, #2171).",
        frontend_paths=(
            "apps/frontend/src/app/(main)/reconciliation/",
            "apps/frontend/src/components/reconciliation/",
        ),
    ),
    _e2e(
        "test_accounts_and_statements_ui_journey.py",
        (NEEDS_STATE_SENSITIVE,),
        "Accounts and statements interactive browser UI journey (#2171).",
        frontend_paths=(
            "apps/frontend/src/app/(main)/settings/",
            "apps/frontend/src/app/(main)/statements/",
            "apps/frontend/src/components/settings/",
            "apps/frontend/src/components/accounts/",
            "apps/frontend/src/components/statements/",
        ),
    ),
    _e2e(
        "test_home_shell_and_cockpit_journey.py",
        reason="everyday-user shell and Three-Statement Cockpit proof; authenticated browser + live backend.",
        frontend_paths=(
            "apps/frontend/src/app/(main)/layout.tsx",
            "apps/frontend/src/app/(main)/page.tsx",
            "apps/frontend/src/components/AppShell.tsx",
            "apps/frontend/src/components/AppNav.tsx",
            "apps/frontend/src/components/navigation.ts",
            "apps/frontend/src/components/shell/",
            "apps/frontend/src/components/workflow/",
        ),
    ),
    _e2e(
        "test_mobile_live_stack_smoke.py",
        (NEEDS_STATE_SENSITIVE,),
        "Pixel 7 mobile-viewport real-backend PWA shell and core route smoke (#3354).",
        frontend_paths=(
            "apps/frontend/src/components/AppShell.tsx",
            "apps/frontend/src/components/shell/AddSheet.tsx",
            "apps/frontend/src/components/navigation.ts",
            "apps/frontend/src/app/(main)/page.tsx",
        ),
    ),
    _e2e(
        "test_runtime_surface_smoke.py",
        reason="HTTP runtime surface smoke: health dependencies, CORS preflight, SSR routes, auth gate, and non-prod login round-trip.",
    ),
    _e2e(
        "test_brokerage_upload_to_portfolio_value.py",
        (NEEDS_LLM_PROVIDER,),
        "Real AI/OCR provider (llm marker); staging canary corpus.",
    ),
    _e2e("test_four_asset_net_worth_golden_path.py", (NEEDS_LLM_PROVIDER,)),
    _e2e("test_statement_full_journey.py", (NEEDS_LLM_PROVIDER,)),
    _e2e(
        "test_gxs_browser_journey.py",
        (NEEDS_LLM_PROVIDER,),
        "Real provider fresh-user browser upload/review/saved-package proof; audit replay only.",
    ),
    _e2e(
        "test_stage1_routing_journey.py",
        (NEEDS_LLM_PROVIDER,),
        "Real provider Stage 1 routing proof UC-14/UC-19 (#2392); audit replay and core-journey lane.",
    ),
    _e2e(
        "test_zero_click_statement_journey.py",
        (NEEDS_LLM_PROVIDER,),
        "Real provider zero-click proof (#2405): upload posts rows and statements tie.",
    ),
    _e2e(
        "test_assistant_chat_journey.py",
        (NEEDS_LLM_PROVIDER,),
        "Core-journey proof UC-50 (#2461): live assistant answers with report amounts.",
    ),
    _e2e(
        "test_document_type_flows.py",
        (NEEDS_LLM_PROVIDER,),
        "Real provider: one document of each upload path to its reports; nightly on Staging, the photo also report-only on Preview.",
    ),
    _e2e(
        "test_sparse_then_fill_soak.py",
        (NEEDS_SOAK, NEEDS_DEPLOYED_ENV),
        "12-month sparse-then-fill soak on Staging, nightly; gates nothing (#3488).",
    ),
    _e2e(
        "test_ai_provider_connectivity.py",
        (NEEDS_LLM_PROVIDER,),
        "Real provider connectivity probe (llm marker); staging provider gate.",
    ),
    _e2e(
        "test_market_data_price_paths.py",
        (NEEDS_MARKET_DATA,),
        "Calls the real market-data provider; staging responsibility.",
        frontend_paths=(
            "apps/frontend/src/app/(main)/portfolio/",
            "apps/frontend/src/components/portfolio/",
            "apps/frontend/src/components/pricing/PriceUpdateForm.tsx",
        ),
    ),
    _e2e(
        "test_production_readonly_smoke.py",
        (NEEDS_DEPLOYED_ENV,),
        "prod_safe read-only probe of a persistent deployed environment and uncaught page errors.",
        frontend_paths=(
            "apps/frontend/src/app/login/",
            "apps/frontend/src/app/(main)/page.tsx",
            "apps/frontend/src/components/FrontendTelemetry.tsx",
            "apps/frontend/src/components/RootClients.tsx",
            "apps/frontend/src/app/layout.tsx",
        ),
    ),
    _e2e(
        "test_ci_pdf_sse_stub_journey.py",
        (NEEDS_LOCAL_LLM_STUB,),
        "PR CI local SSE LLM stub proof: PDF -> PyMuPDF -> PdfPreviewPane -> Stage-1 reject/approve.",
        frontend_paths=(
            "apps/frontend/src/app/(main)/upload/",
            "apps/frontend/src/app/(main)/statements/",
            "apps/frontend/src/components/statements/",
        ),
    ),
    _e2e(
        "test_account_nature_suggestion_journey.py",
        (NEEDS_LOCAL_LLM_STUB,),
        "PR CI UC-03 proof (#3508): stubbed model suggests an account's nature, the person confirms it.",
        frontend_paths=("apps/frontend/src/components/accounts/",),
    ),
    _e2e(
        "test_mobile_picture_capture_journey.py",
        (NEEDS_LOCAL_LLM_STUB,),
        "PR CI UC-12 proof: phone camera input -> stubbed model reads that picture -> review -> approve.",
        frontend_paths=(
            "apps/frontend/src/app/(main)/upload/",
            "apps/frontend/src/app/(main)/statements/",
            "apps/frontend/src/components/statements/",
        ),
    ),
)

CORE_E2E_STAGE = "core_e2e"
CORE_E2E_MARKER = "(smoke or e2e) and not llm"
CORE_E2E_PARALLELISM = 4
"""pytest-xdist worker count of the core E2E stage (#3241, #3347, #3443)."""

CI_BROWSER_SMOKE_STAGE = "ci_browser_smoke"

STAGING_AI_OCR_STAGE = "staging_ai_ocr"

PREVIEW_WIRING_STAGE = "preview_wiring"
PREVIEW_REAL_MODEL_STAGE = "preview_real_model"
STAGING_DOCUMENT_FLOWS_STAGE = "staging_document_flows"
SPARSE_SOAK_STAGE = "sparse_soak"
DEPLOYED_MARKER = "e2e or smoke"

STAGE_PARALLELISM: dict[str, int] = {
    CORE_E2E_STAGE: CORE_E2E_PARALLELISM,
    CI_BROWSER_SMOKE_STAGE: CORE_E2E_PARALLELISM,
    STAGING_AI_OCR_STAGE: 2,
    PREVIEW_REAL_MODEL_STAGE: 2,
    # Two documents at a time: one PDF or photo parse makes two model calls at once, and
    # five documents together drew HTTP 429 from the provider. One at a time would leave
    # a slow parse (390 s) little of the 600 s step for the other four.
    STAGING_DOCUMENT_FLOWS_STAGE: 2,
}


def stage_parallelism(stage: str) -> int:
    """Return the pytest-xdist worker count of a stage; 1 means one process."""
    return STAGE_PARALLELISM.get(stage, 1)


#: Stages whose workers share the parametrized cases of one file. Any other stage needs two
#: selected nodes before it runs in more than one process.
SPLIT_FILE_STAGES: frozenset[str] = frozenset({STAGING_DOCUMENT_FLOWS_STAGE})

#: The pytest option with which the E2E checks read an unhealthy health answer again. Only
#: the Preview wiring check passes it; every gate needs its single health read healthy.
REREAD_HEALTH_OPTION = "--reread-degraded-health"


def stage_pytest_options(stage: str) -> tuple[str, ...]:
    """Return the pytest options that only ``stage`` passes."""
    return (REREAD_HEALTH_OPTION,) if stage == PREVIEW_WIRING_STAGE else ()


def core_e2e_selection() -> tuple[str, ...]:
    """Derive the non-LLM E2E set of Staging and of the CI image journeys from E2E_ROWS."""
    return tuple(row.file for row in E2E_ROWS if row.core_e2e)


def ci_browser_smoke_selection() -> tuple[str, ...]:
    """Derive the PR browser smoke specs: the core E2E set plus the local LLM stub proofs."""
    return tuple(row.file for row in E2E_ROWS if row.core_e2e or NEEDS_LOCAL_LLM_STUB in row.needs)


CANARY_FILES = ["tests/e2e/test_brokerage_upload_to_portfolio_value.py"]
_CONNECTIVITY_FILE = "tests/e2e/test_ai_provider_connectivity.py"


def gate_files() -> list[str]:
    """Return the derived Staging AI/OCR E2E file corpus."""
    return sorted(
        {
            row.file
            for row in E2E_ROWS
            if NEEDS_LLM_PROVIDER in row.needs
            and row.file not in {_CONNECTIVITY_FILE, _DOCUMENT_FLOWS_FILE}
            and row.file not in AUDIT_REPLAY_OVERLAP_FILES
        }
    )


def canary_files() -> list[str]:
    """Return the scheduled audit AI/OCR canary corpus."""
    derived = set(gate_files())
    canary = sorted(CANARY_FILES)
    missing_from_corpus = [path for path in canary if path not in derived]
    if missing_from_corpus:
        raise SystemExit(
            "Canary files are not in the derived AI/OCR corpus: "
            + ", ".join(sorted(missing_from_corpus))
        )
    return canary


def audit_replay_files() -> list[str]:
    """Return the nightly/manual audit-replay corpus."""
    canary = set(canary_files())
    return [path for path in gate_files() if path not in canary]


def corpus_files(corpus: str) -> list[str]:
    selectors = {
        "all": gate_files,
        "canary": canary_files,
        "audit_replay": audit_replay_files,
    }
    if corpus not in selectors:
        raise SystemExit(
            f"Unknown corpus {corpus!r}; expected one of {sorted(selectors)}"
        )
    return selectors[corpus]()


def staging_ai_ocr_selection(corpus: str = "all") -> tuple[str, ...]:
    """Derive the Staging AI/OCR E2E set for ``corpus`` from the replay contract."""
    return tuple(corpus_files(corpus))


def preview_wiring_selection() -> tuple[str, ...]:
    """The deployed Preview answers as one app: routes, auth gate, database and storage."""
    return (_SURFACE_SMOKE_FILE,)


def preview_real_model_selection() -> tuple[str, ...]:
    """One small group of real model calls: one chat answer and one photo."""
    return (
        _CONNECTIVITY_FILE,
        f"{_DOCUMENT_FLOWS_FILE}::test_document_type_flow[photo_image]",
    )


def staging_document_flows_selection() -> tuple[str, ...]:
    """One document of each upload path; core_e2e runs the surface smoke of the deploy."""
    return (_DOCUMENT_FLOWS_FILE,)


def sparse_soak_selection() -> tuple[str, ...]:
    return tuple(row.file for row in E2E_ROWS if NEEDS_SOAK in row.needs)


_DEPLOYED_SELECTIONS = {
    PREVIEW_WIRING_STAGE: preview_wiring_selection,
    PREVIEW_REAL_MODEL_STAGE: preview_real_model_selection,
    STAGING_DOCUMENT_FLOWS_STAGE: staging_document_flows_selection,
    SPARSE_SOAK_STAGE: sparse_soak_selection,
}


SELECTIONS = {
    **_DEPLOYED_SELECTIONS,
    CORE_E2E_STAGE: core_e2e_selection,
    CI_BROWSER_SMOKE_STAGE: ci_browser_smoke_selection,
    STAGING_AI_OCR_STAGE: staging_ai_ocr_selection,
}


def stage_selection(stage: str, *, corpus: str = "all") -> tuple[tuple[str, ...], str]:
    """Return (nodes, marker) for ``--run``."""
    if stage == CORE_E2E_STAGE:
        nodes, marker = core_e2e_selection(), CORE_E2E_MARKER
    elif stage == CI_BROWSER_SMOKE_STAGE:
        nodes, marker = ci_browser_smoke_selection(), CORE_E2E_MARKER
    elif stage == STAGING_AI_OCR_STAGE:
        nodes, marker = staging_ai_ocr_selection(corpus), STAGING_AI_OCR_GATE_MARKER
    elif stage in _DEPLOYED_SELECTIONS:
        nodes, marker = _DEPLOYED_SELECTIONS[stage](), DEPLOYED_MARKER
    else:
        raise ValueError(
            f"unknown selection stage {stage!r}; known: {', '.join(sorted(SELECTIONS))}"
        )
    if not nodes:
        raise ValueError(f"selection stage {stage!r} produced an empty test tuple")
    return tuple(nodes), marker


STAGING_AI_OCR_GATE_MARKER = "llm or journey"

PR_EVIDENCE_STAGES: frozenset[str] = frozenset(
    {"backend_ci", "backend_integration", "frontend_vitest"}
)
