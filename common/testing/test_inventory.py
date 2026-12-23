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
``.github/workflows/ci.yml`` (the backend and tooling commands). A ``ci/`` stage
exists only while a ``run:`` step of ``ci.yml`` executes its command: comments,
``echo`` lines and here-documents do not count.

A test that may skip or is expected to fail is not proof even when a stage
selects it (``TestNode.skips``): ``skipif``, ``xfail``, or a call of
``pytest.skip``/``xfail``/``importorskip`` in its body, its module, a fixture or
a function of the same file that it reaches. A skip inside an imported helper is
not seen.

Facts that make the report incomplete or wrong (a file that does not parse, a
claim the scan can not read, a test file outside the roots, a missing CI
command) are listed in ``Inventory.problems``; the scan goes on.

Not scanned: the frontend Vitest suite (TypeScript).
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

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
_SKIP_CALLS = frozenset({"pytest.skip", "pytest.xfail", "pytest.importorskip"})
_SKIP_MARKS = ("skip", "skipif", "xfail")
# A test with one of these says the product is wrong there today: an expected failure, else a broken books check.
_WRONG_MARKS = ("xfail", "known_invariant_gap")

# Commands ci.yml must hold for the matching ``ci/`` stage to exist.
CI_STAGE_ANCHORS: Mapping[str, tuple[str, ...]] = {
    "ci/backend": ("pytest ${{ matrix.select }} -n auto", '-m "not e2e and not integration"'),
    "ci/backend-integration": ("pytest tests/integration", '-m "integration"'),
    "ci/schema-migrations": ("pytest tests/schema_migrations",),
    "ci/tooling": ("pytest tests/tooling/",),
    "ci/browser-e2e-smoke": (f"--stage {matrix.CI_BROWSER_SMOKE_STAGE}",),
}
BACKEND_MARKER_EXPR = "not e2e and not integration"


class InventoryError(Exception):
    """An input of the board itself is unusable, so no report can be made."""


@dataclass(frozen=True)
class TestNode:
    path: str
    qualname: str
    line: int
    layer: str
    markers: frozenset[str]
    uc_ids: tuple[str, ...]
    stages: tuple[str, ...] = ()
    skips: tuple[str, ...] = ()  # why a selected run may prove nothing
    declared_wrong: tuple[str, ...] = ()  # the reason of each mark that says the product is wrong here

    @property
    def node_id(self) -> str:
        return f"{self.path}::{self.qualname}"

    @property
    def pre_merge(self) -> bool:
        """Runs, and can not opt out, before a merge."""
        return not self.skips and any(stage.startswith(PRE_MERGE_PREFIX) for stage in self.stages)


@dataclass(frozen=True)
class Inventory:
    nodes: list[TestNode]
    problems: list[str]


@dataclass(frozen=True)
class _Function:
    """A fixture or helper of the scanned file or of its ``conftest.py`` files."""

    args: frozenset[str]
    names: frozenset[str]
    skips: bool
    fixture: bool
    autouse: bool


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


def _is_mark(node: ast.AST, name: str) -> bool:
    """``pytest.mark.name``, or ``mark.name`` of an imported ``mark``."""
    return isinstance(node, ast.Attribute) and node.attr == name and ast.unparse(node).endswith(f"mark.{name}")


def _literal(call: ast.Call, keyword: str) -> str:
    values = (k.value for k in call.keywords if k.arg == keyword)
    return next((str(v.value) for v in values if isinstance(v, ast.Constant)), "")


