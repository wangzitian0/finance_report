"""The CI lane plan is the one statement of which jobs a change needs."""

from __future__ import annotations

import ast
import dataclasses
import itertools
import json
import re
from pathlib import Path

import pytest
import yaml

from common.testing import ci_lanes
from common.testing.change_classifier import (
    ChangeClassification,
    classify_changed_paths,
)

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
JOBS = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))["jobs"]

PR = {"event_name": "pull_request", "ref": "refs/pull/1/merge"}
MAIN = {"event_name": "push", "ref": "refs/heads/main"}
DISPATCH = {"event_name": "workflow_dispatch", "ref": "refs/heads/topic"}
FLAGS = (
    "heavy_required",
    "backend_required",
    "vitest_required",
    "tooling_required",
    "frontend_changed",
    "e2e_smoke_required",
    "image_build_required",
)


def _plan(paths: list[str], event: dict[str, str]) -> tuple[str, ...]:
    return ci_lanes.plan_lanes(classify_changed_paths(paths), **event)


def _needs(planned: tuple[str, ...], **results: str) -> dict:
    """The ``needs`` context GitHub hands to ``finish`` when the plan is honoured."""
    needs = {
        lane: {"result": "success" if lane in planned else "skipped", "outputs": {}}
        for lane in ci_lanes.LANES
    }
    needs["lint"] = {"result": "success", "outputs": {}}
    needs["changes"] = {
        "result": "success",
        "outputs": {"lanes": json.dumps(list(planned))},
    }
    for job, result in results.items():
        needs[job.replace("_", "-")] = {"result": result, "outputs": {}}
    return needs


def test_a_planned_job_has_its_prerequisite_jobs_planned() -> None:
    """A planned job whose ``needs`` are skipped is skipped too and fails ``finish``."""
    base = classify_changed_paths(["README.md"])
    for values in itertools.product((False, True), repeat=len(FLAGS)):
        change: ChangeClassification = dataclasses.replace(
            base, **dict(zip(FLAGS, values, strict=True))
        )
        for event in (PR, MAIN, DISPATCH):
            planned = ci_lanes.plan_lanes(change, **event)
            for job in planned:
                missing = set(JOBS[job]["needs"]) - {"changes"} - set(planned)
                assert not missing, f"{job} planned without {missing}: {values} {event}"


def test_every_job_is_gated_by_the_plan_and_judged_by_finish() -> None:
    assert set(JOBS) - {"changes", "lint", "finish"} == set(ci_lanes.LANES)
    for job in ci_lanes.LANES:
        assert JOBS[job]["if"] == (
            f"contains(fromJSON(needs.changes.outputs.lanes || '[]'), '{job}')"
        ), job
    assert "if" not in JOBS["lint"]
    assert set(JOBS["finish"]["needs"]) == set(JOBS) - {"finish"}
    assert JOBS["finish"]["if"] == "${{ always() }}"
    assert JOBS["changes"]["outputs"]["lanes"] == "${{ steps.classify.outputs.lanes }}"
    step = next(
        s for s in JOBS["finish"]["steps"] if s.get("name") == "Check job status"
    )
    assert step["env"]["NEEDS_JSON"] == "${{ toJSON(needs) }}"
    assert step["run"].strip() == "python3 -m common.testing.ci_lanes"
    assert not step.get("continue-on-error")


def test_finish_requires_success_of_planned_jobs_and_no_failure_elsewhere() -> None:
    planned = ("backend", "tooling")
    assert ci_lanes.verdict(_needs(planned)) == []
    assert ci_lanes.verdict(_needs(planned, frontend_vitest="success")) == []
    for job, result in (
        ("backend", "failure"),
        ("backend", "skipped"),
        ("backend", "cancelled"),
        ("tooling", "skipped"),
        ("lint", "skipped"),
        ("frontend_vitest", "failure"),
        ("container_images", "cancelled"),
    ):
        errors = ci_lanes.verdict(_needs(planned, **{job: result}))
        assert len(errors) == 1 and job.replace("_", "-") in errors[0], (job, result)


def test_finish_fails_closed_when_the_plan_cannot_be_trusted() -> None:
    assert ci_lanes.verdict({}) != []
    assert ci_lanes.verdict(_needs((), changes="failure")) != []
    for outputs in ({}, {"lanes": ""}, {"lanes": "not json"}, {"lanes": '"tooling"'}):
        needs = _needs(())
        needs["changes"]["outputs"] = outputs
        assert ci_lanes.verdict(needs) != [], outputs
    assert ci_lanes.verdict(_needs((), surprise="success")) != []
    assert ci_lanes.verdict(_needs(("no-such-lane",))) != []
    without_backend = _needs(("backend",))
    del without_backend["backend"]
    assert ci_lanes.verdict(without_backend) != []
    without_lint = _needs(())
    del without_lint["lint"]
    assert ci_lanes.verdict(without_lint) != []


