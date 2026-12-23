"""Count test shapes that can pass without exercising the behaviour. A report only.

Usage::

    python -m common.testing.false_green [--json F] [--markdown F] [--previous F]

A count is a list of places to read, not a list of bugs: each shape has honest
uses. Counted from the syntax tree of every ``.py`` file under the three Python
test roots (``apps/backend/tests``, ``tests/e2e``, ``tests/tooling``).

``src_patches_in_journey_tests``
    Calls that replace product code in a test that claims to run it end to end.
    Files: ``apps/backend/tests/integration/``, ``tests/e2e/``, and backend test
    files whose name contains ``journey`` or ``e2e``. Calls: ``patch``,
    ``patch.object``, ``patch.dict``, ``patch.multiple`` (also through
    ``mocker`` or ``mock``), ``monkeypatch.setattr``, ``delattr`` and
    ``setitem``. Counted when the first argument is a string that starts with
    ``src.``, or an expression whose root name is imported from ``src`` or is
    assigned in the same file from a call on such a name.
    Overriding a value of ``src.config.settings`` counts too.

``assertions_under_if_without_else``
    An ``assert`` statement, or an ``expect(...)`` expression statement, inside
    an ``if`` / ``elif`` chain that has no final ``else``: when no condition
    holds, nothing is checked. Each assertion is counted once.

``status_in_set_assertions``
    Inside an ``assert``, ``x in (a, b, ...)`` where the last name of ``x`` (or
    its string key) ends in ``status`` or ``status_code`` and the right side is a
    literal tuple, list or set of two or more items.

``all_without_size_assertion``
    Inside an ``assert``, ``all(...)`` over a collection ``C`` (the first
    iterable of its comprehension, or the argument itself) when no assertion of
    the same function proves ``C`` non-empty. ``all`` of an empty ``C`` is true.
    A proof inside an ``if``, loop, ``except`` handler, ``case`` or a ``try``
    with handlers counts only for an ``all()`` inside the same block, and only
    what must hold counts: the assertion itself or an operand of ``and``.
    ``C`` counts as proven non-empty by: ``len(C)`` compared with ``==``, ``!=``,
    ``>`` or ``>=`` to anything except the literals that allow zero; ``assert C``
    or ``C`` as an operand of ``and``; ``C``, or a comprehension over ``C``,
    equal to a non-empty literal; ``x in C``. Element pairs of two compared
    tuples count as comparisons. A non-empty literal ``C`` and ``range(n)`` with
    a literal ``n > 0`` are not counted.

``e2e_tests_no_stage_runs``
    Test functions under ``tests/e2e/`` that no CI step and no post-merge or
    scheduled hook selects (see ``test_inventory``).

``journeys_with_a_broken_invariant``
    Integration and browser tests marked ``known_invariant_gap``: they pass
    although the books they leave break a post-journey invariant, which the
    marker names exactly.

``journeys_without_the_books_check``
    Integration and browser tests marked ``no_ledger_journey``.

Both list a ``pytest.param`` that carries the marker as its ``path:line``.
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

from common.testing import board_io, test_inventory
from common.testing.test_inventory import InventoryError, TestNode

SCHEMA_VERSION = 1
COUNTERS = (
    "src_patches_in_journey_tests",
    "assertions_under_if_without_else",
    "status_in_set_assertions",
    "all_without_size_assertion",
    "e2e_tests_no_stage_runs",
    "journeys_with_a_broken_invariant",
    "journeys_without_the_books_check",
)

_PATCH_CALLS = frozenset(
    {
        f"{prefix}{name}"
        for prefix in ("", "mock.", "mocker.")
        for name in ("patch", "patch.object", "patch.dict", "patch.multiple")
    }
    | {"monkeypatch.setattr", "monkeypatch.delattr", "monkeypatch.setitem"}
)
_FunctionNode = (ast.FunctionDef, ast.AsyncFunctionDef)
_TRY = (ast.Try, ast.TryStar)


# --- patches of product code ------------------------------------------------


def is_journey_file(path: str) -> bool:
    if path.startswith((f"{test_inventory.BACKEND_TESTS}/integration/", f"{test_inventory.E2E_TESTS}/")):
        return True
    name = path.rsplit("/", 1)[-1]
    return (
        path.startswith(f"{test_inventory.BACKEND_TESTS}/")
        and name.startswith("test_")
        and ("journey" in name or "e2e" in name)
    )


def _root_name(node: ast.expr) -> str | None:
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
        node = node.func if isinstance(node, ast.Call) else node.value
    return node.id if isinstance(node, ast.Name) else None


def _src_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "src" or node.module.startswith("src."):
                names |= {a.asname or a.name for a in node.names}
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "src" or alias.name.startswith("src."):
                    names.add(alias.asname or "src")
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and _root_name(node.value) in names:
            names |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    return names


def src_patches(tree: ast.Module) -> Iterator[ast.AST]:
    names = _src_names(tree)
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and node.args):
            continue
        if ast.unparse(node.func) not in _PATCH_CALLS:
            continue
        target = node.args[0]
        if isinstance(target, ast.Constant):
            if isinstance(target.value, str) and target.value.startswith("src."):
                yield node
        elif isinstance(target, ast.JoinedStr):
            if ast.unparse(target).lstrip("f\"'").startswith("src."):
                yield node
        elif _root_name(target) in names:
            yield node


# --- assertions that may not run --------------------------------------------


def _is_assertion(node: ast.AST) -> bool:
    if isinstance(node, ast.Assert):
        return True
    if not isinstance(node, ast.Expr):
        return False
    value = node.value.value if isinstance(node.value, ast.Await) else node.value
    while isinstance(value, ast.Call):
        if isinstance(value.func, ast.Name):
            return value.func.id == "expect"
        if not isinstance(value.func, ast.Attribute):
            return False
        value = value.func.value
        while isinstance(value, ast.Attribute):
            value = value.value
    return False


def _has_final_else(node: ast.If) -> bool:
    while len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
        node = node.orelse[0]
    return bool(node.orelse)


def assertions_under_open_if(tree: ast.Module) -> Iterator[ast.AST]:
    found: dict[int, ast.AST] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and not _has_final_else(node):
            # ``orelse`` here holds only the ``elif`` chain of this ``if``.
            for statement in (*node.body, *node.orelse):
                for child in ast.walk(statement):
                    if _is_assertion(child):
                        found[id(child)] = child
    yield from found.values()


# --- status accepted from a set ---------------------------------------------


def _last_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        return str(node.slice.value)
    return ""


def status_in_set(tree: ast.Module) -> Iterator[ast.AST]:
    for statement in ast.walk(tree):
        if not isinstance(statement, ast.Assert):
            continue
        for node in ast.walk(statement.test):
            if (
                isinstance(node, ast.Compare)
                and len(node.ops) == 1
                and isinstance(node.ops[0], ast.In)
                and _last_name(node.left).endswith(("status", "status_code"))
                and isinstance(node.comparators[0], (ast.Tuple, ast.List, ast.Set))
                and len(node.comparators[0].elts) >= 2
            ):
                yield node


# --- all() that an empty collection satisfies -------------------------------


def _non_empty_literal(node: ast.expr) -> bool:
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return any(not isinstance(e, ast.Starred) for e in node.elts)
    if isinstance(node, ast.Dict):
        return any(key is not None for key in node.keys)
    return isinstance(node, ast.Constant) and bool(node.value)


def _cannot_be_empty(node: ast.expr) -> bool:
    if _non_empty_literal(node):
        return True
    return (
        isinstance(node, ast.Call)
        and ast.unparse(node.func) == "range"
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value > 0
    )


def _source_of(node: ast.expr) -> ast.expr:
    if isinstance(node, (ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp)):
        return node.generators[0].iter
    return node


def _must_hold(test: ast.expr) -> Iterator[ast.expr]:
    """The parts of an assertion that are all true when it passes."""
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        for value in test.values:
            yield from _must_hold(value)
    else:
        yield test


def _comparisons(test: ast.expr) -> Iterator[tuple[ast.expr, ast.cmpop, ast.expr]]:
    """``(left, op, right)`` of the comparisons that must hold, tuple pairs included."""
    for node in _must_hold(test):
        if not isinstance(node, ast.Compare):
            continue
        operands = [node.left, *node.comparators]
        for left, op, right in zip(operands[:-1], node.ops, operands[1:], strict=True):
            yield left, op, right
            if (
                isinstance(op, ast.Eq)
                and isinstance(left, ast.Tuple)
                and isinstance(right, ast.Tuple)
                and len(left.elts) == len(right.elts)
            ):
                for a, b in zip(left.elts, right.elts, strict=True):
                    yield a, ast.Eq(), b


def _len_proves(op: ast.cmpop, bound: ast.expr) -> bool:
    """Does ``len(C) <op> bound`` rule out ``len(C) == 0``?"""
    value = bound.value if isinstance(bound, ast.Constant) else None
    if isinstance(op, ast.Eq):
        return value != 0
    if isinstance(op, ast.NotEq):
        return value == 0
    if isinstance(op, ast.Gt):
        return True
    if isinstance(op, ast.GtE):
        return value is None or value > 0
    return False


def _proven_non_empty(test: ast.expr) -> set[str]:
    """Dumps of the collections one assertion proves to hold something."""
    proven = {ast.dump(node) for node in _must_hold(test) if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript))}

    def is_len(node: ast.expr) -> bool:
        return isinstance(node, ast.Call) and ast.unparse(node.func) == "len" and len(node.args) == 1

    mirrored: dict[type, type] = {ast.Lt: ast.Gt, ast.LtE: ast.GtE}
    for left, op, right in _comparisons(test):
        if is_len(left) and _len_proves(op, right):
            proven.add(ast.dump(left.args[0]))
        if is_len(right):
            flipped = mirrored.get(type(op), None)
            if isinstance(op, (ast.Eq, ast.NotEq)):
                flipped = type(op)
            if flipped and _len_proves(flipped(), left):
                proven.add(ast.dump(right.args[0]))
        if isinstance(op, ast.In):
            proven.add(ast.dump(right))
        if isinstance(op, ast.Eq):
            for side, other in ((left, right), (right, left)):
                if _non_empty_literal(other):
                    proven.add(ast.dump(_source_of(side)))
    return proven


def _own_asserts(node: ast.AST, path: tuple[str, ...] = ()) -> Iterator[tuple[ast.Assert, tuple[str, ...]]]:
    """``(assert, conditional blocks around it)`` of one scope, inner functions excluded."""
    conditional: tuple[str, ...] = ()
    if isinstance(node, (ast.If, ast.While, ast.For, ast.AsyncFor)):
        conditional = ("body", "orelse")
    elif isinstance(node, _TRY) and node.handlers:
        conditional = ("body", "orelse")
    elif isinstance(node, (ast.ExceptHandler, ast.match_case)):
        conditional = ("body",)
    for name, value in ast.iter_fields(node):
        children = value if isinstance(value, list) else [value]
        inside = (*path, f"{id(node)}.{name}") if name in conditional else path
        for child in children:
            if not isinstance(child, ast.AST) or isinstance(child, _FunctionNode):
                continue
            if isinstance(child, ast.Assert):
                yield child, inside
            else:
                yield from _own_asserts(child, inside)


def all_without_size(tree: ast.Module) -> Iterator[ast.AST]:
    scopes = [tree, *(n for n in ast.walk(tree) if isinstance(n, _FunctionNode))]
    for scope in scopes:
        asserts = list(_own_asserts(scope))
        proofs = [(path, _proven_non_empty(statement.test)) for statement, path in asserts]
        for statement, here in asserts:
            # A proof counts only if it runs whenever this assertion does.
            proven = {dump for path, dumps in proofs if here[: len(path)] == path for dump in dumps}
            for node in ast.walk(statement.test):
                if not (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "all"
                    and len(node.args) == 1
                ):
                    continue
                collection = _source_of(node.args[0])
                if not _cannot_be_empty(collection) and (ast.dump(collection) not in proven):
                    yield node


# --- journeys exempt from the books check -----------------------------------

_EXEMPTIONS = {
    "journeys_with_a_broken_invariant": "known_invariant_gap",
    "journeys_without_the_books_check": "no_ledger_journey",
}


def exempt_params(tree: ast.Module, mark: str) -> Iterator[ast.AST]:
    """``pytest.param(..., marks=...)`` calls that carry ``mark`` for one case of a test."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("param"):
            if any(k.arg == "marks" and f"mark.{mark}" in ast.unparse(k.value) for k in node.keywords):
                yield node