class _Marks:
    def __init__(self, path: str, tree: ast.Module, problems: list[str]) -> None:
        self.path = path
        self.problems = problems
        self.consumed: set[int] = set()
        # ``needs_key = pytest.mark.skipif(...)`` used as ``@needs_key``.
        self.aliases = {
            target.id: stmt.value
            for stmt in tree.body
            if isinstance(stmt, ast.Assign) and _mark_of(stmt.value)
            for target in stmt.targets
            if isinstance(target, ast.Name)
        }

    def _uc_args(self, call: ast.Call | None, line: int) -> list[str]:
        literals = [
            arg.value for arg in (call.args if call else []) if isinstance(arg, ast.Constant) and type(arg.value) is str
        ]
        if not call or call.keywords or not literals or len(literals) != len(call.args):
            self.problems.append(f"{self.path}:{line}: uc marker needs string literals; the claim is not counted")
            return []
        return literals

    def read(self, expressions: Sequence[ast.expr]) -> tuple[set[str], list[str]]:
        names: set[str] = set()
        ucs: list[str] = []
        for expression in expressions:
            if isinstance(expression, ast.Name):
                expression = self.aliases.get(expression.id, expression)
            found = _mark_of(expression)
            if found is None:
                continue
            name, call = found
            names.add(name)
            if name in _SKIP_MARKS:
                self.consumed.add(id(call.func if call else expression))
            if name == "uc":
                ucs.extend(self._uc_args(call, expression.lineno))
                self.consumed.add(id(call.func if call else expression))
        return names, ucs

    def declared_wrong(self, decorators: Sequence[ast.expr], names: set[str]) -> tuple[str, ...]:
        """What the test says is wrong today: the reasons of its ``xfail`` marks, else of its broken books marks.

        A mark on a ``pytest.param`` or behind a module alias counts too. ``("",)`` where a mark gives no literal reason.
        """
        nodes = [node for expression in decorators for node in ast.walk(expression)]
        nodes += [
            node
            for used in nodes
            if isinstance(used, ast.Name) and used.id in self.aliases
            for node in ast.walk(self.aliases[used.id])
        ]
        for mark in _WRONG_MARKS:
            found = [node for node in nodes if _is_mark(node, mark)]
            if not found and mark not in names:
                continue
            self.consumed.update(id(node) for node in found)
            calls = [node for node in nodes if isinstance(node, ast.Call) and _is_mark(node.func, mark)]
            return tuple(reason for call in calls if (reason := _literal(call, "reason"))) or ("",)
        return ()

    def pytestmark(self, body: Sequence[ast.stmt]) -> tuple[set[str], list[str]]:
        names: set[str] = set()
        ucs: list[str] = []
        for stmt in body:
            targets = stmt.targets if isinstance(stmt, ast.Assign) else []
            if isinstance(stmt, ast.AnnAssign) and stmt.value:
                targets = [stmt.target]
            if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in targets):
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
                and node.attr in _SKIP_MARKS
                and _is_mark(node, node.attr)
                and id(node) not in self.consumed
            ):
                self.problems.append(
                    f"{self.path}:{node.lineno}: {node.attr} mark in a position the scan does not read "
                    "(use a decorator on the test, or pytestmark); the test counts as a proof, "
                    "so a wrong journey may show as green"
                )
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "uc"
                and ast.unparse(node).endswith("mark.uc")
                and id(node) not in self.consumed
            ):
                self.problems.append(
                    f"{self.path}:{node.lineno}: uc marker in a position the scan does not read "
                    "(use a decorator on a test or class, or pytestmark); the claim is not counted"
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


def _calls_skip(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Call) and ast.unparse(n.func) in _SKIP_CALLS for n in ast.walk(node))


def _module_skips(tree: ast.Module) -> bool:
    definitions = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    return any(_calls_skip(stmt) for stmt in tree.body if not isinstance(stmt, definitions))


def _functions_in(tree: ast.Module) -> dict[str, _Function]:
    """Fixtures at any depth and module-level helpers, by name."""
    top = {id(stmt) for stmt in tree.body}
    return {
        node.name: _Function(
            _args_of(node),
            _names_in(node),
            _calls_skip(node),
            _is_fixture(node),
            any("autouse=True" in ast.unparse(d) for d in node.decorator_list),
        )
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and not node.name.startswith("test_")
        and (id(node) in top or _is_fixture(node))
    }


def _closure(
    args: frozenset[str], names: frozenset[str], functions: Mapping[str, _Function]
) -> tuple[frozenset[str], frozenset[str]]:
    """Every fixture argument and name a test reaches through fixtures."""
    all_args, all_names = set(args), set(names)
    pending = list(args)
    while pending:
        fixture = functions.get(pending.pop())
        if fixture is None or not fixture.fixture:
            continue
        all_names |= fixture.names
        for arg in fixture.args - all_args:
            all_args.add(arg)
            pending.append(arg)
    return frozenset(all_args), frozenset(all_names)


def _reaches_skip(args: frozenset[str], names: frozenset[str], functions: Mapping[str, _Function]) -> bool:
    """Can a fixture (requested or autouse) or a helper the test names skip it?"""
    pending = [*args, *names, *(name for name, function in functions.items() if function.autouse)]
    seen: set[str] = set()
    while pending:
        name = pending.pop()
        function = functions.get(name)
        if function is None or name in seen:
            continue
        if function.skips:
            return True
        seen.add(name)
        pending.extend((*function.args, *function.names))
    return False


def _layer(path: str, args: frozenset[str], names: frozenset[str]) -> str:
    if path.startswith(f"{TOOLING_TESTS}/"):
        return "tooling"
    if path.startswith((f"{BACKEND_TESTS}/integration/", f"{BACKEND_TESTS}/schema_migrations/")):
        return "integration"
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


def scan_source(
    path: str, source: str, inherited: Mapping[str, _Function] | None = None
) -> tuple[list[TestNode], list[str]]:
    """``(test nodes, problems)`` of one file; stages are filled in by :func:`with_stages`."""
    try:
        tree = ast.parse(source, filename=path)
    except (SyntaxError, ValueError) as error:
        return [], [f"{path}: not parsed, so none of its tests are counted: {error}"]
    problems: list[str] = []
    marks = _Marks(path, tree, problems)
    module_names, module_ucs = marks.pytestmark(tree.body)
    functions = {**(inherited or {}), **_functions_in(tree)}
    module_skips = _module_skips(tree)
    nodes = []
    for qualname, func, names, ucs in _walk_tests(tree.body, "", marks, set(module_names), list(module_ucs)):
        args, reached = _closure(_args_of(func), _names_in(func), functions)
        why = [mark for mark in _SKIP_MARKS if mark in names]
        if module_skips or _calls_skip(func) or _reaches_skip(_args_of(func), _names_in(func), functions):
            why.append("skip call")
        nodes.append(
            TestNode(
                path=path,
                qualname=qualname,
                line=func.lineno,
                layer=_layer(path, args, reached),
                markers=frozenset(names),
                uc_ids=tuple(sorted(set(ucs))),
                skips=tuple(why),
                declared_wrong=marks.declared_wrong(func.decorator_list, names),
            )
        )
    marks.check_all_consumed(tree)
    return nodes, problems


