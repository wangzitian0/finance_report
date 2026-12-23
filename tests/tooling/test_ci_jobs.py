"""Every CI run runs every check job, and ``finish`` requires each of them."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
WORKFLOW = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
JOBS = WORKFLOW["jobs"]

CHECK_JOBS = (
    "backend",
    "backend-integration",
    "browser-e2e-smoke",
    "frontend-vitest",
    "lint",
    "schema-migrations",
    "tooling",
)
# ``publish-images`` runs after the verdict, so ``finish`` cannot wait for it.
# ``image-cache`` only warms the build cache: it says nothing about the commit.
AFTER_OR_APART = {"publish-images", "image-cache"}


def _verdict_step() -> dict:
    [step] = [s for s in JOBS["finish"]["steps"] if s.get("name") == "Check job status"]
    return step


def _verdict(needs_json: str, tmp_path: Path) -> int:
    step = _verdict_step()
    return subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=tmp_path,
        env={
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "NEEDS_JSON": needs_json,
            "REQUIRED_JOBS": step["env"]["REQUIRED_JOBS"],
        },
        capture_output=True,
        text=True,
    ).returncode


def _needs(**results: str) -> str:
    needs = {job: {"result": "success", "outputs": {}} for job in CHECK_JOBS}
    for job, result in results.items():
        needs[job.replace("_", "-")] = {"result": result, "outputs": {}}
    return json.dumps(needs)


def test_no_path_or_job_condition_picks_the_check_jobs() -> None:
    """``AGENTS.md`` carries the production reservation pin; its own PR must run it."""
    triggers = WORKFLOW[True]  # PyYAML reads the `on:` key as True
    assert triggers["pull_request"] == {"branches": ["main"]}
    assert triggers["push"] == {"branches": ["main"]}
    assert set(JOBS) == {*CHECK_JOBS, "finish", *AFTER_OR_APART}
    for job in CHECK_JOBS:
        assert "if" not in JOBS[job] and "needs" not in JOBS[job], job
        assert not JOBS[job].get("continue-on-error"), job


def test_finish_waits_for_every_check_job_and_always_judges() -> None:
    assert set(JOBS["finish"]["needs"]) == set(CHECK_JOBS)
    assert JOBS["finish"]["if"] == "${{ always() }}"
    step = _verdict_step()
    assert step["if"] == "${{ always() }}"
    assert step["env"]["NEEDS_JSON"] == "${{ toJSON(needs) }}"
    assert sorted(step["env"]["REQUIRED_JOBS"].split()) == sorted(CHECK_JOBS)
    assert not step.get("continue-on-error")


def test_finish_requires_success_of_every_check_job(tmp_path: Path) -> None:
    assert _verdict(_needs(), tmp_path) == 0
    for job in CHECK_JOBS:
        for result in ("failure", "cancelled", "skipped"):
            key = job.replace("-", "_")
            assert _verdict(_needs(**{key: result}), tmp_path) != 0, (job, result)


def test_finish_fails_closed_when_the_needs_context_is_not_the_job_set(
    tmp_path: Path,
) -> None:
    for job in CHECK_JOBS:
        needs = json.loads(_needs())
        del needs[job]
        assert _verdict(json.dumps(needs), tmp_path) != 0, job
    for needs_json in ("", "{}", "not json", "null", _needs(surprise="success")):
        assert _verdict(needs_json, tmp_path) != 0, needs_json


def test_dependency_audit_blocks_dependency_prs_and_runs_daily_off_the_merge_path() -> (
    None
):
    """A newly published advisory must not turn an unrelated ``main`` commit red."""
    audit = next(
        s
        for s in JOBS["lint"]["steps"]
        if s.get("name") == "Audit frontend production dependencies"
    )
    assert audit["if"] == "github.event_name == 'pull_request'"
    assert "no frontend dependency files changed" in audit["run"]
    daily = yaml.safe_load(
        (WORKFLOWS / "dependency-audit.yml").read_text(encoding="utf-8")
    )
    assert daily[True]["schedule"], "PyYAML reads the `on:` key as True"
    assert any(
        "npm run audit:prod" in str(step.get("run", ""))
        for job in daily["jobs"].values()
        for step in job["steps"]
    )