def test_finish_entrypoint_reads_the_needs_context(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("NEEDS_JSON", json.dumps(_needs(("tooling",))))
    assert ci_lanes.main() == 0
    assert "| tooling | yes | success |" in summary.read_text(encoding="utf-8")
    monkeypatch.setenv(
        "NEEDS_JSON", json.dumps(_needs(("tooling",), tooling="failure"))
    )
    assert ci_lanes.main() == 1
    assert "::error::tooling" in capsys.readouterr().out


def test_a_tooling_only_merge_to_main_can_go_green() -> None:
    """Run 50440863143 (3f9392a) failed only at ``finish``: smoke was required, never built."""
    paths = ["common/testing/test_timing.py", "tests/tooling/test_x.py"]
    planned = _plan(paths, MAIN)
    assert {"frontend-build", "browser-e2e-smoke"} <= set(planned)
    assert ci_lanes.verdict(_needs(planned)) == []
    assert _plan(paths, PR) == ("tooling",)


def test_documentation_changes_still_run_the_tooling_contracts() -> None:
    """``AGENTS.md`` carries the production reservation pin; its own PR must run it."""
    for path in ("AGENTS.md", "README.md", "docs/hooks.py"):
        assert _plan([path], PR) == ("tooling",), path
        assert _plan([path], MAIN) == ("tooling", "container-images"), path


def _backend_test_inputs_outside_the_app() -> set[str]:
    """Repo paths the backend tests import or build a path to, outside ``apps/``."""
    chain = re.compile(r"""['"](?:tests|common|docs)['"](?:\s*/\s*['"][^'"{}]+['"])+""")
    paths: set[str] = set()
    modules: list[str] = []

    def _imports(source: str) -> None:
        for node in ast.walk(ast.parse(source)):
            names = []
            if isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            modules.extend(n for n in names if n.startswith("common.testing"))

    for file in (ROOT / "apps/backend/tests").rglob("*.py"):
        text = file.read_text(encoding="utf-8")
        _imports(text)
        for match in chain.findall(text):
            path = "/".join(re.findall(r"""['"]([^'"]+)['"]""", match))
            if (ROOT / path).exists():
                paths.add(path)

    seen: set[str] = set()
    while modules:
        module = modules.pop()
        if module in seen:
            continue
        seen.add(module)
        base = ROOT / Path(*module.split("."))
        for candidate in (base.with_suffix(".py"), base / "__init__.py"):
            if candidate.is_file():
                paths.add(candidate.relative_to(ROOT).as_posix())
                _imports(candidate.read_text(encoding="utf-8"))
    return paths


def test_files_the_backend_tests_read_require_the_backend_lanes() -> None:
    inputs = _backend_test_inputs_outside_the_app()
    assert {
        "tests/fixtures/readings",
        "tests/e2e/fixtures/vision_hard_gate_statement.csv",
        "common/testing/db_isolation.py",
    } <= inputs, f"the detector lost a known input: {sorted(inputs)}"
    uncovered = sorted(
        path
        for path in inputs
        if "backend"
        not in _plan([path if (ROOT / path).is_file() else f"{path}/probe"], PR)
    )
    assert uncovered == [], f"editing these skips the tests that read them: {uncovered}"


def test_dependency_audit_blocks_dependency_prs_and_runs_daily_off_the_merge_path() -> (
    None
):
    """A newly published advisory must not turn an unrelated ``main`` commit red."""
    audit = next(
        s
        for s in JOBS["lint"]["steps"]
        if s.get("name") == "Audit frontend production dependencies"
    )
    assert audit["if"] == (
        "github.event_name == 'pull_request' "
        "&& needs.changes.outputs.frontend_changed == 'true'"
    )
    daily = yaml.safe_load(
        (WORKFLOWS / "dependency-audit.yml").read_text(encoding="utf-8")
    )
    assert daily[True]["schedule"], "PyYAML reads the `on:` key as True"
    assert any(
        "npm run audit:prod" in str(step.get("run", ""))
        for job in daily["jobs"].values()
        for step in job["steps"]
    )