def python_test_files(root: Path, test_root: str) -> list[Path]:
    return sorted(p for p in (root / test_root).rglob("*.py") if "__pycache__" not in p.parts)


def _conftest_functions(root: Path, path: Path, problems: list[str]) -> dict[str, _Function]:
    functions: dict[str, _Function] = {}
    for parent in reversed(path.relative_to(root).parents):
        conftest = root / parent / "conftest.py"
        if conftest.is_file():
            try:
                functions.update(_functions_in(ast.parse(conftest.read_text("utf-8"))))
            except (SyntaxError, ValueError) as error:
                problems.append(f"{conftest.relative_to(root).as_posix()}: not parsed: {error}")
    return functions


def _holds_tests(path: Path) -> bool:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, ValueError):
        return True
    definitions = (ast.FunctionDef, ast.AsyncFunctionDef)
    bodies = [tree.body, *(n.body for n in tree.body if isinstance(n, ast.ClassDef) and n.name.startswith("Test"))]
    return any(isinstance(n, definitions) and n.name.startswith("test_") for body in bodies for n in body)


def _tests_outside_roots(root: Path) -> list[str]:
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "test_*.py", "*/test_*.py"],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout.decode()
    inside = tuple(f"{test_root}/" for test_root in TEST_ROOTS)
    return sorted(
        name for name in listed.split("\0") if name and not name.startswith(inside) and _holds_tests(root / name)
    )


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
                if node.path in files
                and (expression is None or marker_matches(expression, node.markers))
                and (not stage.startswith(PRE_MERGE_PREFIX) or stage in self.ci_stages)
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


def _without_comment(line: str) -> str:
    quote = ""
    for index, char in enumerate(line):
        if quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index]
    return line


def _switched_off(node: Mapping[str, object]) -> bool:
    """Whether a job or step has a literal ``if: false``."""
    condition = str(node.get("if", "")).replace("${{", "").replace("}}", "")
    return condition.strip().lower() == "false"


def executed_commands(ci_text: str) -> str:
    """The lines the ``run:`` steps of a workflow execute as commands."""
    commands: list[str] = []
    for job in yaml.safe_load(ci_text)["jobs"].values():
        steps = [] if _switched_off(job) else job.get("steps", [])
        for step in (s for s in steps if not _switched_off(s)):
            terminator = ""
            for line in str(step.get("run", "")).splitlines():
                if terminator:
                    terminator = "" if line.strip() == terminator else terminator
                    continue
                code = _without_comment(line).strip()
                heredoc = re.search(r"(?<!<)<<(?!<)-?\s*['\"]?(\w+)", code)
                terminator = heredoc.group(1) if heredoc else ""
                if not code.startswith(("echo ", "printf ")):
                    commands.append(code)
    return "\n".join(commands)


def load_stage_plan(root: Path, problems: list[str]) -> StagePlan:
    commands = executed_commands((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    present = set()
    for stage, anchors in CI_STAGE_ANCHORS.items():
        gone = [anchor for anchor in anchors if anchor not in commands]
        if gone:
            problems.append(f"ci.yml no longer runs the command of {stage} ({gone}); nothing counts as run there")
        else:
            present.add(stage)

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
    return StagePlan(frozenset(present), tuple(e2e))


def with_stages(nodes: Sequence[TestNode], plan: StagePlan) -> list[TestNode]:
    return [replace(node, stages=plan.stages_for(node)) for node in nodes]


def build_inventory(root: Path = REPO_ROOT) -> Inventory:
    """Every test node under :data:`TEST_ROOTS`, with its stages, and the problems."""
    nodes: list[TestNode] = []
    problems: list[str] = []
    for test_root in TEST_ROOTS:
        files = [f for f in python_test_files(root, test_root) if f.name.startswith("test_")]
        if not files:
            problems.append(f"no test files under {test_root}")
        for path in files:
            relative = path.relative_to(root).as_posix()
            try:
                source = path.read_text(encoding="utf-8")
            except UnicodeDecodeError as error:
                problems.append(f"{relative}: not read, so none of its tests are counted: {error}")
                continue
            found, wrong = scan_source(relative, source, _conftest_functions(root, path, problems))
            nodes.extend(found)
            problems.extend(wrong)
    problems.extend(f"{name}: test file outside the scanned roots" for name in _tests_outside_roots(root))
    plan = load_stage_plan(root, problems)
    return Inventory(with_stages(nodes, plan), sorted(set(problems)))
