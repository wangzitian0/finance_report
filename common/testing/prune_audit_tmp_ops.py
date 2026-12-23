"""Operators on values and wiring: constants, keyword arguments, call results, query conditions, decorators,
literal elements, dependency annotations and enum members."""

from __future__ import annotations

import ast
import copy
from dataclasses import dataclass

WORDING = {
    "description",
    "summary",
    "title",
    "detail",
    "help",
    "tags",
    "examples",
    "example",
    "doc",
    "comment",
    "response_description",
    "message",
    "msg",
    "reason",
    "label",
    "explanation",
    "hint",
}
CHAIN = {
    "where",
    "filter",
    "order_by",
    "group_by",
    "having",
    "limit",
    "offset",
    "distinct",
    "join",
    "outerjoin",
    "options",
    "execution_options",
    "populate_existing",
    "strip",
    "lower",
    "upper",
    "casefold",
    "quantize",
    "replace",
    "rstrip",
    "lstrip",
    "astimezone",
    "correlate",
}
CONDITIONS = {
    "where",
    "filter",
    "and_",
    "or_",
    "order_by",
    "group_by",
    "having",
    "options",
    "values",
    "set_",
}
ANNOTATIONS = {
    "ReadCtx": "__import__('src.deps', fromlist=['Ctx']).Ctx",
    "ReadDbSession": "__import__('src.deps', fromlist=['DbSession']).DbSession",
    "EmailStr": "str",
}


@dataclass(frozen=True)
class Edit:
    cls: str
    line: int
    col: int
    end_line: int
    end_col: int
    new: str
    stmt_line: int
    stmt_end: int
    scope: str
    hint: str = ""


def _names(stmt: ast.AST, enclosing: str) -> str:
    """The symbol this statement defines: tests of it are the tests of the code that names the symbol."""
    if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        named = [n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)]
        if named:
            return " ".join(named)
    return enclosing


def _logger(node: ast.Call) -> bool:
    text = ast.unparse(node.func)
    return "logger" in text or text.startswith("warnings.")


def _skipped(tree: ast.Module) -> set[int]:
    """Nodes that carry wording only: docstrings, log and error messages, ``__all__``, annotations."""
    out: set[int] = set()

    def drop(node: ast.AST) -> None:
        out.update(map(id, ast.walk(node)))

    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            drop(node)
        elif isinstance(node, ast.Call) and _logger(node):
            drop(node)
        elif isinstance(node, ast.JoinedStr):
            drop(node)
        elif isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            for arg in node.exc.args:
                if not isinstance(arg, ast.Name):
                    drop(arg)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = {t.id for t in targets if isinstance(t, ast.Name)}
            if names & {"__all__", "__tablename__"}:
                drop(node)
        if isinstance(node, ast.keyword) and node.arg in WORDING:
            drop(node)
        if isinstance(node, ast.arg) and node.annotation is not None:
            drop(node.annotation)
        if isinstance(node, ast.AnnAssign):
            drop(node.annotation)
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.returns is not None
        ):
            drop(node.returns)
        if isinstance(node, ast.Subscript) and ast.unparse(node.value).split(".")[
            -1
        ] in (
            "Literal",
            "Annotated",
            "list",
            "dict",
            "tuple",
            "Mapped",
            "Optional",
            "Callable",
            "Sequence",
            "set",
        ):
            drop(node.slice)
    return out


def enum_members(sources: list[str]) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for source in sources:
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ClassDef) and any(
                "Enum" in ast.unparse(b) for b in node.bases
            ):
                names = [
                    t.id
                    for s in node.body
                    if isinstance(s, ast.Assign)
                    for t in s.targets
                    if isinstance(t, ast.Name) and t.id.isupper()
                ]
                if len(names) > 1:
                    found[node.name] = names
    return found


