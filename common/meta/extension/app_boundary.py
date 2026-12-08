"""L4 ``backend`` super-package boundary — edge computation (pure).

The un-migrated remainder of ``apps/backend/src`` (``services/`` / ``routers/`` /
``prompts/`` / ``schemas/``) is the L4 ``backend`` app-layer super-package. This
module computes cross-boundary edges, layer-rank violations, cross-domain ORM
imports, and root ORM exports in a stable fail-closed form.
"""

from __future__ import annotations

import ast
from pathlib import Path

from common.meta.base.gate_util import parse_ast_cached
from common.meta.base.layering import LAYER_RANK, PACKAGE_LAYER

#: The app-layer subdirs the ``backend`` super-package owns. Shared infra leaves
#: (``database`` / ``config`` / ``models`` / ``migrations``) are a *different*
#: concern and stay out of scope here; ``schemas`` sits at L4 so carved packages
#: must never depend on ``src.schemas``.
APP_REMAINDER_SUBDIRS: frozenset[str] = frozenset(
    {"services", "routers", "prompts", "schemas"}
)
APP_ENTRYPOINT_MODULES: frozenset[str] = frozenset(
    {"composition", "statement_flow", "main", "deps"}
)
L4_DELIVERY_PATHS: frozenset[str] = frozenset(
    {"routers", "schemas", "services", "prompts"}
)
L4_ENTRYPOINT_FILES: frozenset[str] = frozenset(
    {f"{name}.py" for name in APP_ENTRYPOINT_MODULES}
)

_SQL_QUERY_NAMES: frozenset[str] = frozenset(
    {"select", "insert", "update", "delete", "selectinload", "joinedload"}
)
_SESSION_VAR_NAMES: frozenset[str] = frozenset({"db", "session"})
_SESSION_MUTATION_METHODS: frozenset[str] = frozenset({"add", "add_all", "delete"})
_PLATFORM_ORM_BASE_ALLOWED: frozenset[str] = frozenset(
    {"TimestampMixin", "UserOwnedMixin", "UUIDMixin"}
)


def _is_l4_delivery_file(rel: Path) -> bool:
    if rel.parts[0] in L4_DELIVERY_PATHS:
        return True
    return len(rel.parts) == 1 and rel.name in L4_ENTRYPOINT_FILES


def _resolve_relative_module(
    backend_src: Path, py: Path, level: int, module: str | None
) -> str | None:
    """Resolve a relative Python import under ``backend_src`` to ``src.<...>``."""
    if level <= 0:
        return module
    rel_dir = py.relative_to(backend_src).parent
    pkg_parts = ["src", *rel_dir.parts]
    steps_up = level - 1
    if steps_up >= len(pkg_parts):
        return module
    base = pkg_parts[: len(pkg_parts) - steps_up]
    if module:
        return ".".join([*base, *module.split(".")])
    return ".".join(base)


