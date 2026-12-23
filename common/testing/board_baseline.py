"""Download the test-board artifact of the newest ``main`` run that has one.

Usage::

    python -m common.testing.board_baseline --repo OWNER/NAME --out-dir DIR

Only ``push`` runs of ``ci.yml`` on ``main`` are read, so a pull request (a fork
branch named ``main`` included) can not supply the baseline. Finding none is a
normal answer: nothing is written and the reports then say ``no baseline``. A
failing GitHub call is an error: an unreadable baseline must not look like an
absent one. The line printed names the commit and the age of the baseline; CI
appends it to the job summary, next to the deltas computed against it.
"""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import zipfile
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ARTIFACT = "test-board"
MEMBERS = ("uc_report.json", "false_green.json", "classification_report.json")
WORKFLOW = "ci.yml"
RUNS_SEARCHED = 30

Fetch = Callable[[str], bytes]


def gh_api(path: str) -> bytes:
    return subprocess.run(["gh", "api", path], check=True, capture_output=True).stdout


def find_artifact(fetch: Fetch, repo: str, *, current_run: str = "") -> tuple[int, dict[str, Any]] | None:
    """``(artifact id, the run that made it)`` of the newest earlier main run."""
    runs = json.loads(
        fetch(f"repos/{repo}/actions/workflows/{WORKFLOW}/runs?branch=main&event=push&per_page={RUNS_SEARCHED}")
    )["workflow_runs"]
    for run in runs:
        if str(run["id"]) == current_run:
            continue
        artifacts = json.loads(fetch(f"repos/{repo}/actions/runs/{run['id']}/artifacts?name={ARTIFACT}"))["artifacts"]
        for artifact in artifacts:
            if artifact["name"] == ARTIFACT and not artifact["expired"]:
                return artifact["id"], run
    return None


def age(created_at: str, now: datetime) -> str:
    seconds = (now - datetime.fromisoformat(created_at)).total_seconds()
    if seconds < 86400:
        return f"{seconds / 3600:.0f} hours old"
    return f"{seconds / 86400:.0f} days old"


def extract(archive: bytes, out_dir: Path) -> list[str]:
    """Write the known report files; other members are never written."""
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        present = [name for name in MEMBERS if name in bundle.namelist()]
        if not present:
            raise ValueError(f"the {ARTIFACT} artifact holds none of {MEMBERS}")
        out_dir.mkdir(parents=True, exist_ok=True)
        for name in present:
            (out_dir / name).write_bytes(bundle.read(name))
    return present


def main(argv: Sequence[str] | None = None, fetch: Fetch = gh_api, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--current-run", default="")
    args = parser.parse_args(argv)
    found = find_artifact(fetch, args.repo, current_run=args.current_run)
    if found is None:
        print(f"no baseline: none of the last {RUNS_SEARCHED} push runs of main has a {ARTIFACT} artifact")
        return 0
    artifact_id, run = found
    archive = fetch(f"repos/{args.repo}/actions/artifacts/{artifact_id}/zip")
    names = extract(archive, args.out_dir)
    print(
        f"Test board baseline: main at {run['head_sha'][:8]}, {age(run['created_at'], now or datetime.now(UTC))} "
        f"(run {run['id']} of {run['created_at']}; {', '.join(names)})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
