"""Read the previous report of a test-board tool and write the new one."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

NO_BASELINE = "no baseline: no earlier report was given, so no delta is shown"


def add_report_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", type=Path, help="write the report as JSON")
    parser.add_argument("--markdown", type=Path, help="write the report as markdown")
    parser.add_argument(
        "--previous",
        type=Path,
        help="JSON report of an earlier run; the delta against it is shown",
    )


def load_previous(path: Path | None, schema_version: int) -> tuple[dict[str, Any] | None, str]:
    """``(report, note)``. A path that was given but can not be read is an error."""
    if path is None:
        return None, NO_BASELINE
    previous = json.loads(path.read_text(encoding="utf-8"))
    found = previous.get("schema_version")
    if found != schema_version:
        return None, (
            f"no comparable baseline: the earlier report has schema version {found}, this one has {schema_version}"
        )
    return previous, ""


def emit(report: dict[str, Any], markdown: str, args: argparse.Namespace) -> None:
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    if args.markdown:
        args.markdown.parent.mkdir(parents=True, exist_ok=True)
        args.markdown.write_text(markdown)
    else:
        print(markdown, end="")


def signed(value: int) -> str:
    return f"+{value}" if value > 0 else str(value)


def table(headers: list[str], rows: list[list[object]]) -> str:
    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "|".join("---" for _ in headers) + "|",
    ]
    lines += ["| " + " | ".join(str(cell) for cell in row) + " |" for row in rows]
    return "\n".join(lines) + "\n"
