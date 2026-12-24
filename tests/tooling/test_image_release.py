"""The release chain of the container images (#3479).

A commit's images are built from ``docker-compose.yml``, started, checked by the
end-to-end journeys, and only then published as ``:<sha7>``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from common.testing import image_release
import sys  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW = ROOT / ".github/workflows/ci.yml"
JOBS = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
STACK = ROOT / "common" / "testing" / "image_stack.sh"
BACKEND = "ghcr.io/o/finance_report-backend:abc1234"
FRONTEND = "ghcr.io/o/finance_report-frontend:abc1234"
IMAGE_JOB, PUBLISH_JOB = "browser-e2e-smoke", "publish-images"
# A main push or a manual run; a pull request never publishes.
PUBLISHES = "github.event_name != 'pull_request'"


# --- the stack script -------------------------------------------------------

_FAKE_DOCKER = """#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_LOG"
case "$*" in
  "buildx bake"*) exit "${FAKE_BAKE_RC:-0}" ;;
  *"up -d --wait postgres minio"*) exit "${FAKE_INFRA_RC:-0}" ;;
  *"run --rm --no-deps minio-init"*) exit "${FAKE_BUCKET_RC:-0}" ;;
  *"up -d --no-build"*) exit "${FAKE_UP_RC:-0}" ;;
