"""The one page of the test board: can a user trust what the product books? A report, not a gate.

Usage::

    python -m common.testing.board_page --reports DIR --markdown F [--previous DIR]

``DIR`` holds the JSON of the three board tools (``board_baseline.MEMBERS``). The
page leads with the user cases by their journeys (``uc_report``): red where a
journey shows wrong books, green where one passes, and the cases that have no
journey yet. A report that is missing is said to be missing, never left out.
The full reports stay in the ``test-board`` artifact.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from common.testing import board_io
from common.testing.board_baseline import MEMBERS

NAMES = tuple(member.removesuffix(".json") for member in MEMBERS)
BROKEN_BOOKS = "journeys_with_a_broken_invariant"
UNAVAILABLE = "not available"


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


def _changes(rows: Mapping[str, Any], previous: Mapping[str, Any] | None) -> list[str]:
    old = (previous or {}).get("use_cases", {})
    if not any("journey" in row for row in old.values()):
        return ["no baseline: `main` has no earlier journey status to compare with"]
    changed = [
        f"- {case}: {old.get(case, {}).get('journey', 'not listed')} -> {row['journey']}"
        for case, row in rows.items()
        if old.get(case, {}).get("journey") != row["journey"]
    ]
    return changed or ["none"]


def _journeys(report: Mapping[str, Any] | None, previous: Mapping[str, Any] | None) -> list[str]:
    if report is None:
        return [f"**Journeys: {UNAVAILABLE}.** The user case report was not made."]
    rows = report["use_cases"]
    by_status = {
        status: [c for c, row in rows.items() if row["journey"] == status] for status in ("green", "red", "none")
    }
    lines = [
        f"**Journeys through the product: {len(by_status['green'])} green, {len(by_status['red'])} red, "
        f"{len(by_status['none'])} without a journey (of {len(rows)} user cases).**",
        "",
        "## Red: a journey shows wrong books",
        "",
    ]
    if by_status["red"]:
        lines += ["| UC | user case | what a user sees |", "|---|---|---|"]
        lines += [
            f"| {case} | {_cell(rows[case]['title'])} | {_cell(wrong['reason'] or wrong['test'])} |"
            for case in by_status["red"]
            for wrong in rows[case]["known_wrong"]
        ]
    else:
        lines.append("none")
    lines += ["", "## Changed since main", "", *_changes(rows, previous)]
    for status, title in (("none", "No journey yet"), ("green", "Green")):
        lines += [
            "",
            f"## {title} ({len(by_status[status])})",
            "",
            ", ".join(by_status[status]) or "none",
        ]
    return lines


def _broken_books(report: Mapping[str, Any] | None, previous: Mapping[str, Any] | None) -> str:
    label = "Journeys that end with a declared broken books check"
    if report is None:
        return f"{label}: {UNAVAILABLE}"
    count = report["counters"][BROKEN_BOOKS]["count"]
    before = (previous or {}).get("counters", {}).get(BROKEN_BOOKS)
    delta = f" ({board_io.signed(count - before['count'])})" if before else ""
    return f"{label}: {count}{delta}"


def _classification(report: Mapping[str, Any] | None) -> str:
    spread = (report or {}).get("range")
    if not spread:
        return f"Classification: {UNAVAILABLE}"
    return (
        f"Classification: {spread['lowest']} to {spread['highest']} of {report['score']['total']} "
        f"synthetic rows over {spread['recordings']} recordings"
    )


def render(reports: Mapping[str, Any], previous: Mapping[str, Any]) -> str:
    """The page from the three reports of this run and, where they exist, those of ``main``."""
    uc, shapes = reports.get("uc_report"), reports.get("false_green")
    problems = [p for report in (uc, shapes) if report for p in report.get("problems", [])]
    lines = [
        "# Test board",
        "",
        *_journeys(uc, previous.get("uc_report")),
        "",
        "## Beside the journeys",
        "",
        f"- {_broken_books(shapes, previous.get('false_green'))}",
        f"- {_classification(reports.get('classification_report'))}",
    ]
    if problems:
        lines += [
            "",
            f"## Problems ({len(problems)})",
            "",
            *(f"- {problem}" for problem in problems),
        ]
    return "\n".join(lines) + "\n"


def _load(directory: Path | None) -> tuple[dict[str, Any], list[str]]:
    """The reports that can be read, and the ones that are there and cannot."""
    reports: dict[str, Any] = {}
    unreadable = []
    for name in NAMES:
        path = directory / f"{name}.json" if directory else None
        if path is None or not path.is_file():
            continue
        try:
            reports[name] = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as error:
            unreadable.append(f"board_page: {path}: {error}")
    return reports, unreadable


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--markdown", type=Path, required=True)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args(argv)
    reports, unreadable = _load(args.reports)
    previous, unreadable_before = _load(args.previous)
    page = render(reports, previous)
    args.markdown.parent.mkdir(parents=True, exist_ok=True)
    args.markdown.write_text(page, encoding="utf-8")
    print(page)
    for line in (*unreadable, *unreadable_before):
        print(line, file=sys.stderr)
    return 1 if unreadable or unreadable_before else 0


if __name__ == "__main__":
    raise SystemExit(main())