def edits(
    source: str, enums: dict[str, list[str]], *, interface: bool = False
) -> list[Edit]:
    tree = ast.parse(source)
    skip = _skipped(tree)
    owner: dict[int, ast.stmt] = {}
    in_function: set[int] = set()
    scope_name: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.stmt):
            for child in ast.walk(node):
                owner[id(child)] = node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for child in ast.walk(node):
                scope_name[id(child)] = node.name
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for top in node.body:
                in_function.update(map(id, ast.walk(top)))
    found: dict[tuple, Edit] = {}

    def add(cls: str, node: ast.AST, new: str) -> None:
        stmt = owner.get(id(node), node)
        compound = isinstance(
            stmt,
            (
                ast.If,
                ast.While,
                ast.For,
                ast.AsyncFor,
                ast.With,
                ast.AsyncWith,
                ast.FunctionDef,
                ast.AsyncFunctionDef,
                ast.ClassDef,
                ast.Try,
            ),
        )
        start = node.lineno if compound else stmt.lineno
        end = node.end_lineno if compound else stmt.end_lineno
        key = (node.lineno, node.col_offset, node.end_lineno, node.end_col_offset, new)
        found.setdefault(
            key,
            Edit(
                cls,
                node.lineno,
                node.col_offset,
                node.end_lineno,
                node.end_col_offset,
                new,
                start,
                end,
                "function" if id(node) in in_function else "module",
                _names(stmt, scope_name.get(id(node), "")),
            ),
        )

    def annotation(node: ast.expr | None) -> None:
        if node is None:
            return
        if isinstance(node, ast.Name) and node.id in ANNOTATIONS:
            add("wiring", node, ANNOTATIONS[node.id])
        for sub in ast.walk(node):
            if isinstance(sub, ast.Subscript) and ast.unparse(sub.value).endswith(
                "Literal"
            ):
                add("annotation", sub, "str")

    for node in ast.walk(tree):
        if isinstance(node, ast.arg):
            annotation(node.annotation)
        if isinstance(node, ast.AnnAssign):
            annotation(node.annotation)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for decorator in node.decorator_list:
                if ast.unparse(decorator).split("(")[0] not in (
                    "dataclass",
                    "property",
                    "classmethod",
                    "staticmethod",
                ):
                    add("decorator", _Line(decorator), "")
        if id(node) in skip:
            continue
        if isinstance(node, ast.Constant):
            value = node.value
            if isinstance(value, bool):
                add("const", node, repr(not value))
            elif isinstance(value, (int, float)):
                add("const", node, repr(value + 1))
            elif isinstance(value, str) and node.lineno == node.end_lineno:
                add(
                    "const",
                    node,
                    "'.*'"
                    if "^" in value or value.endswith("$")
                    else repr(value + "_x" if value else "x"),
                )
        elif isinstance(node, ast.Call) and not _logger(node):
            name = (
                node.func.attr
                if isinstance(node.func, ast.Attribute)
                else getattr(node.func, "id", "")
            )
            for index, keyword in enumerate(node.keywords):
                if keyword.arg in WORDING:
                    continue
                changed = copy.deepcopy(node)
                del changed.keywords[index]
                add("kwarg", node, ast.unparse(changed))
            if isinstance(node.func, ast.Attribute) and name in CHAIN:
                add(
                    "chain",
                    node,
                    ast.unparse(node.func.value)
                    if _simple(node.func.value)
                    else f"({ast.unparse(node.func.value)})",
                )
            elif (
                len(node.args) == 1
                and not node.keywords
                and not isinstance(node.args[0], (ast.Starred, ast.GeneratorExp))
            ):
                add("unwrap", node, f"({ast.unparse(node.args[0])})")
            elif (
                not node.args
                and not node.keywords
                and isinstance(node.func, ast.Attribute)
            ):
                add("unwrap", node, f"({ast.unparse(node.func.value)})")
            if name in CONDITIONS and len(node.args) > 1:
                for index in range(len(node.args)):
                    changed = copy.deepcopy(node)
                    del changed.args[index]
                    add("condition", node, ast.unparse(changed))
            if name in CONDITIONS and len(node.args) == 1 and name not in CHAIN:
                add(
                    "condition",
                    node,
                    f"{ast.unparse(node.func)}()"
                    if name in ("values", "set_")
                    else "__import__('sqlalchemy').true()",
                )
        elif isinstance(node, (ast.List, ast.Tuple, ast.Set)) and isinstance(
            getattr(node, "ctx", ast.Load()), ast.Load
        ):
            for index in range(len(node.elts)):
                if isinstance(node, ast.Tuple) and len(node.elts) <= 1:
                    continue
                changed = copy.deepcopy(node)
                del changed.elts[index]
                text = ast.unparse(changed)
                if isinstance(node, ast.Set) and not changed.elts:
                    text = "set()"
                add("element", node, text)
        elif isinstance(node, ast.Dict):
            for index in range(len(node.keys)):
                changed = copy.deepcopy(node)
                del changed.keys[index], changed.values[index]
                add("element", node, ast.unparse(changed))
        elif (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in enums
        ):
            members = enums[node.value.id]
            if node.attr in members:
                other = members[(members.index(node.attr) + 1) % len(members)]
                add("enum", node, f"{node.value.id}.{other}")
    return [found[k] for k in sorted(found)]


def _simple(node: ast.expr) -> bool:
    return isinstance(
        node, (ast.Name, ast.Attribute, ast.Call, ast.Subscript, ast.Constant)
    )


class _Line(ast.AST):
    """A decorator with its ``@``: removing it leaves an empty line."""

    def __init__(self, node: ast.expr) -> None:
        super().__init__()
        self.lineno, self.col_offset = node.lineno, node.col_offset - 1
        self.end_lineno, self.end_col_offset = node.end_lineno, node.end_col_offset


def apply(source: bytes, edit: Edit) -> bytes:
    lines = source.split(b"\n")
    start = sum(len(line) + 1 for line in lines[: edit.line - 1]) + edit.col
    end = sum(len(line) + 1 for line in lines[: edit.end_line - 1]) + edit.end_col
    return source[:start] + edit.new.encode() + source[end:]
