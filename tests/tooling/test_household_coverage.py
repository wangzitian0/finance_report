"""How much of the backend one measurement executed: which functions count and how the share reads."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

from common.testing import household_coverage as executed

SOURCE = textwrap.dedent(
    """\
    import os


    def called(x):
        return x + 1


    def never_called():
        return 2


    def stub(): ...


    class Thing:
        def method(self):
            def inner():
                return 3

            return inner

        @property
        def unread(self):
            return 4
    """
)


def _source_tree(tmp_path: Path) -> Path:
    source = tmp_path / "src"
    for area in ("extraction", "ledger"):
        (source / area).mkdir(parents=True)
        (source / area / "__init__.py").write_text("")
    (source / "__init__.py").write_text("")
    (source / "extraction" / "work.py").write_text(SOURCE)
    (source / "ledger" / "idle.py").write_text("def sleeping():\n    return 0\n")
    return source


def test_a_function_is_executed_only_when_a_line_of_its_own_body_ran(
    tmp_path: Path,
) -> None:
    source = _source_tree(tmp_path)
    # Line numbers of work.py: the def lines ran at import; `called` and `method` ran.
    lines = {"extraction/work.py": {1, 4, 5, 8, 12, 15, 16, 17, 20, 22, 23}}

    shares = executed.function_shares(source, lines)

    # called and method; not never_called, stub, inner (its body never ran) or the property.
    assert shares["total"] == {"executed": 2, "functions": 7}
    assert shares["extraction"] == {"executed": 2, "functions": 6}
    assert shares["ledger"] == {"executed": 0, "functions": 1}
    assert shares["reconciliation"] == {"executed": 0, "functions": 0}
    assert set(shares) == {"total", *executed.AREAS}


def test_a_server_that_is_stopped_with_sigterm_still_says_what_it_ran(
    tmp_path: Path,
) -> None:
    """The measurement ends the server with SIGTERM; lines lost there would read as code that never ran."""
    source = _source_tree(tmp_path)
    program = tmp_path / "server.py"
    program.write_text(
        textwrap.dedent(
            f"""\
            import os, signal, sys, threading, time
            sys.path.insert(0, {str(tmp_path)!r})
            from src.extraction import work

            worker = threading.Thread(target=work.called, args=(1,))
            worker.start()
            worker.join()
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(30)
            """
        )
    )
    measure = executed.Measure(source, tmp_path / "data")

    ran = subprocess.run([*measure.command(sys.executable), str(program)], timeout=60)

    assert ran.returncode != 0
    assert measure.shares()["extraction"]["executed"] == 1


def test_the_table_states_the_share_and_its_change() -> None:
    def shares(total: int, extraction: int) -> dict[str, dict[str, int]]:
        out = {area: {"executed": 0, "functions": 10} for area in executed.AREAS}
        out["total"] = {"executed": total, "functions": 200}
        out["extraction"] = {"executed": extraction, "functions": 10}
        return out

    page = executed.table(shares(100, 4), shares(80, 5))
    alone = executed.table(shares(100, 4), None)

    assert "| total | 100 of 200 | 50.0% | +10.0 points |" in page
    assert "| extraction | 4 of 10 | 40.0% | -10.0 points |" in page
    assert "| total | 100 of 200 | 50.0% |" in alone
    assert "points" not in alone