def _iter_src_imports(
    tree: ast.AST, *, backend_src: Path | None = None, py: Path | None = None
) -> list[tuple[str, str | None]]:
    """Every ``src.*`` import in a module as (module_path, imported_name|None)."""
    pairs: list[tuple[str, str | None]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            resolved = (
                _resolve_relative_module(backend_src, py, node.level, node.module)
                if node.level > 0 and backend_src is not None and py is not None
                else node.module
            )
            if resolved and resolved.split(".")[0] == "src":
                pairs.extend((resolved, alias.name) for alias in node.names)
        elif isinstance(node, ast.Import):
            pairs.extend(
                (alias.name, None)
                for alias in node.names
                if alias.name.split(".")[0] == "src"
            )
        elif isinstance(node, ast.Call):
            fn = node.func
            fn_name = (
                fn.id
                if isinstance(fn, ast.Name)
                else (fn.attr if isinstance(fn, ast.Attribute) else "")
            )
            if (
                fn_name in {"import_module", "__import__"}
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and node.args[0].value.split(".")[0] == "src"
            ):
                pairs.append((node.args[0].value, "*"))
    return pairs


def l4_deep_import_edges(backend_src: Path, package_names: set[str]) -> list[str]:
    """Return statement-level deep imports from L4 delivery code to packages.

    Root imports (``from src.audit import Money``) are the stable boundary. A
    deeper path remains migration debt even when its symbol is publicly exported.
    """
    edges: list[str] = []
    for py in sorted(backend_src.rglob("*.py")):
        if "__pycache__" in py.parts:
            continue
        rel = py.relative_to(backend_src)
        if not _is_l4_delivery_file(rel):
            continue
        try:
            tree = parse_ast_cached(py)
        except SyntaxError as exc:
            edges.append(f"{rel}::syntax-error::{exc.msg}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                resolved = (
                    _resolve_relative_module(backend_src, py, node.level, node.module)
                    if node.level > 0
                    else node.module
                )
                if resolved:
                    parts = resolved.split(".")
                    if (
                        len(parts) > 2
                        and parts[0] == "src"
                        and parts[1] in package_names
                    ):
                        names = ", ".join(alias.name for alias in node.names)
                        edges.append(f"{rel}::from {resolved} import {names}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    if (
                        len(parts) > 2
                        and parts[0] == "src"
                        and parts[1] in package_names
                    ):
                        edges.append(f"{rel}::import {alias.name}")
            elif isinstance(node, ast.Call):
                fn = node.func
                fn_name = (
                    fn.id
                    if isinstance(fn, ast.Name)
                    else (fn.attr if isinstance(fn, ast.Attribute) else "")
                )
                if (
                    fn_name in {"import_module", "__import__"}
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    parts = node.args[0].value.split(".")
                    if (
                        len(parts) > 2
                        and parts[0] == "src"
                        and parts[1] in package_names
                    ):
                        edges.append(f"{rel}::dynamic {node.args[0].value}")
    return sorted(set(edges))


def discover_l4_deep_import_edges(repo_root: Path) -> list[str]:
    """Discover current L4 deep imports against the canonical package names."""
    return l4_deep_import_edges(
        (repo_root / "apps/backend/src").resolve(), set(PACKAGE_LAYER)
    )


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
    syntax_errors: list[str] = []
    for py in sorted(backend_src.rglob("*.py")):
        if "__pycache__" in py.parts:
            continue
        top = py.relative_to(backend_src).parts[0]
        rel = py.relative_to(repo_root)
        in_carved = top in carved_names
        try:
            tree = parse_ast_cached(py)
        except SyntaxError as exc:
            syntax_errors.append(f"syntax-error::{rel}::{exc.msg}")
            continue
        for module, name in _iter_src_imports(tree, backend_src=backend_src, py=py):
            parts = module.split(".")
            if len(parts) < 2:
                continue
            target = parts[1]
            if not in_carved and target in carved_names:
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
    return sorted(set(syntax_errors)) + sorted(set(inbound)) + sorted(set(outbound))


def _string_sequence_items(expr: ast.expr | None) -> list[str]:
    if not isinstance(expr, (ast.List, ast.Tuple)):
        return []
    return [
        elt.value
        for elt in expr.elts
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
    ]


def _package_all(src_dir: Path) -> list[str]:
    tree = parse_ast_cached(src_dir / "__init__.py")
    symbols: list[str] = []
    for node in tree.body if isinstance(tree, ast.Module) else ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__all__":
                    symbols.extend(_string_sequence_items(node.value))
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
        ):
            symbols.extend(_string_sequence_items(node.value))
        elif (
            isinstance(node, ast.AugAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
            and isinstance(node.op, ast.Add)
        ):
            symbols.extend(_string_sequence_items(node.value))
    return symbols


def _package_lazy_exports(src_dir: Path) -> list[str]:
    """Return symbol names published through a package root ``_LAZY_MODULES`` mapping."""
    tree = parse_ast_cached(src_dir / "__init__.py")
    symbols: list[str] = []
    for node in tree.body if isinstance(tree, ast.Module) else ():
        target_id: str | None = None
        value: ast.expr | None = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            if isinstance(node.targets[0], ast.Name):
                target_id = node.targets[0].id
                value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_id = node.target.id
            value = node.value
        if target_id == "_LAZY_MODULES" and isinstance(value, ast.Dict):
            for val in value.values:
                symbols.extend(_string_sequence_items(val))
    return symbols


def _carved_and_published(
    repo_root: Path,
) -> tuple[dict[str, str], dict[str, set[str]], list[str]]:
    """Resolve carved src-subdir -> package and package -> ``__all__`` from ``apps/backend/src``."""
    backend_src = (repo_root / "apps/backend/src").resolve()
    common_root = (repo_root / "common").resolve()
    carved: dict[str, str] = {}
    published: dict[str, set[str]] = {}
    errors: list[str] = []
    if not backend_src.is_dir():
        return carved, published, errors
    for impl in sorted(backend_src.iterdir()):
        if not impl.is_dir():
            continue
        sub = impl.name
        if sub in APP_REMAINDER_SUBDIRS:
            continue
        if not (impl / "__init__.py").exists() or not (common_root / sub).is_dir():
            continue
        carved[sub] = sub
        try:
            published[sub] = set(_package_all(impl))
        except SyntaxError as exc:
            errors.append(
                f"syntax-error::apps/backend/src/{sub}/__init__.py::{exc.msg}"
            )
            published[sub] = set()
    return carved, published, errors


def discover_and_compute_edges(repo_root: Path) -> list[str]:
    """The real-repo edge set: wire :func:`cross_boundary_edges` to the registry."""
    carved, published, init_errors = _carved_and_published(repo_root)
    edges = cross_boundary_edges(
        backend_src=(repo_root / "apps/backend/src").resolve(),
        carved=carved,
        published=published,
        repo_root=repo_root.resolve(),
    )
    return sorted(set(init_errors) | set(edges))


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
        try:
            symbols = _package_all(pkg_dir)
        except SyntaxError as exc:
            found.add(f"{pkg_dir.name}::__init__.py::syntax-error::{exc.msg}")
            continue
        for symbol in symbols:
            if symbol.startswith("_"):
                found.add(f"{pkg_dir.name}::{symbol}")
    return sorted(found)


def discover_l3_peer_internal_imports(repo_root: Path) -> list[str]:
    """Return L3-to-L3 deep submodule imports bypassing published package roots."""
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
        except SyntaxError as exc:
            found.add(f"{rel.as_posix()}::syntax-error::{exc.msg}")
            continue
        for module, name in _iter_src_imports(tree, backend_src=backend_src, py=py):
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
    """Return direct SQLAlchemy query/eagerload imports or session writes in L4."""
    backend_src = (repo_root / "apps/backend/src").resolve()
    if not backend_src.is_dir():
        return []
    found: set[str] = set()
    for py in sorted(backend_src.rglob("*.py")):
        if "__pycache__" in py.parts:
            continue
        rel = py.relative_to(backend_src)
        if not _is_l4_delivery_file(rel):
            continue
        try:
            tree = parse_ast_cached(py)
        except SyntaxError as exc:
            found.add(f"{rel.as_posix()}::syntax-error::{exc.msg}")
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.startswith("sqlalchemy")
            ):
                for alias in node.names:
                    if alias.name in _SQL_QUERY_NAMES or alias.name == "*":
                        found.add(f"{rel.as_posix()}::sqlalchemy.{alias.name}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "sqlalchemy" or alias.name.startswith(
                        "sqlalchemy."
                    ):
                        found.add(f"{rel.as_posix()}::import {alias.name}")
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _SESSION_MUTATION_METHODS
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in _SESSION_VAR_NAMES
            ):
                found.add(f"{rel.as_posix()}::{node.func.value.id}.{node.func.attr}")
    return sorted(found)


