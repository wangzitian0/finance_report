"""pytest plugin loaded by ``run_pytest``: short time lines and the names of the running tests (#3479).

A gate check that times out leaves only the last 2000 characters of its log. Per test, one short ``[test-time]`` line
(the call seconds; a setup or teardown only when it took 5 s or more) lets all 21 core tests fit in that tail. Every 30 s
a ``[test-running]`` line names the tests that have not finished and for how long, so a timeout shows which test was
still running, not only the ones that finished.
"""

from __future__ import annotations

import threading
import time
from typing import Any

_SLOW_PHASE_SECONDS = 5.0
_RUNNING_EVERY_SECONDS = 30.0


def _short(nodeid: str) -> str:
    path, _, name = nodeid.partition("::")
    stem = path.rsplit("/", 1)[-1].removesuffix(".py").removeprefix("test_")
    return f"{stem}::{name.removeprefix('test_')}"[:60]


def pytest_runtest_logreport(report: Any) -> None:
    if report.when != "call" and report.duration < _SLOW_PHASE_SECONDS:
        return
    print(
        f"[test-time] {_short(report.nodeid)} {report.when} {report.duration:.1f}s {report.outcome}",
        flush=True,
    )


class RunningTests:
    """The tests that have started and not finished, with their start times."""

    def __init__(self) -> None:
        self._started: dict[str, float] = {}
        self._lock = threading.Lock()

    def start(self, nodeid: str, now: float | None = None) -> None:
        with self._lock:
            self._started.setdefault(nodeid, time.monotonic() if now is None else now)

    def finish(self, nodeid: str) -> None:
        with self._lock:
            self._started.pop(nodeid, None)

    def summary(self, now: float | None = None) -> str:
        current = time.monotonic() if now is None else now
        with self._lock:
            running = sorted(self._started.items(), key=lambda item: item[1])
        if not running:
            return "[test-running] none"
        return "[test-running] " + " ".join(
            f"{_short(nodeid)} {int(current - began)}s" for nodeid, began in running
        )


_running = RunningTests()
_stop = threading.Event()
_thread: threading.Thread | None = None


def pytest_runtest_logstart(nodeid: str, location: Any) -> None:
    _running.start(nodeid)


def pytest_runtest_logfinish(nodeid: str, location: Any) -> None:
    _running.finish(nodeid)


def pytest_configure(config: Any) -> None:
    global _thread
    if hasattr(config, "workerinput"):  # an xdist worker: only the controller prints
        return

    def _print_running() -> None:
        while not _stop.wait(_RUNNING_EVERY_SECONDS):
            print(_running.summary(), flush=True)

    _thread = threading.Thread(target=_print_running, daemon=True)
    _thread.start()


def pytest_unconfigure(config: Any) -> None:
    _stop.set()
