"""Structural contract ratchet for FastAPI API route modules."""

from __future__ import annotations

import ast
import functools
import re
from pathlib import Path

import pytest
from fastapi.routing import APIRoute, iter_route_contexts

from src.main import app

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_SRC_DIR = _BACKEND_ROOT / "src"


@functools.lru_cache(maxsize=1)
def _parsed_src_trees() -> tuple[tuple[str, ast.AST], ...]:
    return tuple(
        (
            path.relative_to(_BACKEND_ROOT).as_posix(),
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path)),
        )
        for path in sorted(_SRC_DIR.rglob("*.py"))
    )


ROUTER_DIR = _SRC_DIR / "routers"
API_ROUTER_DIRS = (ROUTER_DIR,)
_HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete"})
_RW_SESSIONS = frozenset({"DbSession", "Ctx"})
_UNAUTHENTICATED_DB_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("auth.py", "register"),
        ("auth.py", "login"),
    }
)
_STATELESS_AUTH_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        # chat_message opens short sessions itself, so no request session stays open during the LLM stream (#3156).
        ("chat.py", "chat_message"),
    }
)
_FORBIDDEN_HELPER_CALLS = frozenset(
    {
        "get_owned_or_404",
        "raise_bad_request",
        "raise_conflict",
        "raise_gateway_timeout",
        "raise_internal_error",
        "raise_not_found",
        "raise_service_unavailable",
        "raise_too_large",
        "raise_too_many_requests",
        "raise_unauthorized",
    }
)
_TRANSLATED_DOMAIN_EXCEPTIONS = frozenset(
    {
        "AccountingError",
        "AccountNotFoundError",
        "AccountServiceError",
        "AIAdvisorError",
        "DecisionAnchorError",
        "HintsNotApplicable",
        "InvestmentAccountingError",
        "InvestmentAccountingValidationError",
        "LLMConfigError",
        "PackageDocumentVersionError",
        "PortfolioError",
        "PositionServiceError",
        "PricingError",
        "ReconciliationError",
        "ReportError",
        "ReviewedDispositionError",
        "StatementStatusChanged",
        "SuggestionCorrectionError",
        "ValuationServiceError",
    }
)
_ALLOWED_TX_ROUTER_FUNCTIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("statements/runs.py", "_queue_statement_reparse"),
        ("statements/runs.py", "_queue_classify_run"),
        ("statements/ingestion.py", "upload_statement"),
    }
)


def _route_methods(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    methods: set[str] = set()
    for dec in node.decorator_list:
        if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr in _HTTP_METHODS:
            methods.add(dec.func.attr)
    return methods


def _handler_re_raises_only(handler: ast.ExceptHandler) -> bool:
    return any(isinstance(stmt, ast.Raise) and stmt.exc is None for stmt in ast.walk(handler))


def _scan_router_violations(path: Path) -> set[str]:
    name = path.relative_to(ROUTER_DIR).as_posix()
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    violations: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            methods = _route_methods(node)
            if "get" in methods:
                for arg in [*node.args.args, *node.args.kwonlyargs]:
                    if arg.annotation is not None and ast.unparse(arg.annotation) in _RW_SESSIONS:
                        violations.add("get_dbsession")
            if methods:
                annos = {
                    ast.unparse(arg.annotation)
                    for arg in [*node.args.args, *node.args.kwonlyargs]
                    if arg.annotation is not None
                }
                if (name, node.name) not in _UNAUTHENTICATED_DB_ROUTES and (
                    ("DbSession" in annos or "ReadDbSession" in annos)
                    or (
                        "CurrentUserId" in annos
                        and "Ctx" not in annos
                        and "ReadCtx" not in annos
                        and (name, node.name) not in _STATELESS_AUTH_ROUTES
                    )
                ):
                    violations.add("legacy_db_route_param")
                for sub in ast.walk(node):
                    if isinstance(sub, ast.ExceptHandler) and sub.type is not None:
                        exc_src = ast.unparse(sub.type)
                        if "ValueError" in exc_src:
                            violations.add("except_value_error")
                        if any(tok in exc_src for tok in _TRANSLATED_DOMAIN_EXCEPTIONS) and not _handler_re_raises_only(
                            sub
                        ):
                            for inner in ast.walk(sub):
                                if isinstance(inner, ast.Raise) and inner.exc is not None:
                                    violations.add("except_domain_translation")
            if (name, node.name) not in _ALLOWED_TX_ROUTER_FUNCTIONS:
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                        if (
                            sub.func.attr in {"commit", "rollback"}
                            and isinstance(sub.func.value, ast.Name)
                            and sub.func.value.id == "db"
                        ):
                            violations.add("manual_tx")
        if isinstance(node, ast.Call):
            if (isinstance(node.func, ast.Name) and node.func.id == "HTTPException") or (
                isinstance(node.func, ast.Attribute) and node.func.attr == "HTTPException"
            ):
                violations.add("http_exception")
            func_name = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else (node.func.attr if isinstance(node.func, ast.Attribute) else None)
            )
            if func_name in _FORBIDDEN_HELPER_CALLS:
                violations.add("legacy_http_helper")
    return violations


