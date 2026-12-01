"""L4 ``backend`` super-package boundary — edge computation (pure).

The un-migrated remainder of ``apps/backend/src`` (``services/`` / ``routers/`` /
``prompts/``) is the L4 ``backend`` app-layer super-package. This module computes
the two kinds of cross-boundary edge between that remainder and the already-carved
packages, in a stable canonical form so a baseline can freeze them and only allow
the set to shrink. It is pure (AST over the filesystem, no I/O beyond reads, no
pydantic) so it runs in the lightweight CI lint env and is trivially testable with
a synthetic tree.

Canonical edge string: ``"<in|out>::<repo-rel path>::<module>::<name>"`` — file +
imported symbol granularity, so a fix that removes one leaked symbol shrinks the
baseline by exactly one entry.
"""

from __future__ import annotations

import ast
from pathlib import Path

from common.meta.base.gate_util import parse_ast_cached

#: The app-domain-logic subdirs the ``backend`` super-package owns. Shared infra
#: leaves (``database`` / ``config`` / ``models`` / ``schemas`` / ``migrations``)
#: are a *different* concern (they are candidates for their own low packages) and
#: are deliberately out of scope here — this gate governs the domain-logic edge,
#: not every ``src.*`` import.
APP_REMAINDER_SUBDIRS: frozenset[str] = frozenset({"services", "routers", "prompts"})
APP_ENTRYPOINT_MODULES: frozenset[str] = frozenset(
    {"composition", "statement_flow", "main"}
)
L4_DELIVERY_PATHS: frozenset[str] = frozenset({"routers", "schemas"})


def l4_deep_import_edges(backend_src: Path, package_names: set[str]) -> list[str]:
    """Return statement-level deep imports from L4 delivery code to packages.

    Root imports (``from src.audit import Money``) are the stable boundary. A
    deeper path remains migration debt even when its symbol is publicly exported.
    """
    edges: list[str] = []
    for py in sorted(backend_src.rglob("*.py")):
        rel = py.relative_to(backend_src)
        if rel.parts[0] not in L4_DELIVERY_PATHS and rel.name != "composition.py":
            continue
        try:
            tree = parse_ast_cached(py)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                parts = node.module.split(".")
                if len(parts) > 2 and parts[0] == "src" and parts[1] in package_names:
                    names = ", ".join(alias.name for alias in node.names)
                    edges.append(f"{rel}::from {node.module} import {names}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    if (
                        len(parts) > 2
                        and parts[0] == "src"
                        and parts[1] in package_names
                    ):
                        edges.append(f"{rel}::import {alias.name}")
    return sorted(set(edges))


def discover_l4_deep_import_edges(repo_root: Path) -> list[str]:
    """Discover current L4 deep imports against the canonical package names."""
    from common.meta.base.layering import PACKAGE_LAYER

    return l4_deep_import_edges(
        (repo_root / "apps/backend/src").resolve(), set(PACKAGE_LAYER)
    )


def _iter_src_imports(tree: ast.AST) -> list[tuple[str, str | None]]:
    """Every ``src.*`` import in a module as (module_path, imported_name|None)."""
    pairs: list[tuple[str, str | None]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module
            and node.module.split(".")[0] == "src"
        ):
            pairs.extend((node.module, alias.name) for alias in node.names)
        elif isinstance(node, ast.Import):
            pairs.extend(
                (alias.name, None)
                for alias in node.names
                if alias.name.split(".")[0] == "src"
            )
    return pairs


def cross_boundary_edges(
    *,
    backend_src: Path,
    carved: dict[str, str],
    published: dict[str, set[str]],
    repo_root: Path,
) -> list[str]:
    """Compute the sorted canonical cross-boundary edges.

    ``carved`` maps a ``src`` subdir name → owning carved package name (e.g.
    ``{"extraction": "extraction"}``). ``published`` maps package name → its
    ``__all__``. An edge is emitted when:

    - **inbound**: a file *outside* any carved subdir imports
      ``src.<carved>.<...>.<name>`` where ``<name>`` is not in that package's
      ``__all__`` (an unpublished-internal reach);
    - **outbound**: a file *inside* a carved subdir imports
      ``src.<app-remainder-subdir>...`` (a carved package reaching up into the app
      layer).
    """
    carved_names = set(carved)
    inbound: list[str] = []
    outbound: list[str] = []
    for py in sorted(backend_src.rglob("*.py")):
        if "__pycache__" in py.parts:
            continue
        top = py.relative_to(backend_src).parts[0]
        rel = py.relative_to(repo_root)
        in_carved = top in carved_names
        try:
            tree = parse_ast_cached(py)
        except SyntaxError:
            continue
        for module, name in _iter_src_imports(tree):
            parts = module.split(".")
            if len(parts) < 2:
                continue
            target = parts[1]
            if not in_carved and target in carved_names:
                # Inbound: the remainder reaching a carved package. Mirror the core
                # deep-import rule uniformly (root or deep path):
                #   - `from src.<carved>[.sub] import N`  → N must be published;
                #     a wildcard or an unpublished name (incl. a root import of a
                #     submodule) is a leak.
                #   - `import src.<carved>.<sub>`          → a plain deep module
                #     import can never name a published symbol, so it is a leak;
                #     only the bare `import src.<carved>` root is allowed.
                pub = published.get(carved[target], set())
                if name is not None:
                    if name == "*" or name not in pub:
                        inbound.append(f"in::{rel}::{module}::{name}")
                elif len(parts) > 2:
                    inbound.append(f"in::{rel}::{module}::<import>")
            elif in_carved and (
                target in APP_REMAINDER_SUBDIRS or target in APP_ENTRYPOINT_MODULES
            ):
                outbound.append(f"out::{rel}::{module}::{name or '*'}")
    return sorted(set(inbound)) + sorted(set(outbound))


