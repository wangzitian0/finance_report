"""pytest plugin loaded by ``run_pytest``: one ``[test-time]`` line per finished test phase (#3479).

A gate check that times out leaves only the tail of the log. These lines name the tests that used the time, so the
budget is judged by measured seconds per test, not by the total.
"""

from __future__ import annotations

from typing import Any


def pytest_runtest_logreport(report: Any) -> None:
    print(
        f"[test-time] {report.nodeid} {report.when} {report.duration:.1f}s {report.outcome}",
        flush=True,
    )