def _router_files() -> list[Path]:
    return sorted(
        path for directory in API_ROUTER_DIRS for path in directory.rglob("*.py") if path != directory / "__init__.py"
    )


def _all_router_violations() -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for directory in API_ROUTER_DIRS:
        for path in sorted(directory.rglob("*.py")):
            if path == directory / "__init__.py":
                continue
            found = _scan_router_violations(path)
            if found:
                result[path.relative_to(directory).as_posix()] = found
    return result


@pytest.mark.no_db
def test_routers_have_no_legacy_patterns() -> None:
    actual = _all_router_violations()
    assert actual == {}, f"Unexpected legacy router violations: {actual}"


_NON_DOMAIN_PACKAGE_DIRS = frozenset({"routers", "__pycache__"})


@pytest.mark.no_db
def test_domain_packages_do_not_import_config_app() -> None:
    assert not (_SRC_DIR / "config_app.py").exists()
    violators: list[str] = []
    discovered_dirs = frozenset(
        p.name
        for p in _SRC_DIR.iterdir()
        if p.is_dir() and p.name not in _NON_DOMAIN_PACKAGE_DIRS and not p.name.startswith(".")
    )
    for rel, tree in _parsed_src_trees():
        parts = Path(rel).parts
        if len(parts) < 3 or parts[1] not in discovered_dirs:
            continue
        src_rel = Path(*parts[1:]).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                imports_config_app = (
                    mod.startswith("src.config_app")
                    or (mod == "src" and any(a.name == "config_app" for a in node.names))
                    or (
                        node.level > 0
                        and (
                            mod == "config_app"
                            or mod.startswith("config_app.")
                            or any(a.name == "config_app" for a in node.names)
                        )
                    )
                )
                if imports_config_app:
                    violators.append(f"{src_rel}:{node.lineno}")
            elif isinstance(node, ast.Import) and any(
                alias.name == "src.config_app" or alias.name.startswith("src.config_app.") for alias in node.names
            ):
                violators.append(f"{src_rel}:{node.lineno}")
    assert violators == [], f"Unexpected src.config_app imports in domain packages: {violators}"


@pytest.mark.no_db
def test_AC_audit_39_7_only_boundary_modules_read_settings_base_currency() -> None:
    assert not (_SRC_DIR / "config_app.py").exists()
    allowed = {"src/identity/extension/settings.py", "src/ledger/orm/journal.py", "src/ledger/extension/repository.py"}
    violators: set[str] = set()
    for rel, tree in _parsed_src_trees():
        if rel in allowed:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute) or node.attr != "base_currency":
                continue
            owner = node.value
            if (isinstance(owner, ast.Name) and owner.id == "settings") or (
                isinstance(owner, ast.Attribute) and owner.attr == "settings"
            ):
                violators.add(rel)
    assert violators == set(), f"Unexpected settings.base_currency readers: {sorted(violators)}"


