#!/usr/bin/env python3
"""Classify changed paths for CI job selection."""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from common.testing.ci_lanes import plan_lanes, publishes
from common.testing.matrix import (
    CI_DEFINITION_PATHS as CI_DEFINITION_PATHS,
    classify_ci_path,
)
from common.testing.preflight import API_TYPES_INPUT_GLOBS

IMAGE_BUILD_EXACT = frozenset(
    {
        "apps/backend/.dockerignore",
        "apps/backend/Dockerfile",
        "apps/backend/alembic.ini",
        "apps/backend/pyproject.toml",
        "apps/backend/uv.lock",
        "apps/frontend/.dockerignore",
        "apps/frontend/Dockerfile",
        "apps/frontend/next.config.mjs",
        "apps/frontend/package-lock.json",
        "apps/frontend/package.json",
        "apps/frontend/postcss.config.mjs",
        "apps/frontend/tailwind.config.ts",
        "apps/frontend/tsconfig.json",
    }
)
IMAGE_BUILD_PREFIXES = (
    "apps/backend/scripts/",
    "apps/backend/src/",
    "apps/frontend/src/",
)


@dataclass(frozen=True)
class ChangeClassification:
    files: tuple[str, ...]
    heavy_files: tuple[str, ...]
    heavy_required: bool
    reason: str
    image_build_files: tuple[str, ...]
    image_build_required: bool
    frontend_changed: bool
    vitest_required: bool
    backend_required: bool
    tooling_required: bool
    openapi_inputs_changed: bool
    e2e_smoke_required: bool


def normalize_path(path: str) -> str:
    return path.strip().replace("\\", "/")


def is_image_build_relevant(path: str) -> bool:
    normalized = normalize_path(path)
    return normalized in IMAGE_BUILD_EXACT or normalized.startswith(
        IMAGE_BUILD_PREFIXES
    )


def is_openapi_input(path: str) -> bool:
    normalized = normalize_path(path)
    return any(fnmatch.fnmatch(normalized, glob) for glob in API_TYPES_INPUT_GLOBS)


def classify_changed_paths(paths: Iterable[str]) -> ChangeClassification:
    files = tuple(path for raw in paths if (path := normalize_path(raw)))
    if not files:
        return ChangeClassification(
            files=(),
            heavy_files=(),
            heavy_required=True,
            reason="no-changed-files-detected",
            image_build_files=(),
            image_build_required=True,
            frontend_changed=True,
            vitest_required=True,
            backend_required=True,
            tooling_required=True,
            openapi_inputs_changed=True,
            e2e_smoke_required=True,
        )

    per_file = [classify_ci_path(path) for path in files]
    heavy_files = tuple(
        path
        for path, lanes in zip(files, per_file, strict=True)
        if lanes.heavy_required
    )
    image_build_files = tuple(path for path in files if is_image_build_relevant(path))
    reason = (
        "runtime-or-ci-paths-changed"
        if heavy_files
        else "lightweight-docs-or-docs-workflow-only"
    )
    return ChangeClassification(
        files=files,
        heavy_files=heavy_files,
        heavy_required=bool(heavy_files),
        reason=reason,
        image_build_files=image_build_files,
        image_build_required=bool(image_build_files),
        frontend_changed=any(lanes.frontend_changed for lanes in per_file),
        vitest_required=any(lanes.vitest_required for lanes in per_file),
        backend_required=any(lanes.backend_required for lanes in per_file),
        tooling_required=any(lanes.tooling_required for lanes in per_file),
        openapi_inputs_changed=any(is_openapi_input(path) for path in files),
        e2e_smoke_required=any(
            lanes.backend_required or lanes.frontend_changed or lanes.e2e_smoke_required
            for lanes in per_file
        ),
    )


def write_github_outputs(
    classification: ChangeClassification,
    output_path: Path,
    *,
    event_name: str = "",
    ref: str = "",
) -> None:
    lanes = plan_lanes(classification, event_name=event_name, ref=ref)
    pairs = [
        ("lanes", json.dumps(lanes)),
        ("publish_images", str(publishes(event_name=event_name, ref=ref)).lower()),
        ("heavy_required", str(classification.heavy_required).lower()),
        ("image_build_required", str(classification.image_build_required).lower()),
        ("reason", classification.reason),
        ("frontend_changed", str(classification.frontend_changed).lower()),
        ("vitest_required", str(classification.vitest_required).lower()),
        ("backend_required", str(classification.backend_required).lower()),
        ("tooling_required", str(classification.tooling_required).lower()),
        (
            "openapi_inputs_changed",
            str(classification.openapi_inputs_changed).lower(),
        ),
        ("e2e_smoke_required", str(classification.e2e_smoke_required).lower()),
    ]
    with output_path.open("a", encoding="utf-8") as fh:
        fh.writelines(f"{k}={v}\n" for k, v in pairs)


def write_github_summary(
    classification: ChangeClassification,
    summary_path: Path,
    *,
    event_name: str = "",
    ref: str = "",
) -> None:
    lanes = plan_lanes(classification, event_name=event_name, ref=ref)
    with summary_path.open("a", encoding="utf-8") as fh:
        fh.write(
            "## Change Classification\n\n"
            f"- Planned lanes: `{', '.join(lanes) or 'none'}`\n"
            f"- Heavy CI required: `{str(classification.heavy_required).lower()}`\n"
            f"- Reason: `{classification.reason}`\n"
            f"- Image build required: `{str(classification.image_build_required).lower()}`\n"
            f"- Frontend changed: `{str(classification.frontend_changed).lower()}`\n"
            f"- Vitest required: `{str(classification.vitest_required).lower()}`\n"
            f"- Backend required: `{str(classification.backend_required).lower()}`\n"
            f"- Tooling required: `{str(classification.tooling_required).lower()}`\n"
            f"- OpenAPI inputs changed: `{str(classification.openapi_inputs_changed).lower()}`\n"
            f"- E2E smoke required: `{str(classification.e2e_smoke_required).lower()}`\n"
            f"- Changed files: `{len(classification.files)}`\n"
        )
        if classification.heavy_files:
            fh.write("\nHeavy-triggering files:\n\n")
            for path in classification.heavy_files[:50]:
                fh.write(f"- `{path}`\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--changed-files", type=Path, required=True)
    parser.add_argument("--github-output", type=Path)
    parser.add_argument("--github-summary", type=Path)
    parser.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--ref", default=os.environ.get("GITHUB_REF", ""))
    args = parser.parse_args(argv)

    classification = classify_changed_paths(
        args.changed_files.read_text(encoding="utf-8").splitlines()
    )
    event = {"event_name": args.event_name, "ref": args.ref}
    if args.github_output:
        write_github_outputs(classification, args.github_output, **event)
    if args.github_summary:
        write_github_summary(classification, args.github_summary, **event)

    for line in (
        f"heavy_required={str(classification.heavy_required).lower()}",
        f"reason={classification.reason}",
        f"image_build_required={str(classification.image_build_required).lower()}",
        f"frontend_changed={str(classification.frontend_changed).lower()}",
        f"vitest_required={str(classification.vitest_required).lower()}",
        f"backend_required={str(classification.backend_required).lower()}",
        f"tooling_required={str(classification.tooling_required).lower()}",
        f"openapi_inputs_changed={str(classification.openapi_inputs_changed).lower()}",
        f"e2e_smoke_required={str(classification.e2e_smoke_required).lower()}",
        f"changed_files={len(classification.files)}",
    ):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
