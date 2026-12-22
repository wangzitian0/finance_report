"""pytest plugin of ``mutation_report``: who ran, and which copy was imported.

Loaded with ``-p common.testing.mutation_probe``. It appends ``PASS <nodeid>``,
``FAIL <nodeid>`` (the test itself failed) or ``ERROR <nodeid>`` (its setup or
teardown did) to ``$MUTATION_PROBE_LOG``, and stops the run when ``src`` is
imported from anywhere but ``$MUTATION_SOURCE_ROOT``: a mutant that the tests
never import would be reported as a survivor.

It imports ``src.main`` before the tests are collected. A mutant runs only a few
test files, and some modules import only in the application's order (``import
src.pricing`` alone meets a cycle with ``src.ledger``); without this such a run
dies at collection and says nothing about the mutant.

The books check of the integration journeys runs in a fixture teardown. Its
conftest adds ``("books_check", "failed")`` to the test's ``user_properties``, and
such a failure is logged as ``FAIL``: it is the verdict of the journey. Every
other teardown failure stays ``ERROR``, and so does this one when the setup of the
test failed.
"""

from __future__ import annotations

from importlib import import_module, util
import os
from pathlib import Path

import pytest

_BOOKS_CHECK_FAILED = ("books_check", "failed")
_SET_UP: set[str] = set()


def pytest_configure(config: pytest.Config) -> None:
    expected = os.environ.get("MUTATION_SOURCE_ROOT")
    if not expected:
        return
    import src

    found = Path(str(src.__file__)).resolve()
    if not found.is_relative_to(Path(expected).resolve()):
        raise pytest.UsageError(f"src is imported from {found}, not from the scratch copy {expected}")


def pytest_sessionstart(session: pytest.Session) -> None:
    # After the conftest files have set the test environment, before collection.
    if os.environ.get("MUTATION_SOURCE_ROOT") and util.find_spec("src.main"):
        import_module("src.main")


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    log = os.environ.get("MUTATION_PROBE_LOG")
    if not log:
        return
    if report.when == "setup" and report.passed:
        _SET_UP.add(report.nodeid)
    if report.failed:
        judged = report.when == "call" or (
            report.when == "teardown" and report.nodeid in _SET_UP and _BOOKS_CHECK_FAILED in report.user_properties
        )
        outcome = "FAIL" if judged else "ERROR"
    elif report.when == "call" and report.passed:
        outcome = "PASS"
    else:
        return
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(f"{outcome} {report.nodeid}\n")
