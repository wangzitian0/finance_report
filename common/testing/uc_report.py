"""Which user cases have proof, and at which layer. A report, not a gate.

Usage::

    python -m common.testing.uc_report [--json F] [--markdown F] [--previous F]

A test claims a user case with ``@pytest.mark.uc("UC-05")``. The claim means a
person read the test and saw it assert that behaviour; this scan can not check
that. It only counts the claims of the static inventory (``test_inventory``).

- *Proof* of a user case: a marked test function that a stage runs.
- *Strongest pre-merge proof*: the highest layer of a marked test that a ``ci/``
  stage runs, ranked ``unit < api < integration < browser``; ``none`` otherwise.
- *Post-merge only*: layers of marked tests that run only after merge.

The exit code is non-zero only when the report itself can not be trusted: an
unreadable registry, a marker with an unknown id, a marker on a tooling test, or
a scan that fails. Low or falling coverage never fails a run.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from common.testing import board_io, test_inventory
from common.testing.test_inventory import InventoryError, TestNode

SCHEMA_VERSION = 1
REGISTRY = "common/meta/data/user_cases.yaml"
FIELDS = frozenset({"id", "title", "level", "domain"})
LEVELS = ("core", "edge")
# Weakest first. Tooling tests are not product proof and are refused.
PROOF_LAYERS = ("unit", "api", "integration", "browser")
NONE = "none"


@dataclass(frozen=True)
class UserCase:
    id: str
    title: str
    level: str
    domain: str


def load_registry(path: Path) -> list[UserCase]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    entries = document.get("user_cases") if isinstance(document, dict) else None
    if not entries:
        raise InventoryError(f"{path}: no user_cases list")
    cases: dict[str, UserCase] = {}
    for entry in entries:
        if set(entry) != FIELDS:
            raise InventoryError(f"{path}: entry {entry!r} must have exactly {sorted(FIELDS)}")
        case = UserCase(**{key: str(entry[key]) for key in FIELDS})
        if not re.fullmatch(r"UC-\d{2}", case.id):
            raise InventoryError(f"{path}: bad user case id {case.id!r}")
        if case.level not in LEVELS:
            raise InventoryError(f"{path}: {case.id} has unknown level {case.level!r}")
        if case.id in cases:
            raise InventoryError(f"{path}: {case.id} is listed twice")
        cases[case.id] = case
    return [cases[key] for key in sorted(cases)]


def _strongest(nodes: Sequence[TestNode]) -> str:
    layers = [PROOF_LAYERS.index(n.layer) for n in nodes if n.pre_merge]
    return PROOF_LAYERS[max(layers)] if layers else NONE


def build_report(cases: Sequence[UserCase], nodes: Sequence[TestNode]) -> dict[str, Any]:
    known = {case.id for case in cases}
    claims: dict[str, list[TestNode]] = {case.id: [] for case in cases}
    for node in nodes:
        for uc_id in node.uc_ids:
            where = f"{node.path}:{node.line} ({node.qualname})"
            if uc_id not in known:
                raise InventoryError(f"{where}: unknown user case id {uc_id!r}")
            if node.layer not in PROOF_LAYERS:
                raise InventoryError(
                    f"{where}: {uc_id} is claimed by a {node.layer} test, which does not exercise the product"
                )
            claims[uc_id].append(node)

    use_cases: dict[str, Any] = {}
    for case in cases:
        marked = claims[case.id]
        use_cases[case.id] = {
            "title": case.title,
            "level": case.level,
            "domain": case.domain,
            "tests": {layer: sorted(n.node_id for n in marked if n.layer == layer) for layer in PROOF_LAYERS},
            "pre_merge_tests": sorted(n.node_id for n in marked if n.pre_merge),
            "post_merge_only_layers": sorted(
                {n.layer for n in marked if n.stages and not n.pre_merge},
                key=PROOF_LAYERS.index,
            ),
            "tests_no_stage_runs": sorted(n.node_id for n in marked if not n.stages),
            "strongest_pre_merge": _strongest(marked),
        }

    layer_counts = {}
    for layer in test_inventory.LAYERS:
        mine = [n for n in nodes if n.layer == layer]
        layer_counts[layer] = {
            "test_functions": len(mine),
            "pre_merge": sum(n.pre_merge for n in mine),
            "post_merge_only": sum(bool(n.stages) and not n.pre_merge for n in mine),
            "no_stage": sum(not n.stages for n in mine),
        }

    uncovered = [uc_id for uc_id, row in use_cases.items() if row["strongest_pre_merge"] == NONE]
    core = [c.id for c in cases if c.level == "core"]
    return {
        "schema_version": SCHEMA_VERSION,
        "layer_counts": layer_counts,
        "use_cases": use_cases,
        "summary": {
            "total": len(cases),
            "covered_pre_merge": len(cases) - len(uncovered),
            "core_total": len(core),
            "core_covered_pre_merge": len(set(core) - set(uncovered)),
            "uncovered_pre_merge": uncovered,
        },
    }


def render_delta(report: dict[str, Any], previous: dict[str, Any] | None, note: str) -> str:
    out = ["## Delta\n"]
    if previous is None:
        out.append(f"{note}\n")
        return "\n".join(out)
    signed = board_io.signed
    before, after = previous["summary"], report["summary"]
    for key in ("covered_pre_merge", "core_covered_pre_merge", "total"):
        out.append(f"- {key}: {after[key]} ({signed(after[key] - before[key])})")
    for layer, counts in report["layer_counts"].items():
        was = previous["layer_counts"].get(layer, {}).get("test_functions", 0)
        if counts["test_functions"] != was:
            out.append(
                f"- {layer} test functions: {counts['test_functions']} ({signed(counts['test_functions'] - was)})"
            )
    old, new = previous["use_cases"], report["use_cases"]
    for uc_id in sorted(set(old) | set(new)):
        was = old.get(uc_id, {}).get("strongest_pre_merge", "not listed")
        now = new.get(uc_id, {}).get("strongest_pre_merge", "not listed")
        if was != now:
            out.append(f"- {uc_id} strongest pre-merge proof: {was} -> {now}")
    return "\n".join(out) + "\n"


def render_markdown(report: dict[str, Any], previous: dict[str, Any] | None, note: str) -> str:
    summary = report["summary"]
    layers = report["layer_counts"]
    head = (
        "# User case proof\n\n"
        f"{summary['covered_pre_merge']} of {summary['total']} user cases have a "
        f"pre-merge proof ({summary['core_covered_pre_merge']} of "
        f"{summary['core_total']} core). Without one: "
        f"{', '.join(summary['uncovered_pre_merge']) or 'none'}.\n\n"
        "A proof is a test marked `uc`; the scan does not judge how complete it is. "
        "Frontend Vitest tests are not scanned.\n\n"
    )
    counts = board_io.table(
        ["layer", "test functions", "pre-merge", "post-merge only", "no stage"],
        [
            [name, c["test_functions"], c["pre_merge"], c["post_merge_only"], c["no_stage"]]
            for name, c in layers.items()
        ],
    )
    rows = []
    for uc_id, row in report["use_cases"].items():
        rows.append(
            [
                uc_id,
                row["level"],
                row["domain"],
                *[len(row["tests"][layer]) for layer in PROOF_LAYERS],
                row["strongest_pre_merge"],
                ", ".join(row["post_merge_only_layers"]) or "-",
                row["title"],
            ]
        )
    matrix_table = board_io.table(
        [
            "UC",
            "level",
            "domain",
            *PROOF_LAYERS,
            "strongest pre-merge",
            "post-merge only",
            "title",
        ],
        rows,
    )
    return (
        head
        + render_delta(report, previous, note)
        + "\n## Test functions by layer\n\n"
        + counts
        + "\n## Marked tests per user case\n\n"
        + matrix_table
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=test_inventory.REPO_ROOT)
    board_io.add_report_arguments(parser)
    args = parser.parse_args(argv)
    try:
        report = build_report(
            load_registry(args.root / REGISTRY),
            test_inventory.build_inventory(args.root),
        )
    except InventoryError as error:
        print(f"uc_report: {error}", file=sys.stderr)
        return 1
    previous, note = board_io.load_previous(args.previous, SCHEMA_VERSION)
    board_io.emit(report, render_markdown(report, previous, note), args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