# --- report -----------------------------------------------------------------


def scan_source(path: str, source: str) -> dict[str, list[str]]:
    """``path:line`` locations of the syntax counters for one file."""
    tree = ast.parse(source, filename=path)
    finders: dict[str, Iterable[ast.AST]] = {
        "src_patches_in_journey_tests": src_patches(tree) if is_journey_file(path) else (),
        "assertions_under_if_without_else": assertions_under_open_if(tree),
        "status_in_set_assertions": status_in_set(tree),
        "all_without_size_assertion": all_without_size(tree),
        **{name: exempt_params(tree, mark) for name, mark in _EXEMPTIONS.items()},
    }
    return {name: [f"{path}:{line}" for line in sorted(n.lineno for n in nodes)] for name, nodes in finders.items()}


def build_report(root: Path, nodes: Sequence[TestNode], problems: Sequence[str] = ()) -> dict[str, Any]:
    problems = list(problems)
    found: dict[str, list[str]] = {name: [] for name in COUNTERS}
    for test_root in test_inventory.TEST_ROOTS:
        for file in test_inventory.python_test_files(root, test_root):
            relative = file.relative_to(root).as_posix()
            try:
                places_by_name = scan_source(relative, file.read_text(encoding="utf-8"))
            except (SyntaxError, ValueError) as error:
                if not any(problem.startswith(f"{relative}:") for problem in problems):
                    problems.append(f"{relative}: not parsed, so nothing in it is counted: {error}")
                continue
            for name, places in places_by_name.items():
                found[name].extend(places)
    found["e2e_tests_no_stage_runs"] = sorted(
        node.node_id for node in nodes if node.path.startswith(f"{test_inventory.E2E_TESTS}/") and not node.stages
    )
    for name, mark in _EXEMPTIONS.items():
        found[name] = sorted([*found[name], *(node.node_id for node in nodes if mark in node.markers)])
    return {
        "schema_version": SCHEMA_VERSION,
        "problems": sorted(set(problems)),
        "counters": {name: {"count": len(places), "locations": places} for name, places in found.items()},
    }


