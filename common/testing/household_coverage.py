"""Which functions of the backend a measurement executed.

The server runs under ``coverage``. A function counts as executed when a line of its own body
ran. The ``def`` line runs when the module is imported, and the body of a nested function belongs
to the nested function, so neither counts for the function around it.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
from pathlib import Path

import coverage

from common.testing import board_io

# The parts of the backend that a household's statements pass through.
AREAS = ("extraction", "reconciliation", "ledger", "reporting")

Shares = dict[str, dict[str, int]]
_Function = ast.FunctionDef | ast.AsyncFunctionDef


def _own_lines(function: _Function) -> set[int]:
    """The lines of one function's body, without the functions and classes written inside it."""
    lines: set[int] = set()
    pending: list[ast.AST] = list(function.body)
    while pending:
        node = pending.pop()
        if isinstance(node, _Function | ast.ClassDef):
            continue
        if isinstance(node, ast.stmt | ast.excepthandler | ast.match_case) and hasattr(node, "lineno"):
            lines.add(node.lineno)
        pending.extend(ast.iter_child_nodes(node))
    # A body on the line of its ``def`` runs at import, which says nothing about a call.
    return lines - {function.lineno}


def function_shares(source: Path, executed_lines: Mapping[str, set[int]]) -> Shares:
    """Executed and existing functions under ``source``, in total and for each area.

    ``executed_lines`` names each file by its path under ``source``.
    """
    shares = {name: {"executed": 0, "functions": 0} for name in ("total", *AREAS)}
    for path in sorted(source.rglob("*.py")):
        name = path.relative_to(source).as_posix()
        ran = executed_lines.get(name, set())
        area = name.split("/")[0]
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, _Function):
                continue
            hit = bool(_own_lines(node) & ran)
            for key in ("total", area):
                if key in shares:
                    shares[key]["functions"] += 1
                    shares[key]["executed"] += hit
    return shares


class Measure:
    """One coverage run of a process: the command that starts it, and what it ran."""

    def __init__(self, source: Path, scratch: Path) -> None:
        self.source = source.resolve()
        scratch.mkdir(parents=True, exist_ok=True)
        self.config = scratch / "coverage.rc"
        # ``sysmon`` sees every thread and greenlet at almost no cost. ``sigterm`` saves the data
        # of a process that is stopped with SIGTERM, which is how the measurement ends its server.
        self.config.write_text(
            "[run]\n"
            "core = sysmon\n"
            f"source = {self.source}\n"
            "concurrency = thread\n"
            "parallel = true\n"
            "sigterm = true\n"
            f"data_file = {scratch / 'data'}\n",
            encoding="utf-8",
        )

    def command(self, python: str) -> list[str]:
        """The start of a command line; the program or ``-m module`` follows."""
        return [python, "-m", "coverage", "run", f"--rcfile={self.config}"]

    def shares(self) -> Shares:
        if not list(self.config.parent.glob("data*")):
            raise RuntimeError("the measured process left no coverage data")
        collector = coverage.Coverage(config_file=str(self.config))
        collector.combine()
        data = collector.get_data()
        lines = {
            Path(measured).relative_to(self.source).as_posix(): set(data.lines(measured) or ())
            for measured in data.measured_files()
            if Path(measured).is_relative_to(self.source)
        }
        return function_shares(self.source, lines)


def _percent(share: Mapping[str, int]) -> float:
    return 100 * share["executed"] / share["functions"] if share["functions"] else 0.0


def table(now: Shares, before: Shares | None) -> str:
    rows = []
    for name in ("total", *AREAS):
        row: list[object] = [
            name,
            f"{now[name]['executed']} of {now[name]['functions']}",
            f"{_percent(now[name]):.1f}%",
        ]
        if before:
            row.append(f"{_percent(now[name]) - _percent(before[name]):+.1f} points")
        rows.append(row)
    headers = ["functions of the backend", "executed", "share"]
    if before:
        headers.append("delta to main")
    return board_io.table(headers, rows)
