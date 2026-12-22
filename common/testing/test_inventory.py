"""Static inventory of the Python test functions, read with ``ast`` (nothing is imported).

One row per ``test_*`` function or ``Test*`` method under the three Python test
roots: its layer, its markers, the user cases it claims, and the stages that run
it. ``uc_report`` and ``false_green`` read this one inventory.

Layers:

- ``integration``: ``apps/backend/tests/{integration,schema_migrations}/``.
- ``api``: drives HTTP. A backend test whose arguments reach an HTTP client
  fixture or whose body names ``AsyncClient``/``TestClient``/``ASGITransport``,
  or a ``tests/e2e/`` test that never touches Playwright.
- ``browser``: a ``tests/e2e/`` test that uses a Playwright page or browser.
- ``unit``: every other backend test.
- ``tooling``: ``tests/tooling/``. It tests the repository tooling, not the product.

Stages come from ``matrix.py`` (the E2E selections and their marker
expressions), ``runtime-hooks.manifest.json`` (hooks that name E2E files) and
``.github/workflows/ci.yml`` (the backend and tooling commands). The scan fails
if ``ci.yml`` no longer holds a command a ``ci/`` stage stands for, so a removed
CI step can not stay in the report as a proof.

Not scanned: the frontend Vitest suite (TypeScript).
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from common.testing import matrix

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_TESTS = "apps/backend/tests"
E2E_TESTS = "tests/e2e"
TOOLING_TESTS = "tests/tooling"
TEST_ROOTS: tuple[str, ...] = (BACKEND_TESTS, E2E_TESTS, TOOLING_TESTS)

LAYERS: tuple[str, ...] = ("unit", "api", "integration", "browser", "tooling")
PRE_MERGE_PREFIX = "ci/"

_HTTP_FIXTURES = frozenset({"client", "public_client"})
_HTTP_NAMES = frozenset({"AsyncClient", "TestClient", "ASGITransport"})
_BROWSER_ARGS = frozenset({"page", "authenticated_page", "authenticated_page_unique", "browser", "context"})
_BROWSER_NAMES = frozenset({"async_playwright", "sync_playwright"})

# Commands ci.yml must hold for the matching ``ci/`` stage to exist.
CI_STAGE_ANCHORS: Mapping[str, tuple[str, ...]] = {
    "ci/backend": (
        "-m common.testing.backend_shard",
        '-m "not e2e and not integration"',
        "--exclude-subdir integration",
        "--exclude-subdir schema_migrations",
    ),
    "ci/backend-integration": ("pytest tests/integration", '-m "integration"'),
    "ci/schema-migrations": ("pytest tests/schema_migrations",),
    "ci/tooling": ("pytest tests/tooling/",),
    "ci/browser-e2e-smoke": (f"--stage {matrix.CI_BROWSER_SMOKE_STAGE}",),
}
BACKEND_MARKER_EXPR = "not e2e and not integration"


class InventoryError(Exception):
    """The inventory can not be trusted; every consumer must fail."""


@dataclass(frozen=True)
class TestNode:
    path: str
    qualname: str
    line: int
    layer: str
    markers: frozenset[str]
    uc_ids: tuple[str, ...]
    stages: tuple[str, ...] = ()

    @property
    def node_id(self) -> str:
        return f"{self.path}::{self.qualname}"

    @property
    def pre_merge(self) -> bool:
        return any(stage.startswith(PRE_MERGE_PREFIX) for stage in self.stages)


@dataclass(frozen=True)
class _Fixture:
    args: frozenset[str]
    names: frozenset[str]


# --- markers ----------------------------------------------------------------


def _mark_of(node: ast.expr) -> tuple[str, ast.Call | None] | None:
    """``pytest.mark.name`` or ``pytest.mark.name(...)`` as ``(name, call)``."""
    call = node if isinstance(node, ast.Call) else None
    target = call.func if call else node
    if (
        isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Attribute)
        and target.value.attr == "mark"
        and isinstance(target.value.value, ast.Name)
        and target.value.value.id == "pytest"
    ):
        return target.attr, call
    return None


def _uc_args(call: ast.Call | None, where: str) -> tuple[str, ...]:
    if call is None or call.keywords or not call.args:
        raise InventoryError(f"{where}: uc marker needs one or more string literals")
    values: list[str] = []
    for arg in call.args:
        if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
            raise InventoryError(f"{where}: uc marker argument is not a string literal")
        values.append(arg.value)
    return tuple(values)


class _Marks:
    def __init__(self, path: str) -> None:
        self.path = path
        self.consumed: set[int] = set()

    def read(self, expressions: Sequence[ast.expr]) -> tuple[set[str], list[str]]:
        names: set[str] = set()
        ucs: list[str] = []
        for expression in expressions:
            found = _mark_of(expression)
            if found is None:
                continue
            name, call = found
            names.add(name)
            if name == "uc":
                ucs.extend(_uc_args(call, f"{self.path}:{expression.lineno}"))
                self.consumed.add(id(call.func if call else expression))
        return names, ucs

    def pytestmark(self, body: Sequence[ast.stmt]) -> tuple[set[str], list[str]]:
        names: set[str] = set()
        ucs: list[str] = []
        for stmt in body:
            if isinstance(stmt, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "pytestmark" for t in stmt.targets
            ):
                value = stmt.value
                items = value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]
                found_names, found_ucs = self.read(items)
                names |= found_names
                ucs += found_ucs
        return names, ucs

    def check_all_consumed(self, tree: ast.Module) -> None:
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "uc"
                and ast.unparse(node).endswith("mark.uc")
                and id(node) not in self.consumed
            ):
                raise InventoryError(
                    f"{self.path}:{node.lineno}: uc marker in a position the scan does "
                    "not read (use a decorator on a test or class, or pytestmark)"
                )


# --- layer ------------------------------------------------------------------


def _names_in(node: ast.AST) -> frozenset[str]:
    return frozenset(n.id for n in ast.walk(node) if isinstance(n, ast.Name)) | {
        n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)
    }


def _args_of(func: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    args = func.args
    return frozenset(a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)) - {"self"}


def _is_fixture(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any("fixture" in ast.unparse(d) for d in func.decorator_list)


def _fixtures_in(tree: ast.Module) -> dict[str, _Fixture]:
    return {
        node.name: _Fixture(_args_of(node), _names_in(node))
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _is_fixture(node)
    }


def _closure(
    args: frozenset[str], names: frozenset[str], fixtures: Mapping[str, _Fixture]
) -> tuple[frozenset[str], frozenset[str]]:
    """Every fixture argument and name a test reaches through local fixtures."""
    all_args, all_names = set(args), set(names)
    pending = list(args)
    while pending:
        fixture = fixtures.get(pending.pop())
        if fixture is None:
            continue
        all_names |= fixture.names
        for arg in fixture.args - all_args:
            all_args.add(arg)
            pending.append(arg)
    return frozenset(all_args), frozenset(all_names)


def _layer(
    path: str,
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    fixtures: Mapping[str, _Fixture],
) -> str:
    if path.startswith(f"{TOOLING_TESTS}/"):
        return "tooling"
    if path.startswith((f"{BACKEND_TESTS}/integration/", f"{BACKEND_TESTS}/schema_migrations/")):
        return "integration"
    args, names = _closure(_args_of(func), _names_in(func), fixtures)
    if path.startswith(f"{E2E_TESTS}/"):
        return "browser" if args & _BROWSER_ARGS or names & _BROWSER_NAMES else "api"
    return "api" if args & _HTTP_FIXTURES or names & _HTTP_NAMES else "unit"


# --- scan -------------------------------------------------------------------


def _walk_tests(
    body: Sequence[ast.stmt], prefix: str, marks: _Marks, names: set[str], ucs: list[str]
) -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef, set[str], list[str]]]:
    for stmt in body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not stmt.name.startswith("test_") or _is_fixture(stmt):
                continue
            own_names, own_ucs = marks.read(stmt.decorator_list)
            yield prefix + stmt.name, stmt, names | own_names, ucs + own_ucs
        elif isinstance(stmt, ast.ClassDef) and stmt.name.startswith("Test"):
            class_names, class_ucs = marks.read(stmt.decorator_list)
            body_names, body_ucs = marks.pytestmark(stmt.body)
            yield from _walk_tests(
                stmt.body,
                f"{prefix}{stmt.name}::",
                marks,
                names | class_names | body_names,
                ucs + class_ucs + body_ucs,
            )


def scan_source(path: str, source: str, fixtures: Mapping[str, _Fixture] | None = None) -> list[TestNode]:
    """Test nodes of one file; stages are filled in by :func:`with_stages`."""
    tree = ast.parse(source, filename=path)
    marks = _Marks(path)
    module_names, module_ucs = marks.pytestmark(tree.body)
    visible = {**(fixtures or {}), **_fixtures_in(tree)}
    nodes = [
        TestNode(
            path=path,
            qualname=qualname,
            line=func.lineno,
            layer=_layer(path, func, visible),
            markers=frozenset(names),
            uc_ids=tuple(sorted(set(ucs))),
        )
        for qualname, func, names, ucs in _walk_tests(tree.body, "", marks, set(module_names), list(module_ucs))
    ]
    marks.check_all_consumed(tree)
    return nodes


def python_test_files(root: Path, test_root: str) -> list[Path]:
    return sorted(p for p in (root / test_root).rglob("*.py") if "__pycache__" not in p.parts)


def _conftest_fixtures(root: Path, path: Path) -> dict[str, _Fixture]:
    fixtures: dict[str, _Fixture] = {}
    for parent in reversed(path.relative_to(root).parents):
        conftest = root / parent / "conftest.py"
        if conftest.is_file():
            fixtures.update(_fixtures_in(ast.parse(conftest.read_text("utf-8"))))
    return fixtures


# --- stages -----------------------------------------------------------------


def marker_matches(expression: str, markers: frozenset[str]) -> bool:
    """Evaluate a pytest ``-m`` expression of names, ``and``, ``or`` and ``not``."""

    def evaluate(node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in markers
        if isinstance(node, ast.BoolOp):
            combine = all if isinstance(node.op, ast.And) else any
            return combine([evaluate(value) for value in node.values])
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not evaluate(node.operand)
        raise InventoryError(f"unsupported marker expression: {expression!r}")

    return evaluate(ast.parse(expression, mode="eval").body)


@dataclass(frozen=True)
class StagePlan:
    """Which E2E files each stage names, with the marker filter it applies."""

    ci_stages: frozenset[str]
    e2e: tuple[tuple[str, frozenset[str], str | None], ...]

    def stages_for(self, node: TestNode) -> tuple[str, ...]:
        if "skip" in node.markers:
            return ()
        if node.path.startswith(f"{E2E_TESTS}/"):
            found = {
                stage
                for stage, files, expression in self.e2e
                if node.path in files and (expression is None or marker_matches(expression, node.markers))
            }
        else:
            found = set()
            if node.path.startswith(f"{TOOLING_TESTS}/"):
                found.add("ci/tooling")
            elif node.path.startswith(f"{BACKEND_TESTS}/schema_migrations/"):
                found.add("ci/schema-migrations")
            elif node.path.startswith(f"{BACKEND_TESTS}/integration/"):
                if "integration" in node.markers:
                    found.add("ci/backend-integration")
            elif marker_matches(BACKEND_MARKER_EXPR, node.markers):
                found.add("ci/backend")
            found &= self.ci_stages
        return tuple(sorted(found))


def load_stage_plan(root: Path) -> StagePlan:
    ci_text = (root / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    missing = {stage: [a for a in anchors if a not in ci_text] for stage, anchors in CI_STAGE_ANCHORS.items()}
    missing = {stage: gone for stage, gone in missing.items() if gone}
    if missing:
        raise InventoryError(
            f"ci.yml no longer holds the commands of these stages: {missing}. "
            "Update common/testing/test_inventory.py to match what CI runs."
        )

    smoke_files, smoke_marker = matrix.stage_selection(matrix.CI_BROWSER_SMOKE_STAGE)
    e2e: list[tuple[str, frozenset[str], str | None]] = [("ci/browser-e2e-smoke", frozenset(smoke_files), smoke_marker)]
    manifest = json.loads((root / "runtime-hooks.manifest.json").read_text(encoding="utf-8"))
    for check in manifest["checks"]:
        command = " ".join(check["argv"])
        selection = re.search(
            r"common\.testing\.test_selection --stage (\w+)(?: --corpus (\w+))?",
            " ".join(command.split()),
        )
        if selection:
            stage, corpus = selection.group(1), selection.group(2) or "all"
            files, marker = matrix.stage_selection(stage, corpus=corpus)
        else:
            files = tuple(re.findall(r"tests/e2e/test_\w+\.py", command))
            marker = None
        if not files:
            continue
        e2e.extend((cell, frozenset(files), marker) for cell in check["cells"])
    return StagePlan(frozenset(CI_STAGE_ANCHORS), tuple(e2e))


def with_stages(nodes: Sequence[TestNode], plan: StagePlan) -> list[TestNode]:
    return [replace(node, stages=plan.stages_for(node)) for node in nodes]


def build_inventory(root: Path = REPO_ROOT) -> list[TestNode]:
    """Every test node under :data:`TEST_ROOTS`, with its stages."""
    nodes: list[TestNode] = []
    for test_root in TEST_ROOTS:
        files = [f for f in python_test_files(root, test_root) if f.name.startswith("test_")]
        if not files:
            raise InventoryError(f"no test files under {test_root}")
        for path in files:
            nodes.extend(
                scan_source(
                    path.relative_to(root).as_posix(),
                    path.read_text(encoding="utf-8"),
                    _conftest_fixtures(root, path),
                )
            )
    return with_stages(nodes, load_stage_plan(root))