esac
exit 0
"""


def _fake_bin(directory: Path, name: str, text: str) -> None:
    path = directory / name
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _stack(
    tmp_path: Path, *commands: str, **env: str
) -> tuple[subprocess.CompletedProcess, str]:
    """Run ``image_stack.sh`` commands in order with fake ``docker`` and ``curl``."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    _fake_bin(bin_dir, "docker", _FAKE_DOCKER)
    _fake_bin(bin_dir, "curl", '#!/usr/bin/env bash\nexit "${FAKE_CURL_RC:-0}"\n')
    log = tmp_path / "docker.log"
    log.touch()
    full_env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_LOG": str(log),
        "RUNNER_TEMP": str(tmp_path),
        "REGISTRY": "ghcr.io",
        "IMAGE_PREFIX": "o/finance_report",
        "STACK_WAIT_SECONDS": "3",
        "PYTHON": "true",  # stands in for the host reverse proxy
        **env,
    }
    result = None
    for command in commands:
        result = subprocess.run(
            ["bash", str(STACK), command],
            cwd=ROOT,
            env=full_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            break
    assert result is not None
    return result, log.read_text(encoding="utf-8")


def test_the_stack_starts_the_images_it_just_built(tmp_path: Path) -> None:
    result, log = _stack(tmp_path, "start", "up")
    assert result.returncode == 0, result.stdout + result.stderr
    bake = next(line for line in log.splitlines() if "buildx bake" in line)
    assert "-f docker-compose.yml" in bake and "--load" in bake
    assert bake.endswith("backend frontend"), bake
    assert "--push" not in log and "docker push" not in log
    up = next(line for line in log.splitlines() if "up -d --no-build" in line)
    assert "--pull never" in up and up.endswith("backend frontend stub-llm"), up
    assert "-f docker-compose.yml -f docker-compose.e2e.yml" in up


@pytest.mark.parametrize(
    "failure",
    [
        {"FAKE_BAKE_RC": "1"},
        {"FAKE_INFRA_RC": "1"},
        {"FAKE_BUCKET_RC": "1"},
        {"FAKE_UP_RC": "1"},
        {"FAKE_CURL_RC": "22"},
    ],
    ids=["build", "postgres-minio", "bucket", "app-start", "health"],
)
def test_a_stack_that_cannot_start_fails(
    tmp_path: Path, failure: dict[str, str]
) -> None:
    result, log = _stack(tmp_path, "start", "up", **failure)
    assert result.returncode != 0, result.stdout + result.stderr
    if "FAKE_BAKE_RC" in failure:
        assert "up -d --no-build" not in log


def test_a_stack_that_was_never_started_fails(tmp_path: Path) -> None:
    result, log = _stack(tmp_path, "up")
    assert result.returncode != 0
    assert "up -d --no-build" not in log


@pytest.mark.parametrize("read", ["false", "true"])
def test_the_journey_build_reads_the_registry_cache_and_never_writes_it(
    tmp_path: Path, read: str
) -> None:
    result, log = _stack(tmp_path, "start", "up", CACHE_READ=read, CACHE_WRITE="true")
    assert result.returncode == 0, result.stdout + result.stderr
    bake = next(line for line in log.splitlines() if "buildx bake" in line)
    for component in ("backend", "frontend"):
        ref = f"type=registry,ref=ghcr.io/o/finance_report-{component}:buildcache"
        assert (f"{component}.cache-from={ref}" in bake) is (read == "true")
        assert f"{component}.cache-to" not in bake


def test_the_cache_command_writes_the_registry_cache_and_keeps_no_image(
    tmp_path: Path,
) -> None:
    result, log = _stack(tmp_path, "cache")
    assert result.returncode == 0, result.stdout + result.stderr
    (bake,) = [line for line in log.splitlines() if "buildx bake" in line]
    assert "--load" not in bake and "*.output=type=cacheonly" in bake
    for component in ("backend", "frontend"):
        ref = f"type=registry,ref=ghcr.io/o/finance_report-{component}:buildcache"
        assert f"{component}.cache-from={ref}" in bake
        assert f"{component}.cache-to={ref},mode=max" in bake
    failed, _ = _stack(tmp_path, "cache", FAKE_BAKE_RC="1")
    assert failed.returncode != 0


# --- the compose override ---------------------------------------------------


class _ComposeLoader(yaml.SafeLoader):
    """Reads the ``!reset`` tag of a compose override as ``None``."""


_ComposeLoader.add_constructor("!reset", lambda loader, node: None)


def test_the_stack_under_test_calls_a_stub_and_no_real_model() -> None:
    services = yaml.load(
        (ROOT / "docker-compose.e2e.yml").read_text(encoding="utf-8"),
        Loader=_ComposeLoader,
    )["services"]
    env = services["backend"]["environment"]
    assert env["LLM_BASE_URL"] == "http://stub-llm:18080/v1"
    assert (
        env["LLM_API_KEY"] == "stub-key"
    )  # a literal: a key of the runner never leaks in
    assert env["MARKET_DATA_LAZY_FETCH_ENABLED"] == "false"
    stub = services["stub-llm"]
    assert "./tests/e2e/_stub_llm.py:/stub/_stub_llm.py:ro" in stub["volumes"]
    assert "/stub/_stub_llm.py" in stub["entrypoint"]
    # The image's own commit SHA must answer /health, not one the job injects.
    for service in ("backend", "frontend"):
        assert services[service]["environment"]["GIT_COMMIT_SHA"] is None


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not installed")
def test_compose_accepts_the_merged_stack() -> None:
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            "docker-compose.yml",
            "-f",
            "docker-compose.e2e.yml",
            "--profile",
            "infra",
            "--profile",
            "app",
            "config",
            "--format",
            "json",
        ],
        cwd=ROOT,
        env={
            "PATH": os.environ["PATH"],
            "HOME": os.environ.get("HOME", "/tmp"),
            "SERVICE_VERSION": "abc1234",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    assert "GIT_COMMIT_SHA" not in services["backend"]["environment"]
    assert services["stub-llm"]["image"] == services["backend"]["image"]


# --- what was verified ------------------------------------------------------


def _junit(path: Path, *cases: str) -> Path:
    body = "".join(
        f'<testcase classname="t" name="t{i}">{"" if case == "pass" else f"<{case}/>"}</testcase>'
        for i, case in enumerate(cases)
    )
    path.write_text(
        f"<testsuites><testsuite>{body}</testsuite></testsuites>", encoding="utf-8"
    )
    return path


class _Registry:
    """A fake ``docker`` for :func:`image_release.main`: local images and published tags."""

    def __init__(
        self,
        *,
        published: dict[str, str] | None = None,
        local: dict[str, str] | None = None,
    ):
        self.local = (
            local if local is not None else {BACKEND: "sha256:b", FRONTEND: "sha256:f"}
        )
        self.published = dict(published or {})
        self.pushed: list[str] = []

    def __call__(
        self, argv: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess:
        if argv[:3] == ["docker", "image", "inspect"]:
            found = self.local.get(argv[-1])
            return subprocess.CompletedProcess(
                argv, 0 if found else 1, f"{found or ''}\n", ""
            )
        if argv[:4] == ["docker", "buildx", "imagetools", "inspect"]:
            found = self.published.get(argv[4])
            return subprocess.CompletedProcess(
                argv, 0 if found else 1, f"{found or ''}\n", "not found"
            )
        if argv[:2] == ["docker", "push"]:
            self.pushed.append(argv[2])
            self.published[argv[2]] = f"sha256:pushed-{len(self.pushed)}"
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected command: {argv}")


def _verify(tmp_path: Path, registry: _Registry, *cases: str) -> tuple[int, Path]:
    out = tmp_path / "verification.json"
    code = image_release.main(
        [
            "verify",
            "--junit",
            str(_junit(tmp_path / "junit.xml", *cases)),
            "--sha",
            "abc1234def",
            "--image",
            BACKEND,
            "--image",
            FRONTEND,
            "--out",
            str(out),
        ],
        run=registry,
    )
    return code, out


@pytest.mark.parametrize(
    "cases",
    [(), ("skipped", "skipped"), ("pass", "failure"), ("pass", "error")],
    ids=["zero-tests", "all-skipped", "failure", "error"],
)
def test_a_run_that_proves_nothing_records_no_verification(
    tmp_path: Path, cases: tuple[str, ...]
) -> None:
    code, out = _verify(tmp_path, _Registry(), *cases)
    assert code != 0 and not out.exists()


def test_a_missing_junit_report_or_image_records_no_verification(
    tmp_path: Path,
) -> None:
    code = image_release.main(
        [
            "verify",
            "--junit",
            str(tmp_path / "none.xml"),
            "--sha",
            "a",
            "--image",
            BACKEND,
            "--out",
            "x",
        ],
        run=_Registry(),
    )
    assert code != 0
    code, out = _verify(tmp_path, _Registry(local={BACKEND: "sha256:b"}), "pass")
    assert code != 0 and not out.exists()


TESTED = {BACKEND: "sha256:b", FRONTEND: "sha256:f"}


def _publish(
    tmp_path: Path,
    registry: _Registry,
    verification: Path,
    expected: dict[str, str] | str = TESTED,
) -> tuple[int, Path]:
    out = tmp_path / "publication.json"
    ids = expected if isinstance(expected, str) else json.dumps(expected)
    code = image_release.main(
        [
            "publish",
            "--verification",
            str(verification),
            "--expected-ids",
            ids,
            "--out",
            str(out),
        ],
        run=registry,
    )
    return code, out


def test_publishing_pushes_the_verified_images(tmp_path: Path) -> None:
    registry = _Registry()
    _, verification = _verify(tmp_path, registry, "pass", "pass")
    code, out = _publish(tmp_path, registry, verification)
    assert code == 0
    assert registry.pushed == [BACKEND, FRONTEND]
    images = json.loads(out.read_text(encoding="utf-8"))["images"]
    assert [(i["ref"], i["state"], i["digest"]) for i in images] == [
        (BACKEND, "published", "sha256:pushed-1"),
        (FRONTEND, "published", "sha256:pushed-2"),
    ]


def test_publishing_never_overwrites_a_commit_tag(tmp_path: Path) -> None:
    registry = _Registry(published={BACKEND: "sha256:old"})
    _, verification = _verify(tmp_path, registry, "pass")
    code, out = _publish(tmp_path, registry, verification)
    assert code == 0 and registry.pushed == [FRONTEND]
    first = json.loads(out.read_text(encoding="utf-8"))["images"][0]
    assert (first["state"], first["digest"]) == ("already-present", "sha256:old")


def test_a_registry_that_does_not_answer_is_not_an_absent_tag(
    tmp_path: Path,
) -> None:
    class _Down(_Registry):
        def __call__(self, argv, **kwargs):
            if argv[:4] == ["docker", "buildx", "imagetools", "inspect"]:
                return subprocess.CompletedProcess(argv, 1, "", "503 Unavailable")
            return super().__call__(argv, **kwargs)

    registry = _Down(published={BACKEND: "sha256:old"})
    _, verification = _verify(tmp_path, registry, "pass")
    code, _ = _publish(tmp_path, registry, verification)
    assert code != 0 and registry.pushed == []


def test_an_image_other_than_the_verified_one_is_not_published(tmp_path: Path) -> None:
    registry = _Registry()
    _, verification = _verify(tmp_path, registry, "pass")
    registry.local[FRONTEND] = "sha256:rebuilt"
    code, _ = _publish(tmp_path, registry, verification)
    assert code != 0 and registry.pushed == []


def test_a_swapped_artifact_is_not_published(tmp_path: Path) -> None:
    """Any job of a run can overwrite its artifacts; only the journey job sets its
    outputs. A record and images that agree with each other are not enough."""
    registry = _Registry(local={BACKEND: "sha256:evil", FRONTEND: "sha256:f"})
    _, verification = _verify(tmp_path, registry, "pass")
    code, _ = _publish(tmp_path, registry, verification)
    assert code != 0 and registry.pushed == []


@pytest.mark.parametrize("expected", ["", "{}", "not json", "[1]"])
def test_nothing_is_published_without_the_ids_of_the_journey_job(
    tmp_path: Path, expected: str
) -> None:
    registry = _Registry()
    _, verification = _verify(tmp_path, registry, "pass")
    code, _ = _publish(tmp_path, registry, verification, expected)
    assert code != 0 and registry.pushed == []


def test_the_verification_hands_the_image_ids_to_the_job_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    code, _ = _verify(tmp_path, _Registry(), "pass")
    assert code == 0
    name, value = outputs.read_text(encoding="utf-8").strip().split("=", 1)
    assert name == "image_ids" and json.loads(value) == TESTED


def test_nothing_is_published_without_a_verification(tmp_path: Path) -> None:
    registry = _Registry()
    code, _ = _publish(tmp_path, registry, tmp_path / "absent.json")
    assert code != 0 and registry.pushed == []


def _report(tmp_path: Path, *extra: str) -> str:
    out = tmp_path / "report.md"
    code = image_release.main(
        [
            "report",
            "--sha",
            "abc1234def",
            "--verification",
            str(tmp_path / "verification.json"),
            "--publication",
            str(tmp_path / "publication.json"),
            "--out",
            str(out),
            *extra,
        ]
    )
    assert code == 0
    return out.read_text(encoding="utf-8")


def test_the_report_names_what_was_verified_and_what_was_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    nothing = _report(tmp_path)
    assert "Not verified" in nothing and "Published: none" in nothing

    registry = _Registry()
    _, verification = _verify(tmp_path, registry, "pass", "pass", "skipped")
    unpublished = _report(tmp_path, "--unpublished-reason", "pull request")
    assert "2 journeys passed, 1 skipped" in unpublished
    assert "Published: none (pull request)" in unpublished

    _publish(tmp_path, registry, verification)
    published = _report(tmp_path)
    for text in (BACKEND, FRONTEND, "sha256:pushed-1", "sha256:pushed-2"):
        assert text in published
    assert published in summary.read_text(encoding="utf-8")


def test_the_publish_script_runs_on_the_standard_library_alone(tmp_path: Path) -> None:
    script = tmp_path / "image_release.py"
    shutil.copy(ROOT / "common" / "testing" / "image_release.py", script)
    result = subprocess.run(
        [sys.executable, "-I", "-S", str(script), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


# --- the workflow -----------------------------------------------------------


def _runs(job: str) -> list[str]:
    return [str(step.get("run", "")) for step in JOBS[job]["steps"]]


def _step(job: str, needle: str) -> dict:
    found = [s for s in JOBS[job]["steps"] if needle in str(s.get("run", ""))]
    assert len(found) == 1, f"{job}: {needle!r} in {len(found)} steps"
    return found[0]


def test_only_the_job_after_the_verdict_publishes_images() -> None:
    for name, job in JOBS.items():
        for step in job["steps"]:
            text = str(step.get("run", "")) + str(step.get("with", ""))
            assert "docker push" not in text and "--push" not in text, name
            assert not str(step.get("uses", "")).startswith(
                "docker/build-push-action"
            ), name
            assert ("image_release.py publish" in text) is (
                name == PUBLISH_JOB
                and "image_release.py publish" in str(step.get("run", ""))
            ), name
    publish = JOBS[PUBLISH_JOB]
    assert set(publish["needs"]) == {"finish", IMAGE_JOB}
    record = _step(IMAGE_JOB, "image_release.py verify")
    assert JOBS[IMAGE_JOB]["outputs"]["image_ids"] == (
        f"${{{{ steps.{record['id']}.outputs.image_ids }}}}"
    )
    push = _step(PUBLISH_JOB, "image_release.py publish")
    assert push["env"]["EXPECTED_IDS"] == (
        f"${{{{ needs.{IMAGE_JOB}.outputs.image_ids }}}}"
    )
    assert '--expected-ids "$EXPECTED_IDS"' in push["run"]
    assert publish["if"] == f"${{{{ !cancelled() && {PUBLISHES} }}}}"
    assert (
        _step(PUBLISH_JOB, "image_release.py publish")["if"]
        == "needs.finish.result == 'success'"
    )
    report = _step(PUBLISH_JOB, "image_release.py report")
    assert report["if"] == "${{ always() }}"


def test_the_journeys_run_against_the_built_stack_before_it_is_recorded() -> None:
    runs = _runs(IMAGE_JOB)
    order = [
        next(i for i, run in enumerate(runs) if needle in run)
        for needle in (
            "image_stack.sh start",
            "image_stack.sh up",
            "docker logout",  # the journeys never hold a registry token
            "--stage ci_browser_smoke",
            "tests.benchmarks.ci_scenario_gate",
            "image_release.py verify",
            "docker save",
        )
    ]
    assert order == sorted(order), order
    for needle in (
        "image_stack.sh up",
        "--stage ci_browser_smoke",
        "tests.benchmarks.ci_scenario_gate",
        "image_release.py verify",
    ):
        step = _step(IMAGE_JOB, needle)
        assert "if" not in step and not step.get("continue-on-error"), needle
    assert _step(IMAGE_JOB, "docker save")["if"] == PUBLISHES
    report = _step(IMAGE_JOB, "image_release.py report")
    assert report["if"] == "${{ always() && github.event_name == 'pull_request' }}"


def test_only_a_main_push_or_a_manual_run_publishes() -> None:
    """The only push trigger is ``main``, so every event but a pull request publishes."""
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    triggers = workflow[True]  # PyYAML reads the `on:` key as True
    assert set(triggers) == {"push", "pull_request", "workflow_dispatch"}
    assert triggers["push"] == {"branches": ["main"]}
    assert JOBS["image-cache"]["if"] == PUBLISHES