def discover_layer_rank_violations(repo_root: Path) -> list[str]:
    """Return lower-layer imports of higher-layer packages per ``LAYER_RANK``."""
    backend_src = (repo_root / "apps/backend/src").resolve()
    if not backend_src.is_dir():
        return []
    found: set[str] = set()
    for py in sorted(backend_src.rglob("*.py")):
        if "__pycache__" in py.parts:
            continue
        rel = py.relative_to(backend_src)
        top = rel.parts[0]
        src_layer = PACKAGE_LAYER.get(top)
        if src_layer is None:
            continue
        try:
            tree = parse_ast_cached(py)
        except SyntaxError as exc:
            found.add(f"{rel.as_posix()}::syntax-error::{exc.msg}")
            continue
        for module, _name in _iter_src_imports(tree, backend_src=backend_src, py=py):
            parts = module.split(".")
            if len(parts) < 2:
                continue
            target = parts[1]
            target_layer = PACKAGE_LAYER.get(target)
            if target_layer is None:
                continue
            if LAYER_RANK[src_layer] < LAYER_RANK[target_layer]:
                found.add(
                    f"{rel.as_posix()}::{top}({src_layer})->{target}({target_layer})"
                )
    return sorted(found)


def discover_cross_domain_orm_imports(repo_root: Path) -> list[str]:
    """Return non-owning imports of ``src.<pkg>.orm.*`` (except platform base mixins)."""
    backend_src = (repo_root / "apps/backend/src").resolve()
    if not backend_src.is_dir():
        return []
    found: set[str] = set()
    for py in sorted(backend_src.rglob("*.py")):
        if "__pycache__" in py.parts:
            continue
        rel = py.relative_to(backend_src)
        if rel.as_posix() == "orm_registry.py":
            continue
        top = rel.parts[0]
        try:
            tree = parse_ast_cached(py)
        except SyntaxError as exc:
            found.add(f"{rel.as_posix()}::syntax-error::{exc.msg}")
            continue
        for module, name in _iter_src_imports(tree, backend_src=backend_src, py=py):
            parts = module.split(".")
            if len(parts) < 3 or parts[0] != "src" or parts[2] != "orm":
                continue
            target_pkg = parts[1]
            if target_pkg == top:
                continue
            if module == "src.platform.orm.base" and name in _PLATFORM_ORM_BASE_ALLOWED:
                continue
            found.add(f"{rel.as_posix()}::{module}::{name or '<import>'}")
    return sorted(found)


