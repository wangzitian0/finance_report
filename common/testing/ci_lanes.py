#!/usr/bin/env python3
"""Which CI jobs a change needs, and whether their results allow the merge.

The ``changes`` job computes the plan once (:func:`plan_lanes`). Every job ``if``
in ``ci.yml`` and the ``finish`` verdict (:func:`verdict`) read that one list.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from common.testing.change_classifier import ChangeClassification

ALWAYS_REQUIRED: tuple[str, ...] = ("lint",)
LANES: tuple[str, ...] = (
    "schema-migrations",
    "backend",
    "backend-integration",
    "frontend-vitest",
    "tooling",
    "browser-e2e-smoke",
)


def publishes(*, event_name: str, ref: str) -> bool:
    """A ``main`` push or a manual run publishes the :<sha7> images it verified."""
    return (event_name == "push" and ref == "refs/heads/main") or (
        event_name == "workflow_dispatch"
    )


def plan_lanes(
    change: ChangeClassification, *, event_name: str, ref: str
) -> tuple[str, ...]:
    """Return the lanes this run needs.

    A pull request runs the lanes its paths select. Any other event runs every
    test lane once a heavy path changed. A run that publishes images runs the
    image journeys whatever changed: an unverified image is never published.
    """
    full = event_name != "pull_request"
    heavy = change.heavy_required
    backend = heavy and (full or change.backend_required)
    smoke = heavy and (full or change.e2e_smoke_required)
    needed = {
        "schema-migrations": backend,
        "backend": backend,
        "backend-integration": backend,
        "frontend-vitest": heavy and (full or change.vitest_required),
        "tooling": full or change.tooling_required,
        # Builds both images, starts them and runs the journeys against them.
        "browser-e2e-smoke": (
            smoke
            or publishes(event_name=event_name, ref=ref)
            or (heavy and change.image_build_required)
        ),
    }
    return tuple(lane for lane in LANES if needed[lane])


def _planned_lanes(changes: Mapping[str, Any]) -> list[str] | None:
    try:
        planned = json.loads(changes["outputs"]["lanes"])
    except (KeyError, TypeError, ValueError):
        return None
    return planned if isinstance(planned, list) else None


def verdict(needs: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Return why ``finish`` must fail; an empty list allows the merge.

    A planned job must succeed, an unplanned one may be skipped, and a failure
    or cancellation always counts. Anything unreadable fails closed.
    """
    changes = needs.get("changes", {})
    if changes.get("result") != "success":
        return ["changes: change classification failed"]
    planned = _planned_lanes(changes)
    if planned is None:
        return ["changes: no readable lane plan"]

    required = (*ALWAYS_REQUIRED, *planned)
    errors = [
        f"{job}: this run needs it, but finish does not wait for it"
        for job in required
        if job not in needs
    ]
    for job, info in needs.items():
        if job == "changes":
            continue
        result = info.get("result")
        if job not in (*ALWAYS_REQUIRED, *LANES):
            errors.append(f"{job}: unknown to common.testing.ci_lanes.LANES")
        elif job in required and result != "success":
            errors.append(f"{job}: {result}, but this run needs it")
        elif result not in ("success", "skipped"):
            errors.append(f"{job}: {result}")
    return errors


def _write_summary(needs: Mapping[str, Mapping[str, Any]], path: str) -> None:
    planned = _planned_lanes(needs.get("changes", {})) or []
    rows = [
        f"| {job} | {'yes' if job in (*ALWAYS_REQUIRED, *planned) else 'no'} "
        f"| {info.get('result')} |"
        for job, info in needs.items()
        if job != "changes"
    ]
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("## CI Lanes\n\n| Job | Planned | Result |\n|---|---|---|\n")
        fh.write("\n".join(rows) + "\n")


def main() -> int:
    needs = json.loads(os.environ["NEEDS_JSON"])
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        _write_summary(needs, summary)
    for job, info in needs.items():
        print(f"{job}: {info.get('result')}")
    errors = verdict(needs)
    for error in errors:
        print(f"::error::{error}")
    if not errors:
        print("✅ All checks passed!")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