@pytest.mark.no_db
def test_tests_do_not_use_dual_http_and_domain_error_raises() -> None:
    tests_dir = Path(__file__).resolve().parents[1]
    violators: list[str] = []
    for path in sorted(tests_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            is_raises = (isinstance(node.func, ast.Name) and node.func.id == "raises") or (
                isinstance(node.func, ast.Attribute) and node.func.attr == "raises"
            )
            if not is_raises or not node.args:
                continue
            first_arg = node.args[0]
            if isinstance(first_arg, ast.Tuple):
                names = {
                    elt.id if isinstance(elt, ast.Name) else elt.attr
                    for elt in first_arg.elts
                    if isinstance(elt, (ast.Name, ast.Attribute))
                }
                if "HTTPException" in names and "DomainError" in names:
                    violators.append(f"{path.relative_to(tests_dir)}:{node.lineno}")
    assert violators == [], f"Unexpected (HTTPException, DomainError) dual catches: {violators}"


@pytest.mark.no_db
def test_api_tests_do_not_import_src_routers() -> None:
    api_tests_dir = Path(__file__).resolve().parents[1] / "api"
    violators: list[str] = []
    for path in sorted(api_tests_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if (
                    mod == "src.routers"
                    or mod.startswith("src.routers.")
                    or (mod == "src" and any(a.name == "routers" for a in node.names))
                ):
                    violators.append(f"{path.relative_to(api_tests_dir)}:{node.lineno}")
            elif isinstance(node, ast.Import) and any(
                alias.name == "src.routers" or alias.name.startswith("src.routers.") for alias in node.names
            ):
                violators.append(f"{path.relative_to(api_tests_dir)}:{node.lineno}")
    assert violators == [], f"Unexpected src.routers imports in tests/api: {violators}"


@pytest.mark.no_db
def test_AC25_5_1_no_router_imports_another_router() -> None:
    offenders: list[str] = []
    for path in _router_files():
        rel = path.relative_to(ROUTER_DIR)
        is_pkg_member = len(rel.parts) > 1
        own_domain = rel.parts[0] if is_pkg_member else path.stem
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if node.level > 0:
                    if not is_pkg_member or node.level > 1:
                        offenders.append(f"{rel.as_posix()}:{node.lineno} -> from {'.' * node.level}{mod} import ...")
                elif mod == "src.routers":
                    if not (is_pkg_member and all(a.name == own_domain for a in node.names)):
                        offenders.append(f"{rel.as_posix()}:{node.lineno} -> from {mod} import ...")
                elif mod.startswith("src.routers."):
                    target_domain = mod.split(".")[2]
                    if not (is_pkg_member and target_domain == own_domain):
                        offenders.append(f"{rel.as_posix()}:{node.lineno} -> from {mod} import ...")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "src.routers":
                        offenders.append(f"{rel.as_posix()}:{node.lineno} -> import {alias.name}")
                    elif alias.name.startswith("src.routers."):
                        target_domain = alias.name.split(".")[2]
                        if not (is_pkg_member and target_domain == own_domain):
                            offenders.append(f"{rel.as_posix()}:{node.lineno} -> import {alias.name}")
    assert not offenders, "router-to-router imports must not exist:\n" + "\n".join(offenders)


@pytest.mark.no_db
def test_AC12_29_1_routers_use_status_constants() -> None:
    raw_re = re.compile(r"status_code\s*=\s*\d")
    offenders = [
        f"{py.relative_to(ROUTER_DIR).as_posix()}:{ln}"
        for py in _router_files()
        for ln, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1)
        if raw_re.search(line)
    ]
    assert not offenders, f"Raw integer status_code literals forbidden in routers: {offenders}"


@pytest.mark.no_db
def test_AC12_29_2_routers_have_no_in_memory_pagination() -> None:
    slice_offenders: list[str] = []
    for py in _router_files():
        rel = py.relative_to(ROUTER_DIR).as_posix()
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in {
                "_page_fields",
                "_paged_allocation",
            }:
                slice_offenders.append(f"{rel}:{node.lineno} defines {node.name}")
            elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice):
                slice_src = ast.unparse(node.slice)
                if "offset" in slice_src or "limit" in slice_src:
                    slice_offenders.append(f"{rel}:{node.lineno} slices by {slice_src}")
    assert slice_offenders == [], f"In-memory pagination helpers/slices forbidden in routers: {slice_offenders}"


def _top_models(path: Path) -> set[str]:
    return {
        n.name
        for n in ast.parse(path.read_text(encoding="utf-8")).body
        if isinstance(n, ast.ClassDef)
        and any(
            (isinstance(b, ast.Name) and b.id == "BaseModel")
            or (isinstance(b, ast.Attribute) and b.attr == "BaseModel")
            for b in n.bases
        )
    }