def render_markdown(report: dict[str, Any], previous: dict[str, Any] | None, note: str) -> str:
    rows = []
    for name, counter in report["counters"].items():
        delta = "-"
        if previous is not None:
            was = previous["counters"].get(name)
            delta = board_io.signed(counter["count"] - was["count"]) if was else "new"
        rows.append([name, counter["count"], delta])
    out = [
        "# Shapes that can pass without proof\n",
        "Counts of places to read, not of bugs; definitions are in "
        "`common/testing/false_green.py`. Frontend Vitest tests are not scanned.\n",
    ]
    if previous is None:
        out.append(f"{note}\n")
    if report["problems"]:
        out.append(
            f"**{len(report['problems'])} problems** (listed in the user-case report): a count that "
            "fell may be a file that was not read.\n"
        )
    out.append(board_io.table(["counter", "count", "delta"], rows))
    for name, counter in report["counters"].items():
        if counter["locations"]:
            places = "\n".join(f"- `{place}`" for place in counter["locations"])
            out.append(f"<details><summary>{name} ({counter['count']})</summary>\n\n{places}\n\n</details>\n")
    return "\n".join(out)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=test_inventory.REPO_ROOT)
    board_io.add_report_arguments(parser)
    args = parser.parse_args(argv)
    try:
        inventory = test_inventory.build_inventory(args.root)
        report = build_report(args.root, inventory.nodes, inventory.problems)
    except InventoryError as error:
        print(f"false_green: {error}", file=sys.stderr)
        return 1
    previous, note = board_io.load_previous(args.previous, SCHEMA_VERSION)
    board_io.emit(report, render_markdown(report, previous, note), args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
