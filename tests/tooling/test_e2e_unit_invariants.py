"""AST guard ensuring every test under tests/e2e/ carries an execution marker."""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
_EXECUTION_MARKERS = frozenset({"smoke", "e2e", "llm", "journey"})


def _has_execution_marker(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute) and node.attr in _EXECUTION_MARKERS:
        return True
    if isinstance(node, ast.Call):
        return _has_execution_marker(node.func)
    if isinstance(node, (ast.List, ast.Tuple)):
        return any(_has_execution_marker(elt) for elt in node.elts)
    return False


def _find_unmarked_e2e_tests(source: str) -> list[str]:
    tree = ast.parse(source)
    has_module_pytestmark = any(
        isinstance(stmt, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "pytestmark"
            for target in stmt.targets
        )
        and _has_execution_marker(stmt.value)
        for stmt in tree.body
    )
    if has_module_pytestmark:
        return []
    unmarked: list[str] = []
    for stmt in tree.body:
        if isinstance(
            stmt, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and stmt.name.startswith("test_"):
            if not any(_has_execution_marker(dec) for dec in stmt.decorator_list):
                unmarked.append(f"{stmt.name}:{stmt.lineno}")
        elif isinstance(stmt, ast.ClassDef) and stmt.name.startswith("Test"):
            if any(_has_execution_marker(dec) for dec in stmt.decorator_list):
                continue
            for member in stmt.body:
                if isinstance(
                    member, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and member.name.startswith("test_"):
                    if not any(
                        _has_execution_marker(dec) for dec in member.decorator_list
                    ):
                        unmarked.append(f"{stmt.name}.{member.name}:{member.lineno}")
    return unmarked


def test_all_e2e_tests_carry_execution_marker() -> None:
    """Reject unmarked tests under tests/e2e/ that would never run in CI or staging."""
    assert _find_unmarked_e2e_tests("def test_orphan():\n    pass\n") == [
        "test_orphan:1"
    ]
    assert (
        _find_unmarked_e2e_tests("@pytest.mark.e2e\ndef test_ok():\n    pass\n") == []
    )

    offenders: dict[str, list[str]] = {}
    for path in sorted((REPO_ROOT / "tests/e2e").glob("test_*.py")):
        unmarked = _find_unmarked_e2e_tests(path.read_text(encoding="utf-8"))
        if unmarked:
            offenders[path.relative_to(REPO_ROOT).as_posix()] = unmarked
    assert offenders == {}, (
        f"Unmarked tests in tests/e2e/ never run in CI/staging: {offenders}"
    )