def _package_all(src_dir: Path) -> list[str]:
    tree = parse_ast_cached(src_dir / "__init__.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__all__":
                    if not isinstance(node.value, (ast.List, ast.Tuple)):
                        return []
                    return [
                        elt.value
                        for elt in node.value.elts
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    ]
    return []


def _carved_and_published(
    repo_root: Path,
) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Resolve carved src-subdir -> package and package -> ``__all__`` from ``apps/backend/src``."""
    backend_src = (repo_root / "apps/backend/src").resolve()
    common_root = (repo_root / "common").resolve()
    carved: dict[str, str] = {}
    published: dict[str, set[str]] = {}
    if not backend_src.is_dir():
        return carved, published
    for impl in sorted(backend_src.iterdir()):
        if not impl.is_dir():
            continue
        sub = impl.name
        if sub in APP_REMAINDER_SUBDIRS:
            continue
        if not (impl / "__init__.py").exists() or not (common_root / sub).is_dir():
            continue
        carved[sub] = sub
        published[sub] = set(_package_all(impl))
    return carved, published


def discover_and_compute_edges(repo_root: Path) -> list[str]:
    """The real-repo edge set: wire :func:`cross_boundary_edges` to the registry."""
    carved, published = _carved_and_published(repo_root)
    return cross_boundary_edges(
        backend_src=(repo_root / "apps/backend/src").resolve(),
        carved=carved,
        published=published,
        repo_root=repo_root.resolve(),
    )


BASELINE_PRIVATE_ROOT_EXPORTS: frozenset[str] = frozenset(
    {
        "extraction::_brokerage_import_not_ready_reason",
        "extraction::_brokerage_payload_from_persisted_extraction",
        "extraction::_brokerage_payload_from_statement",
        "reconciliation::_candidate_is_better",
        "reconciliation::_find_many_to_one_candidates",
        "reconciliation::_find_normal_candidates",
        "reconciliation::_find_transfer_candidates",
        "reconciliation::_within_combination_tolerance",
        "reporting::_add_months",
        "reporting::_aggregate_balances_sql",
        "reporting::_aggregate_net_income_sql",
        "reporting::_combine_provenance",
        "reporting::_iter_periods",
        "reporting::_month_end",
        "reporting::_month_start",
        "reporting::_normalize_currency",
        "reporting::_provenance_from_source_type",
        "reporting::_quantize_money",
        "reporting::_quarter_start",
        "reporting::_signed_amount",
    }
)

BASELINE_L3_PEER_INTERNAL_IMPORTS: frozenset[str] = frozenset(
    {
        "extraction/extension/correction_service.py::src.ledger.extension.repository::void_journal_entry",
        "portfolio/extension/allocation.py::src.extraction.orm.layer2::AtomicPosition",
        "portfolio/extension/holdings.py::src.extraction.orm.layer2::AtomicPosition",
        "portfolio/extension/performance.py::src.extraction.orm.layer2::AtomicPosition",
        "portfolio/extension/performance_report.py::src.extraction.orm.layer2::AtomicPosition",
        "portfolio/extension/positions.py::src.extraction.orm.layer2::AtomicPosition",
        "reconciliation/data/stats.py::src.extraction.orm.layer2::AtomicTransaction",
        "reconciliation/extension/anomaly.py::src.extraction.orm.layer2::AtomicTransaction",
        "reconciliation/extension/candidate_policy.py::src.extraction.orm.layer2::AtomicTransaction",
        "reconciliation/extension/consistency_checks.py::src.extraction.orm.layer2::AtomicTransaction",
        "reconciliation/extension/matching.py::src.extraction.orm.layer2::AtomicTransaction",
        "reconciliation/extension/named_transfers.py::src.extraction.extension.statement_summary::resolve_custody_account_id",
        "reconciliation/extension/named_transfers.py::src.extraction.orm.layer2::AtomicTransaction",
        "reconciliation/extension/phases/many_to_one.py::src.extraction.orm.layer2::AtomicTransaction",
        "reconciliation/extension/phases/normal_matching.py::src.extraction.orm.layer2::AtomicTransaction",
        "reconciliation/extension/phases/transfer_detection.py::src.extraction.extension.statement_summary::resolve_custody_account_id",
        "reconciliation/extension/phases/transfer_detection.py::src.extraction.orm.layer2::AtomicTransaction",
        "reconciliation/extension/repository.py::src.extraction.orm.layer2::AtomicTransaction",
        "reconciliation/extension/review_queue.py::src.extraction.orm.layer2::AtomicTransaction",
        "reconciliation/extension/reviewed_disposition.py::src.extraction.orm.layer2::AtomicTransaction",
        "reconciliation/extension/scoring.py::src.extraction.orm.layer2::AtomicTransaction",
        "reconciliation/extension/transfer_pairs.py::src.extraction.orm.layer2::AtomicTransaction",
        "reporting/extension/_core.py::src.ledger.orm.journal::active_journal_entry_filter",
        "reporting/extension/annualized_income.py::src.ledger.orm.journal::active_journal_entry_filter",
        "reporting/extension/cash_flow.py::src.ledger.orm.journal::active_journal_entry_filter",
        "reporting/extension/framework_policy.py::src.extraction.orm.layer2::AssetType",
        "reporting/extension/framework_policy.py::src.extraction.orm.layer2::AtomicPosition",
        "reporting/extension/framework_policy.py::src.ledger.orm.journal::active_journal_entry_filter",
        "reporting/extension/framework_policy.py::src.pricing.orm.market_data::StockPrice",
        "reporting/extension/income_statement.py::src.extraction.orm.layer2::AtomicTransaction",
        "reporting/extension/income_statement.py::src.extraction.orm.layer3::TransactionClassification",
        "reporting/extension/package_document.py::src.extraction.extension.extraction_trace::extraction_trace_policy_registry",
    }
)

BASELINE_L4_INLINE_SQL_IMPORTS: frozenset[str] = frozenset(
    {
        "composition.py::sqlalchemy.select",
        "routers/accounts.py::sqlalchemy.select",
        "routers/chat.py::sqlalchemy.select",
        "routers/journal.py::sqlalchemy.select",
        "routers/reports.py::sqlalchemy.select",
        "routers/statements.py::sqlalchemy.select",
        "routers/user_settings.py::sqlalchemy.select",
    }
)

_SQL_QUERY_NAMES: frozenset[str] = frozenset({"select", "insert", "update", "delete"})


def discover_private_root_exports(repo_root: Path) -> list[str]:
    """Return ``pkg::_symbol`` entries for underscore names listed in package ``__all__``."""
    backend_src = (repo_root / "apps/backend/src").resolve()
    if not backend_src.is_dir():
        return []
    found: set[str] = set()
    for pkg_dir in sorted(backend_src.iterdir()):
        init_py = pkg_dir / "__init__.py"
        if not pkg_dir.is_dir() or not init_py.is_file():
            continue
        for symbol in _package_all(pkg_dir):
            if symbol.startswith("_"):
                found.add(f"{pkg_dir.name}::{symbol}")
    return sorted(found)


def discover_l3_peer_internal_imports(repo_root: Path) -> list[str]:
    """Return L3-to-L3 deep submodule imports bypassing published package roots."""
    from common.meta.base.layering import PACKAGE_LAYER

    backend_src = (repo_root / "apps/backend/src").resolve()
    if not backend_src.is_dir():
        return []
    l3_pkgs = {name for name, layer in PACKAGE_LAYER.items() if layer == "domain"}
    found: set[str] = set()
    for py in sorted(backend_src.rglob("*.py")):
        if "__pycache__" in py.parts:
            continue
        rel = py.relative_to(backend_src)
        top = rel.parts[0]
        if top not in l3_pkgs:
            continue
        try:
            tree = parse_ast_cached(py)
        except SyntaxError:
            continue
        for module, name in _iter_src_imports(tree):
            parts = module.split(".")
            if (
                len(parts) > 2
                and parts[0] == "src"
                and parts[1] in l3_pkgs
                and parts[1] != top
            ):
                found.add(f"{rel.as_posix()}::{module}::{name or '<import>'}")
    return sorted(found)


def discover_l4_inline_sql_imports(repo_root: Path) -> list[str]:
    """Return direct SQLAlchemy query imports in L4 routers or composition root."""
    backend_src = (repo_root / "apps/backend/src").resolve()
    if not backend_src.is_dir():
        return []
    found: set[str] = set()
    for py in sorted(backend_src.rglob("*.py")):
        if "__pycache__" in py.parts:
            continue
        rel = py.relative_to(backend_src)
        if rel.parts[0] != "routers" and rel.name != "composition.py":
            continue
        try:
            tree = parse_ast_cached(py)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.startswith("sqlalchemy")
            ):
                for alias in node.names:
                    if alias.name in _SQL_QUERY_NAMES:
                        found.add(f"{rel.as_posix()}::sqlalchemy.{alias.name}")
    return sorted(found)


def shrink_only_violations(
    label: str,
    current: list[str] | set[str],
    baseline: frozenset[str] | set[str],
) -> list[str]:
    """Return shrink-only violations: fail on newly added debt or unshrunk stale baseline."""
    current_set = set(current)
    return [
        *(f"new {label}: {item}" for item in sorted(current_set - baseline)),
        *(f"stale {label} baseline: {item}" for item in sorted(baseline - current_set)),
    ]
