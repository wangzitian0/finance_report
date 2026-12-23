"""Operators that delete: a statement, a guard, an ownership condition, a lock, a database constraint."""

from __future__ import annotations

import ast
import copy
import re
from dataclasses import dataclass

OWNER = ("user_id", "owner_id")
_SQL_OWNER = re.compile(r"(?:\b\w+\.)?\buser_id\s*=\s*:user_id\b")
_ADVISORY = "pg_advisory_xact_lock"
_TRUE = "__import__('sqlalchemy').true()"


@dataclass(frozen=True)
class Edit:
    cls: str  # deletion | guard | owner | lock | constraint
    line: int
    col: int
    end_line: int
    end_col: int
    new: str
    stmt_line: (
        int  # the enclosing statement: its lines decide which tests cover the edit
    )
    stmt_end: int
    scope: str  # function | module
    hint: str = ""  # a name that tests of this edit are likely to mention


def _text(node: ast.AST) -> str:
    return ast.unparse(node)


def _name(call: ast.Call) -> str:
    return (
        call.func.attr
        if isinstance(call.func, ast.Attribute)
        else getattr(call.func, "id", "")
    )


def _is_logging(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and "logger" in _text(node.func)


def _statements(tree: ast.Module):
    """Every statement inside a function body, once."""
    seen = set()
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for top in function.body:
            for node in ast.walk(top):
                if isinstance(node, ast.stmt) and id(node) not in seen:
                    seen.add(id(node))
                    yield node


def _deletions(node: ast.stmt) -> str | None:
    if isinstance(node, ast.Expr):
        value = node.value.value if isinstance(node.value, ast.Await) else node.value
        return (
            "pass" if isinstance(value, ast.Call) and not _is_logging(value) else None
        )
    if isinstance(
        node,
        (ast.Assign, ast.AugAssign, ast.Raise, ast.Delete, ast.Continue, ast.Break),
    ):
        return "pass"
    if isinstance(node, ast.AnnAssign):
        return "pass" if node.value is not None else None
    if isinstance(node, ast.Return) and node.value is not None:
        return (
            None
            if isinstance(node.value, ast.Constant) and node.value.value is None
            else "return None"
        )
    return None


def _rejects(node: ast.If) -> bool:
    last = node.body[-1]
    if not node.orelse and isinstance(
        last, (ast.Raise, ast.Return, ast.Continue, ast.Break)
    ):
        return True
    return any(isinstance(s, ast.Raise) for s in node.body)


def _owner_side(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr in OWNER


def _column_of_a_table(node: ast.AST) -> bool:
    """``Model.column``, ``alias.c.column``: an expression that builds SQL, not a Python value."""
    if not isinstance(node, ast.Attribute):
        return False
    base = node.value
    if isinstance(base, ast.Attribute) and base.attr == "c":
        return True
    text = _text(base).split(".")[-1].split("[")[0]
    return bool(re.match(r"_?[A-Z]", text)) or text == "cls"


def _owner_compare(node: ast.Compare) -> str | None:
    if len(node.ops) != 1:
        return None
    op, left, right = node.ops[0], node.left, node.comparators[0]
    sides = (left, right)
    owned = any(_owner_side(s) for s in sides) or (
        any(isinstance(s, ast.Name) and s.id in OWNER for s in sides)
        and any(
            isinstance(s, ast.Attribute) and s.attr == "id" and "User" in _text(s)
            for s in sides
        )
    )
    if not owned:
        return None
    if isinstance(op, (ast.Is, ast.IsNot)) or any(
        isinstance(s, ast.Constant) and s.value is None for s in sides
    ):
        return None
    if any(_column_of_a_table(s) for s in sides):
        return f"({_TRUE})"
    if isinstance(op, ast.Eq):
        return "(True)"
    return "(False)" if isinstance(op, ast.NotEq) else None


def _without_keyword(call: ast.Call, name: str) -> str:
    changed = copy.deepcopy(call)
    changed.keywords = [k for k in changed.keywords if k.arg != name]
    return _text(changed)


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def edits(source: str) -> list[Edit]:
    tree = ast.parse(source)
    found: dict[tuple, Edit] = {}
    owner_of: dict[int, ast.stmt] = {}
    in_function: set[int] = set()
    classes: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.stmt):
            for child in ast.walk(node):
                owner_of[id(child)] = (
                    node  # walk is outer first: the innermost statement stays
                )
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for top in node.body:
                in_function.update(map(id, ast.walk(top)))
        if isinstance(node, ast.ClassDef):
            for child in ast.walk(node):
                classes[id(child)] = node.name

    def add(cls: str, node: ast.AST, new: str, hint: str = "") -> None:
        stmt = owner_of.get(id(node), node)
        key = (cls, node.lineno, node.col_offset, node.end_lineno, node.end_col_offset)
        head_only = isinstance(
            stmt, (ast.If, ast.While, ast.For, ast.AsyncFor, ast.With, ast.AsyncWith)
        )
        start = node.lineno if head_only else stmt.lineno
        end = node.end_lineno if head_only else stmt.end_lineno
        scope = "function" if id(node) in in_function else "module"
        found[key] = Edit(
            cls,
            node.lineno,
            node.col_offset,
            node.end_lineno,
            node.end_col_offset,
            new,
            start,
            end,
            scope,
            hint,
        )

    shared = {
        name for n in ast.walk(tree) if isinstance(n, ast.Nonlocal) for name in n.names
    }
    for node in _statements(tree):
        new = _deletions(node)
        target = (
            node.targets[0]
            if isinstance(node, ast.Assign)
            else getattr(node, "target", None)
        )
        if new == "pass" and isinstance(target, ast.Name) and target.id in shared:
            new = f"{target.id} = None"  # deleting the only binding of a nonlocal name does not compile
        if new:
            add("deletion", node, new)
        if isinstance(node, ast.If) and _rejects(node):
            add("guard", node.test, "(False)")
        if isinstance(node, ast.Assert):
            add("guard", node, "pass")
        if isinstance(node, ast.Expr) and re.search(
            r"advisory|_lock\b|_lock\(|_LOCK\b|_lock_\w+\(", _text(node)
        ):
            add("lock", node, "pass")
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if "lock" in _text(item.context_expr).lower():
                    add(
                        "lock",
                        item.context_expr,
                        "__import__('contextlib').nullcontext()",
                    )

    for node in ast.walk(tree):
        inside = id(node) in in_function
        if isinstance(node, ast.Compare) and inside:
            new = _owner_compare(node)
            if new:
                add("owner", node, new)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _SQL_OWNER.search(node.value):
                add("owner", node, repr(_SQL_OWNER.sub(r"(\g<0> OR TRUE)", node.value)))
            if _ADVISORY + "(" in node.value:
                add(
                    "lock",
                    node,
                    repr(node.value.replace(_ADVISORY, "")),
                    classes.get(id(node), ""),
                )
        if not isinstance(node, ast.Call):
            continue
        name = _name(node)
        if (
            name in ("in_", "not_in")
            and isinstance(node.func, ast.Attribute)
            and _owner_side(node.func.value)
        ):
            add("owner", node, f"({_TRUE})")
        if name == "filter_by" and any(k.arg in OWNER for k in node.keywords):
            add(
                "owner",
                node,
                _without_keyword(
                    node, next(k.arg for k in node.keywords if k.arg in OWNER)
                ),
            )
        if name == "with_for_update":
            add("lock", node, _text(node.func.value))
        if _keyword(node, "with_for_update") is not None:
            add("lock", node, _without_keyword(node, "with_for_update"))
        if name == _ADVISORY and node.args:
            add("lock", node, _text(node.args[0]))
        hint = classes.get(id(node), "")
        given = _keyword(node, "name")
        label = given.value if isinstance(given, ast.Constant) else ""
        if name == "CheckConstraint" and node.args:
            changed = copy.deepcopy(node)
            changed.args[0] = ast.Constant("true")
            add("constraint", node, _text(changed), f"{hint} {label}")
        if name == "UniqueConstraint":
            kept = (
                f"name={_text(given)}"
                if given is not None
                else f"name='weakened_{node.lineno}'"
            )
            add(
                "constraint",
                node,
                f"__import__('sqlalchemy').CheckConstraint('true', {kept})",
                f"{hint} {label}",
            )
        unique = _keyword(node, "unique")
        if (
            name in ("Index", "Column", "mapped_column")
            and isinstance(unique, ast.Constant)
            and unique.value is True
        ):
            changed = copy.deepcopy(node)
            next(k for k in changed.keywords if k.arg == "unique").value = ast.Constant(
                False
            )
            first = (
                node.args[0].value
                if node.args and isinstance(node.args[0], ast.Constant)
                else ""
            )
            add("constraint", node, _text(changed), f"{hint} {first}")
    locked = {k[1:] for k in found if k[0] == "lock"}  # one mutant, counted as a lock
    return [
        found[k] for k in sorted(found) if not (k[0] == "deletion" and k[1:] in locked)
    ]


def apply(source: bytes, edit: Edit) -> bytes:
    lines = source.split(b"\n")
    start = sum(len(line) + 1 for line in lines[: edit.line - 1]) + edit.col
    end = sum(len(line) + 1 for line in lines[: edit.end_line - 1]) + edit.end_col
    return source[:start] + edit.new.encode() + source[end:]
