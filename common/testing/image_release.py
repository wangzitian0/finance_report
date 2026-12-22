#!/usr/bin/env python3
"""Publish the container images a CI run verified, and report what it did (#3479).

``verify`` records the images the journeys ran against, ``publish`` pushes
exactly those images, and ``report`` writes the one summary of the run.
The script runs by path on the standard library alone.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from pathlib import Path

Runner = Callable[..., subprocess.CompletedProcess]


class ReleaseError(Exception):
    """The run must fail: the reason is the message."""


def _output(run: Runner, argv: list[str]) -> str:
    """Return the stripped stdout of ``argv``, or an empty string when it fails."""
    result = run(argv, capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else ""


def _image_id(run: Runner, ref: str) -> str:
    return _output(run, ["docker", "image", "inspect", "--format", "{{.Id}}", ref])


def _registry_digest(run: Runner, ref: str) -> str:
    """The digest the registry holds for ``ref``, or ``""`` when it has no such tag.

    Any other failure stops the run: a tag that could not be read is not absent.
    """
    result = run(
        [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            ref,
            "--format",
            "{{.Manifest.Digest}}",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return result.stdout.strip()
    error = result.stderr.strip()
    if "not found" in error.lower() or "manifest unknown" in error.lower():
        return ""
    raise ReleaseError(f"could not read {ref} in the registry: {error}")


def _read(path: Path) -> dict | None:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def count_tests(junit: Path) -> dict[str, int]:
    """Count the test cases of a JUnit report by outcome."""
    if not junit.is_file():
        raise ReleaseError(f"no JUnit report at {junit}")
    counts = {"passed": 0, "failed": 0, "skipped": 0}
    for case in ET.parse(junit).getroot().iter("testcase"):
        if case.find("failure") is not None or case.find("error") is not None:
            counts["failed"] += 1
        elif case.find("skipped") is not None:
            counts["skipped"] += 1
        else:
            counts["passed"] += 1
    return counts


def verify(
    *, junit: Path, sha: str, refs: Sequence[str], out: Path, run: Runner
) -> None:
    tests = count_tests(junit)
    if tests["failed"] or not tests["passed"]:
        raise ReleaseError(
            f"not verified: {tests['passed']} passed, {tests['failed']} failed"
        )
    images = {}
    for ref in refs:
        if not (image_id := _image_id(run, ref)):
            raise ReleaseError(f"no local image {ref}")
        images[ref] = image_id
    _write(out, {"sha": sha, "tests": tests, "images": images})
    # The job output: publish trusts it, not the artifacts.
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as fh:
            fh.write(f"image_ids={json.dumps(images, separators=(',', ':'))}\n")


def _expected_ids(text: str) -> dict[str, str]:
    try:
        ids = json.loads(text)
    except json.JSONDecodeError:
        ids = None
    if not isinstance(ids, dict) or not ids:
        raise ReleaseError("the journey job named no image IDs")
    return ids


def publish(*, verification: Path, expected_ids: str, out: Path, run: Runner) -> None:
    """Push the verified images. A ``:<sha7>`` tag is written once.

    ``expected_ids`` is the output of the journey job. The record and the images come
    from artifacts, which any job of the run can overwrite; a job output cannot be.
    """
    expected = _expected_ids(expected_ids)
    record = _read(verification)
    if record is None or not record.get("tests", {}).get("passed"):
        raise ReleaseError(f"no verification at {verification}")
    if record.get("images") != expected:
        raise ReleaseError(f"{verification} is not the record of the journey job")
    # Every image is checked before the first push.
    for ref, verified_id in expected.items():
        if _image_id(run, ref) != verified_id:
            raise ReleaseError(f"{ref} is not the verified image")
    images: list[dict[str, str]] = []
    for ref in expected:
        if digest := _registry_digest(run, ref):
            images.append({"ref": ref, "state": "already-present", "digest": digest})
        else:
            if run(["docker", "push", ref]).returncode != 0:
                raise ReleaseError(f"push of {ref} failed")
            if not (digest := _registry_digest(run, ref)):
                raise ReleaseError(f"{ref} has no digest after the push")
            images.append({"ref": ref, "state": "published", "digest": digest})
        _write(out, {"images": images})


def render_report(
    *, sha: str, verification: dict | None, publication: dict | None, reason: str
) -> str:
    lines = [f"## Image report `{sha[:7]}`", ""]
    if verification is None:
        lines.append(
            "Not verified: the images of this run have no passing journey record."
        )
    else:
        tests = verification["tests"]
        lines.append(
            f"Verified: {tests['passed']} journeys passed, {tests['skipped']} skipped "
            "(images built from this commit, started with docker-compose.yml, model stubbed)."
        )
        lines.extend(
            f"- built `{ref}` = `{image_id}`"
            for ref, image_id in verification["images"].items()
        )
    lines.append("")
    if publication is None:
        lines.append(f"Published: none ({reason or 'CI did not pass'}).")
    else:
        lines.append("Published:")
        for image in publication["images"]:
            note = (
                ""
                if image["state"] == "published"
                else " (tag already present, not overwritten; this run did not push it)"
            )
            lines.append(f"- `{image['ref']}` `{image['digest']}`{note}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None, *, run: Runner = subprocess.run) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    verify_args = commands.add_parser(
        "verify", help="record the images the journeys passed against"
    )
    verify_args.add_argument("--junit", type=Path, required=True)
    verify_args.add_argument("--sha", required=True)
    verify_args.add_argument("--image", action="append", required=True)
    verify_args.add_argument("--out", type=Path, required=True)
    publish_args = commands.add_parser("publish", help="push the verified images")
    publish_args.add_argument("--verification", type=Path, required=True)
    publish_args.add_argument("--expected-ids", required=True)
    publish_args.add_argument("--out", type=Path, required=True)
    report_args = commands.add_parser("report", help="write the summary of the run")
    report_args.add_argument("--sha", required=True)
    report_args.add_argument("--verification", type=Path, required=True)
    report_args.add_argument("--publication", type=Path, required=True)
    report_args.add_argument("--unpublished-reason", default="")
    report_args.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        if args.command == "verify":
            verify(
                junit=args.junit, sha=args.sha, refs=args.image, out=args.out, run=run
            )
        elif args.command == "publish":
            publish(
                verification=args.verification,
                expected_ids=args.expected_ids,
                out=args.out,
                run=run,
            )
        else:
            text = render_report(
                sha=args.sha,
                verification=_read(args.verification),
                publication=_read(args.publication),
                reason=args.unpublished_reason,
            )
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
            if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
                with open(summary, "a", encoding="utf-8") as fh:
                    fh.write(text)
            print(text)
    except (ReleaseError, ET.ParseError) as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