def _orm_table_classes_in_dir(orm_dir: Path) -> set[str]:
    """Return AST class names defining SQLAlchemy ``__tablename__`` under ``orm_dir``."""
    classes: set[str] = set()
    if not orm_dir.is_dir():
        return classes
    for py in sorted(orm_dir.rglob("*.py")):
        if "__pycache__" in py.parts:
            continue
        tree = parse_ast_cached(py)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for stmt in node.body:
                if isinstance(stmt, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "__tablename__"
                    for t in stmt.targets
                ):
                    classes.add(node.name)
                elif (
                    isinstance(stmt, ast.AnnAssign)
                    and isinstance(stmt.target, ast.Name)
                    and stmt.target.id == "__tablename__"
                ):
                    classes.add(node.name)
    return classes


def discover_root_orm_exports(repo_root: Path) -> list[str]:
    """Return ORM table classes exported in package root ``__all__`` or ``_LAZY_MODULES``."""
    backend_src = (repo_root / "apps/backend/src").resolve()
    if not backend_src.is_dir():
        return []
    found: set[str] = set()
    for pkg_dir in sorted(backend_src.iterdir()):
        init_py = pkg_dir / "__init__.py"
        if not pkg_dir.is_dir() or not init_py.is_file():
            continue
        try:
            table_classes = _orm_table_classes_in_dir(pkg_dir / "orm")
            exported = set(_package_all(pkg_dir)) | set(_package_lazy_exports(pkg_dir))
        except SyntaxError as exc:
            found.add(f"{pkg_dir.name}::syntax-error::{exc.msg}")
            continue
        for cls_name in sorted(table_classes & exported):
            found.add(f"{pkg_dir.name}::{cls_name}")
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