@pytest.mark.no_db
def test_AC_platform_29_8_delivery_helpers_have_one_honest_home() -> None:
    dishonest_re = re.compile(r"(?:DbSession|CurrentUserId)\s*=\s*None")
    dishonest, norm_defs, req_defs = [], [], []
    for path in sorted(_SRC_DIR.rglob("*.py")):
        rel, src = path.relative_to(_SRC_DIR).as_posix(), path.read_text(encoding="utf-8")
        dishonest.extend(f"{rel}:{src.count(chr(10), 0, m.start()) + 1}" for m in dishonest_re.finditer(src))
        for node in (
            ast.walk(ast.parse(src, filename=str(path))) if ("normalize_currency" in src or "request_id" in src) else ()
        ):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if node.name == "normalize_currency":
                    norm_defs.append(f"{rel}:{node.lineno}")
                if node.name in {
                    "_current_request_id",
                    "current_request_id",
                    "ensure_request_id",
                }:
                    req_defs.append(f"{rel}:{node.name}")
    known_schemas = {
        n
        for p in sorted({*(_SRC_DIR / "schemas").rglob("*.py"), *_SRC_DIR.glob("*/base/**/*.py")})
        for n in _top_models(p)
    }
    assert known_schemas and not ({n for p in _router_files() for n in _top_models(p)} & known_schemas)
    assert not dishonest and not norm_defs
    assert req_defs == ["observability/audit.py:current_request_id", "observability/audit.py:ensure_request_id"]
    api_routes = [c for c in iter_route_contexts(app.routes) if isinstance(c.route, APIRoute)]
    assert {
        r.path: r.endpoint.__module__ for r in api_routes if r.path in {"/livez", "/readyz", "/health"}
    } == dict.fromkeys(("/livez", "/readyz", "/health"), "infra2_sdk.service")


@pytest.mark.no_db
def test_issue3123_router_inventory_and_domain_boundaries() -> None:
    """Exact 11 domain/auth routers exist and stay decoupled from non-owning domain internals."""
    router_modules = {
        path.stem if path.is_file() else path.name
        for path in sorted(ROUTER_DIR.iterdir())
        if (path.is_file() and path.suffix == ".py" and path.name != "__init__.py")
        or (path.is_dir() and (path / "__init__.py").is_file())
    }
    assert router_modules == {
        "accounts",
        "auth",
        "chat",
        "journal",
        "portfolio",
        "pricing",
        "reconciliation",
        "reports",
        "statements",
        "user_settings",
        "workflow",
    }

    def _find_forbidden_imports(target_name: str, forbidden_prefixes: tuple[str, ...]) -> list[str]:
        target_path = ROUTER_DIR / target_name
        py_files = sorted(target_path.rglob("*.py")) if target_path.is_dir() else [target_path]
        leaks: list[str] = []
        for py in py_files:
            rel = py.relative_to(ROUTER_DIR).as_posix()
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    targets = [node.module, *(f"{node.module}.{alias.name}" for alias in node.names)]
                    if any(
                        target == prefix or target.startswith(f"{prefix}.")
                        for target in targets
                        for prefix in forbidden_prefixes
                    ):
                        leaks.append(f"{rel}:{node.lineno}: from {node.module}")
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if any(alias.name == p or alias.name.startswith(f"{p}.") for p in forbidden_prefixes):
                            leaks.append(f"{rel}:{node.lineno}: import {alias.name}")
        return leaks

    pricing_leaks = _find_forbidden_imports("pricing.py", ("src.extraction", "src.portfolio", "src.reporting"))
    assert pricing_leaks == [], f"routers/pricing.py leaks cross-domain imports: {pricing_leaks}"

    reconciliation_leaks = _find_forbidden_imports("reconciliation", ("src.extraction", "src.ledger"))
    assert reconciliation_leaks == [], f"routers/reconciliation leaks cross-domain imports: {reconciliation_leaks}"

    reports_leaks = _find_forbidden_imports("reports", ("src.pricing.FxRate",))
    assert reports_leaks == [], f"routers/reports leaks cross-domain ORM imports: {reports_leaks}"

    statements_leaks = _find_forbidden_imports("statements", ("src.ledger.Account",))
    assert statements_leaks == [], f"routers/statements leaks cross-domain ORM imports: {statements_leaks}"
