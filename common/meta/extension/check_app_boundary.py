"""Gate: enforce zero cross-boundary and L4 deep-import edges (#app-boundary).

Fails unconditionally when any cross-boundary edge exists between ``apps/backend/src``
and a carved package, or when any L4 delivery/composition module deep-imports a carved
package internal instead of its published root.

stdlib + the pure ``app_boundary`` module only, so it runs in the lint env.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from common.meta.base.gate_cli import run_cli_command
from common.meta.extension.app_boundary import (
    BASELINE_L3_PEER_INTERNAL_IMPORTS,
    BASELINE_L4_INLINE_SQL_IMPORTS,
    BASELINE_PRIVATE_ROOT_EXPORTS,
    discover_and_compute_edges,
    discover_l3_peer_internal_imports,
    discover_l4_deep_import_edges,
    discover_l4_inline_sql_imports,
    discover_private_root_exports,
    shrink_only_violations,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    return parser.parse_args(argv)


def _main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    repo_root = args.repo_root.resolve()
    current = sorted(set(discover_and_compute_edges(repo_root)))
    l4_current = sorted(set(discover_l4_deep_import_edges(repo_root)))
    ddd_violations = [
        *shrink_only_violations(
            "private-root-export",
            discover_private_root_exports(repo_root),
            BASELINE_PRIVATE_ROOT_EXPORTS,
        ),
        *shrink_only_violations(
            "l3-peer-internal-import",
            discover_l3_peer_internal_imports(repo_root),
            BASELINE_L3_PEER_INTERNAL_IMPORTS,
        ),
        *shrink_only_violations(
            "l4-inline-sql",
            discover_l4_inline_sql_imports(repo_root),
            BASELINE_L4_INLINE_SQL_IMPORTS,
        ),
    ]

    for edge in current:
        print(
            f"::error title=App-boundary edge detected::{edge} — route through the "
            "owning package interface or move the code into the package.",
            file=sys.stderr,
        )
    for edge in l4_current:
        print(
            f"::error title=L4 deep import detected::{edge} — import from the "
            "carved package root instead of internals.",
            file=sys.stderr,
        )
    for msg in ddd_violations:
        print(
            f"::error title=DDD boundary violation::{msg} — enforce published roots "
            "and domain query ownership (common/meta/readme.md).",
            file=sys.stderr,
        )
    if current or l4_current or ddd_violations:
        print(
            f"[APP-BOUNDARY] FAILED: {len(current)} cross-boundary edge(s), "
            f"{len(l4_current)} L4 deep import(s), {len(ddd_violations)} DDD violation(s).",
            file=sys.stderr,
        )
        return 1

    print(
        "[APP-BOUNDARY] PASSED: 0 cross-boundary edges, 0 L4 deep imports, "
        "all shrink-only DDD baselines match."
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli_command(_main, argv)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
