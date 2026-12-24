"""The test-board tools, exercised on small fixture trees.

Nothing here asserts a fact about this repository's tests: those are shown on the
board, which does not gate.
"""

from __future__ import annotations

import io
import json
import subprocess
import textwrap
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from common.testing import (
    board_baseline,
    board_io,
    board_page,
    test_inventory,
    uc_report,
)

ROOT = Path(__file__).resolve().parents[2]


def _write(root: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")


# --- a fixture repository ---------------------------------------------------

_COMMANDS = """\
pytest tests -n auto -m "not e2e and not integration"
pytest tests/integration -m "integration"
pytest tests/schema_migrations
pytest tests/tooling/
python -m common.testing.test_selection --stage ci_browser_smoke --run
"""


def _workflow(commands: str = _COMMANDS) -> str:
    return "jobs:\n  test:\n    steps:\n      - run: |\n" + textwrap.indent(
        commands, " " * 10
    )


def _registry(*ids: str) -> str:
    rows = [
        f"- {{id: {uc_id}, title: Case {uc_id}, level: core, domain: ledger}}"
        for uc_id in ids
    ]
    return "user_cases:\n" + "\n".join(rows) + "\n"


def _board_repo(root: Path, files: dict[str, str], *ids: str) -> Path:
    _write(
        root,
        {
            uc_report.REGISTRY: _registry(*ids),
            ".github/workflows/ci.yml": _workflow(),
            "runtime-hooks.manifest.json": '{"checks": []}',
            "apps/backend/tests/test_base.py": "def test_base():\n    pass\n",
            "tests/e2e/test_base.py": "def test_base():\n    pass\n",
            "tests/tooling/test_base.py": "def test_base():\n    pass\n",
            **files,
        },
    )
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    return root


def _report(tool, root: Path) -> dict:
    out = root.parent / f"{root.name}-{tool.__name__.rsplit('.', 1)[1]}"
    code = tool.main(
        ["--root", str(root), "--json", f"{out}.json", "--markdown", f"{out}.md"]
    )
    assert code == 0
    return {
        **json.loads(Path(f"{out}.json").read_text()),
        "markdown": Path(f"{out}.md").read_text(),
    }


# --- inventory and user cases -----------------------------------------------


def test_scan_reads_layers_and_user_case_claims() -> None:
    backend, problems = test_inventory.scan_source(
        "apps/backend/tests/ledger/test_x.py",
        textwrap.dedent(
            """
            import pytest

            @pytest.fixture
            def seeded(client):
                return client

            def test_pure():
                pass

            @pytest.mark.uc("UC-02", "UC-01")
            async def test_through_a_fixture(seeded):
                pass

            @pytest.mark.uc("UC-03")
            class TestGroup:
                pytestmark = pytest.mark.uc("UC-04")

                @pytest.mark.uc("UC-05")
                def test_method(self):
                    pass
            """
        ),
    )
    assert problems == []
    assert [(n.qualname, n.layer, n.uc_ids) for n in backend] == [
        ("test_pure", "unit", ()),
        ("test_through_a_fixture", "api", ("UC-01", "UC-02")),
        ("TestGroup::test_method", "unit", ("UC-03", "UC-04", "UC-05")),
    ]
    e2e, _ = test_inventory.scan_source(
        "tests/e2e/test_x.py",
        "async def test_ui(page):\n    pass\nasync def test_http():\n    pass\n",
    )
    assert [n.layer for n in e2e] == ["browser", "api"]


@pytest.mark.parametrize(
    "source",
    [
        "import pytest\nCASE = 'UC-01'\n@pytest.mark.uc(CASE)\ndef test_a():\n    pass\n",
        "import pytest\n@pytest.mark.uc\ndef test_a():\n    pass\n",
        "import pytest\n@pytest.mark.parametrize('x', [pytest.param(1, marks=pytest.mark.uc('UC-01'))])\n"
        "def test_a(x):\n    pass\n",
    ],
    ids=["not-a-literal", "no-id", "on-a-parameter"],
)
def test_a_claim_the_scan_can_not_read_is_listed_and_not_counted(source: str) -> None:
    [node], [problem] = test_inventory.scan_source(
        "apps/backend/tests/test_x.py", source
    )
    assert node.uc_ids == () and "not counted" in problem


def test_a_test_that_may_skip_or_is_expected_to_fail_is_no_proof(
    tmp_path: Path,
) -> None:
    ids = [f"UC-0{n}" for n in range(1, 8)]
    root = _board_repo(
        tmp_path / "repo",
        {
            "apps/backend/tests/test_marks.py": """
                import os
                import pytest

                needs_key = pytest.mark.skipif(not os.getenv("KEY"), reason="no key")

                @pytest.fixture
                def service():
                    pytest.skip("no service")

                def _require_key():
                    pytest.skip("no key")

                @pytest.mark.uc("UC-01")
                def test_runs():
                    pass

                @needs_key
                @pytest.mark.uc("UC-02")
                def test_skipif():
                    pass

                @pytest.mark.xfail(reason="broken")
                @pytest.mark.uc("UC-03")
                def test_xfail():
                    pass

                @pytest.mark.uc("UC-04")
                def test_body_skip():
                    if not os.getenv("KEY"):
                        pytest.skip("no key")

                @pytest.mark.uc("UC-05")
                def test_fixture_skip(service):
                    pass

                @pytest.mark.uc("UC-06")
                def test_helper_skip():
                    _require_key()
                """,
            "apps/backend/tests/test_module.py": """
                import pytest

                pytest.importorskip("missing_library")

                @pytest.mark.uc("UC-07")
                def test_module_skip():
                    pass
                """,
        },
        *ids,
    )
    report = _report(uc_report, root)
    strongest = {
        uc_id: row["strongest_pre_merge"] for uc_id, row in report["use_cases"].items()
    }
    assert strongest == {"UC-01": "unit", **dict.fromkeys(ids[1:], "none")}
    assert all(
        len(report["use_cases"][uc_id]["tests_that_may_skip"]) == 1 for uc_id in ids[1:]
    )
    unit = report["layer_counts"]["unit"]
    assert (unit["test_functions"], unit["pre_merge"], unit["may_skip"]) == (8, 2, 6)


@pytest.mark.parametrize(
    "workflow",
    [
        "jobs:\n  test:\n    if: false\n    steps:\n      - run: |\n",
        "jobs:\n  test:\n    if: ${{ false }}\n    steps:\n      - run: |\n",
        "jobs:\n  test:\n    steps:\n      - if: false\n        run: |\n",
    ],
    ids=["job", "job-expression", "step"],
)
def test_a_disabled_job_or_step_proves_nothing(tmp_path: Path, workflow: str) -> None:
    root = _board_repo(
        tmp_path / "repo",
        {
            ".github/workflows/ci.yml": workflow + textwrap.indent(_COMMANDS, " " * 10),
            "apps/backend/tests/test_x.py": """
                import pytest

                @pytest.mark.uc("UC-01")
                def test_x():
                    pass
                """,
        },
        "UC-01",
    )
    assert (
        _report(uc_report, root)["use_cases"]["UC-01"]["strongest_pre_merge"] == "none"
    )


def test_a_problem_on_the_board_is_a_warning_in_ci(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    source = """
    import pytest

    @pytest.mark.uc("UC-99")
    def test_x():
        pass
    """
    root = _board_repo(
        tmp_path / "repo", {"apps/backend/tests/test_x.py": source}, "UC-01"
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    argv = ["--root", str(root), "--markdown", str(tmp_path / "board.md")]
    assert uc_report.main(argv) == 0
    assert "::warning::the test board lists 1 problem" in capsys.readouterr().out


def test_an_annotated_pytestmark_is_read(tmp_path: Path) -> None:
    source = """
    import pytest

    pytestmark: list = [pytest.mark.skip, pytest.mark.uc("UC-01")]

    def test_x():
        pass
    """
    [node], problems = test_inventory.scan_source(
        "apps/backend/tests/test_x.py", textwrap.dedent(source)
    )
    assert problems == [] and node.uc_ids == ("UC-01",) and "skip" in node.markers


@pytest.mark.parametrize(
    ("step", "proof"),
    [
        ('pytest tests/integration -m "integration"', "integration"),
        ('# pytest tests/integration -m "integration"', "none"),
        ('true  # pytest tests/integration -m "integration"', "none"),
        ("echo 'pytest tests/integration -m \"integration\"'", "none"),
        ("cat <<'EOF'\npytest tests/integration -m \"integration\"\nEOF", "none"),
    ],
    ids=["run", "comment-line", "trailing-comment", "echo", "here-document"],
)
def test_a_ci_command_that_is_not_executed_proves_nothing(
    tmp_path: Path, step: str, proof: str
) -> None:
    root = _board_repo(
        tmp_path / "repo",
        {
            ".github/workflows/ci.yml": _workflow(
                _COMMANDS.replace('pytest tests/integration -m "integration"', step)
            ),
            "apps/backend/tests/integration/test_flow.py": """
                import pytest

                @pytest.mark.integration
                @pytest.mark.uc("UC-01")
                def test_flow():
                    pass
                """,
        },
        "UC-01",
    )
    report = _report(uc_report, root)
    assert report["use_cases"]["UC-01"]["strongest_pre_merge"] == proof
    assert any("ci/backend-integration" in p for p in report["problems"]) is (
        proof == "none"
    )


def test_facts_that_make_the_board_wrong_are_listed_and_do_not_fail_it(
    tmp_path: Path,
) -> None:
    root = _board_repo(
        tmp_path / "repo",
        {
            "apps/backend/tests/test_claims.py": """
                import pytest

                @pytest.mark.uc("UC-77")
                def test_unknown():
                    pass
                """,
            "apps/backend/tests/test_broken.py": "def test_broken(:\n",
            "tests/tooling/test_tool.py": """
                import pytest

                @pytest.mark.uc("UC-01")
                def test_tool():
                    pass
                """,
            "libs/test_elsewhere.py": "def test_elsewhere():\n    pass\n",
            "libs/test_helpers.py": "class TestNode:\n    pass\n",
        },
        "UC-01",
        "UC-51",
    )
    report = _report(uc_report, root)
    expected = (
        "unknown user case id 'UC-77'",
        "does not exercise the product",
        "apps/backend/tests/test_broken.py: not parsed",
        "libs/test_elsewhere.py: test file outside the scanned roots",
    )
    assert len(report["problems"]) == len(expected)
    for text in expected:
        assert any(text in problem for problem in report["problems"]), text
        assert text in report["markdown"]
    assert report["summary"]["uncovered_pre_merge"] == ["UC-01", "UC-51"]


def _case(uc_id: str, level: str = "core") -> uc_report.UserCase:
    return uc_report.UserCase(uc_id, f"Case {uc_id}", level, "ledger")


def _node(
    layer: str, ucs: tuple[str, ...], stages: tuple[str, ...]
) -> test_inventory.TestNode:
    return test_inventory.TestNode(
        "t.py", f"test_{layer}", 1, layer, frozenset(), ucs, stages
    )


def test_strongest_proof_counts_only_what_runs_before_merge() -> None:
    report = uc_report.build_report(
        [_case("UC-01"), _case("UC-02", "edge"), _case("UC-03")],
        [
            _node("unit", ("UC-01",), ("ci/backend",)),
            _node("integration", ("UC-01",), ("ci/backend-integration",)),
            _node("browser", ("UC-01",), ("scheduled_audit",)),
            _node("browser", ("UC-02",), ("scheduled_audit",)),
            _node("unit", ("UC-03",), ()),
        ],
    )
    rows = report["use_cases"]
    assert [rows[u]["strongest_pre_merge"] for u in ("UC-01", "UC-02", "UC-03")] == [
        "integration",
        "none",
        "none",
    ]
    assert rows["UC-02"]["post_merge_only_layers"] == ["browser"]
    assert rows["UC-03"]["tests_no_stage_runs"] == ["t.py::test_unit"]
    assert report["summary"] == {
        "total": 3,
        "covered_pre_merge": 1,
        "core_total": 2,
        "core_covered_pre_merge": 1,
        "uncovered_pre_merge": ["UC-02", "UC-03"],
    }


@pytest.mark.parametrize(
    "entry",
    [
        "{id: UC-01, title: a, level: core}",
        "{id: UC-01, title: a, level: main, domain: ledger}",
        "{id: UC-1, title: a, level: core, domain: ledger}",
        "{id: UC-01, title: a, level: core, domain: ledger}\n- {id: UC-01, title: b, level: core, domain: ledger}",
    ],
    ids=["missing-field", "bad-level", "bad-id", "duplicate"],
)
def test_a_registry_no_report_can_be_made_from_fails_the_tool(
    tmp_path: Path, entry: str
) -> None:
    root = _board_repo(
        tmp_path / "repo", {uc_report.REGISTRY: f"user_cases:\n- {entry}\n"}
    )
    assert uc_report.main(["--root", str(root)]) == 1


def test_delta_shows_what_changed_and_says_when_there_is_no_baseline(
    tmp_path: Path,
) -> None:
    cases = [_case("UC-01")]
    unit = _node("unit", ("UC-01",), ("ci/backend",))
    before = uc_report.build_report(cases, [unit])
    after = uc_report.build_report(
        cases, [unit, _node("api", ("UC-01",), ("ci/backend",))], ["x: not parsed"]
    )
    text = uc_report.render_delta(after, before, "")
    assert "UC-01 strongest pre-merge proof: unit -> api" in text
    assert "api test functions: 1 (+1)" in text and "problems: 1 (+1)" in text

    previous, note = board_io.load_previous(None, uc_report.SCHEMA_VERSION)
    assert previous is None
    assert "no baseline" in uc_report.render_delta(after, previous, note)

    stale = tmp_path / "stale.json"
    stale.write_text(json.dumps({**before, "schema_version": 0}), encoding="utf-8")
    previous, note = board_io.load_previous(stale, uc_report.SCHEMA_VERSION)
    assert previous is None and "no comparable baseline" in note
    with pytest.raises(FileNotFoundError):
        board_io.load_previous(tmp_path / "absent.json", uc_report.SCHEMA_VERSION)


# --- the one page ------------------------------------------------------------

_JOURNEYS = """
    import pytest

    pytestmark = pytest.mark.integration

    @pytest.mark.uc("UC-01")
    async def test_books_are_right(client):
        pass

    @pytest.mark.uc("UC-02")
    async def test_books_are_right_one_way(client):
        pass

    @pytest.mark.uc("UC-02")
    @pytest.mark.xfail(strict=True, reason="ends at 85.00, the balance is 55.00")
    async def test_books_are_wrong_another_way(client):
        pass

    @pytest.mark.uc("UC-04")
    @pytest.mark.skipif(True, reason="no service")
    async def test_may_not_run(client):
        pass
"""


def _journey_report(tmp_path: Path) -> dict:
    root = _board_repo(
        tmp_path / "repo",
        {
            "apps/backend/tests/integration/test_journeys.py": _JOURNEYS,
            "apps/backend/tests/test_claims.py": """
                import pytest

                @pytest.mark.uc("UC-03")
                def test_a_unit_claim():
                    pass
            """,
        },
        "UC-01",
        "UC-02",
        "UC-03",
        "UC-04",
    )
    return _report(uc_report, root)


def test_a_case_is_green_only_through_a_journey_and_red_when_one_shows_wrong_books(
    tmp_path: Path,
) -> None:
    rows = _journey_report(tmp_path)["use_cases"]

    assert {case: row["journey"] for case, row in rows.items()} == {
        "UC-01": "green",
        "UC-02": "red",
        "UC-03": "none",  # a unit claim is not a journey
        "UC-04": "none",  # a journey that may skip shows nothing
    }
    assert rows["UC-02"]["known_wrong"] == [
        {
            "test": "apps/backend/tests/integration/test_journeys.py::test_books_are_wrong_another_way",
            "reason": "ends at 85.00, the balance is 55.00",
        }
    ]


# The score is that of the first recording alone, so it may be missing beside a range.
_CLASSIFIED = {
    "range": {"lowest": 109, "highest": 110, "recordings": 3},
    "labelled_rows": 111,
    "score": None,
}

_DECLARED = """
    import pytest
    from pytest import mark

    pytestmark = pytest.mark.integration

    wrong = pytest.mark.xfail(strict=True, reason="through an alias")

    @pytest.mark.uc("UC-01")
    async def test_passes(client):
        pass

    @pytest.mark.uc("UC-01")
    @pytest.mark.known_invariant_gap("articulation: x", reason="it does not balance")
    async def test_books_declared_broken(client):
        pass

    @pytest.mark.uc("UC-02")
    @pytest.mark.parametrize(
        "n", [1, pytest.param(2, marks=pytest.mark.xfail(reason="wrong for two rows"))]
    )
    async def test_one_input(client, n):
        pass

    @pytest.mark.uc("UC-03")
    @mark.xfail(strict=True, reason="imported mark")
    async def test_imported(client):
        pass

    @pytest.mark.uc("UC-04")
    @wrong
    async def test_alias(client):
        pass
"""


def test_a_case_is_red_wherever_a_journey_declares_that_something_is_wrong(
    tmp_path: Path,
) -> None:
    cases = ("UC-01", "UC-02", "UC-03", "UC-04")
    files = {"apps/backend/tests/integration/test_declared.py": _DECLARED}
    rows = _report(uc_report, _board_repo(tmp_path / "repo", files, *cases))[
        "use_cases"
    ]

    assert {
        case: (row["journey"], [wrong["reason"] for wrong in row["known_wrong"]])
        for case, row in rows.items()
    } == {
        "UC-01": ("red", ["it does not balance"]),
        "UC-02": ("red", ["wrong for two rows"]),
        "UC-03": ("red", ["imported mark"]),
        "UC-04": ("red", ["through an alias"]),
    }


def test_a_journey_that_runs_only_after_merge_still_shows_red() -> None:
    node = test_inventory.TestNode(
        "t.py",
        "test_browser",
        1,
        "browser",
        frozenset(),
        ("UC-01",),
        ("scheduled_audit",),
        declared_wrong=("wrong on the page",),
    )

    report = uc_report.build_report([_case("UC-01")], [node])

    assert report["use_cases"]["UC-01"]["journey"] == "red"


def test_the_page_shows_a_removed_case_and_a_new_wrong_result(tmp_path: Path) -> None:
    now = _journey_report(tmp_path)
    before = json.loads(json.dumps(now))
    before["use_cases"]["UC-02"]["known_wrong"] = [{"test": "t", "reason": "other"}]
    before["use_cases"]["UC-99"] = {"journey": "red", "known_wrong": []}

    page = board_page.render({"uc_report": now}, {"uc_report": before})

    assert "- UC-02: still red, what is wrong changed" in page
    assert "- UC-99: red -> not listed" in page


def test_a_report_the_page_can_not_read_loses_only_its_own_part(tmp_path: Path) -> None:
    now = _journey_report(tmp_path)
    reports = tmp_path / "reports"
    _write(
        reports,
        {
            "uc_report.json": json.dumps(now),
            "classification_report.json": "[1]",
        },
    )
    page_file = tmp_path / "board.md"

    code = board_page.main(["--reports", str(reports), "--markdown", str(page_file)])

    assert code == 1
    assert "1 green, 1 red" in page_file.read_text()
    assert "Classification: not available" in page_file.read_text()


def test_the_page_lists_a_problem_and_says_it_ran_nothing(tmp_path: Path) -> None:
    now = {**_journey_report(tmp_path), "problems": ["a.py: not parsed"]}

    page = board_page.render({"uc_report": now}, {})

    assert "## Problems (1)" in page
    assert "Read from the test files, not from a run" in page




def test_the_page_says_what_is_wrong_what_changed_and_what_has_no_journey(
    tmp_path: Path,
) -> None:
    now = _journey_report(tmp_path)
    before = json.loads(json.dumps(now))
    before["use_cases"]["UC-02"]["journey"] = "none"

    page = board_page.render(
        {
            "uc_report": now,
            "classification_report": _CLASSIFIED,
        },
        {"uc_report": before},
    )

    assert "1 green, 1 red, 2 without a journey (of 4 user cases)" in page
    assert "| UC-02 | Case UC-02 | ends at 85.00, the balance is 55.00 |" in page
    assert "UC-02: none -> red" in page
    assert "Classification: 109 to 110 of 111" in page
    assert "UC-03, UC-04" in page


def test_the_page_never_passes_off_a_missing_report_or_baseline_as_no_change(
    tmp_path: Path,
) -> None:
    now = _journey_report(tmp_path)
    older = json.loads(json.dumps(now))
    for row in older["use_cases"].values():
        del row["journey"]

    first = board_page.render({"uc_report": now}, {"uc_report": older})
    empty = board_page.render({}, {})

    assert "no baseline" in first and "->" not in first
    assert "Classification: not available" in first
    assert "Journeys: not available" in empty


def test_the_page_tool_reads_the_report_folders(tmp_path: Path) -> None:
    now = _journey_report(tmp_path)
    reports = tmp_path / "reports"
    _write(reports, {"uc_report.json": json.dumps(now), "classification_report.json": "not json"})
    page_file = tmp_path / "board.md"

    code = board_page.main(["--reports", str(reports), "--markdown", str(page_file)])

    assert code == 1
    assert "1 green, 1 red" in page_file.read_text()
    assert "Classification: not available" in page_file.read_text()


_SKIPPED = """
import pytest

@pytest.mark.skip(reason="later")
def test_a():
    pass
"""


def test_a_skipped_test_is_no_proof() -> None:
    [node], [] = test_inventory.scan_source(
        "apps/backend/tests/test_x.py", _SKIPPED
    )
    assert node.skips == ("skip",)


@pytest.mark.parametrize(
    "source",
    [
        "def _wrong():\n    return pytest.mark.xfail(strict=True)\n\n@_wrong()\ndef test_a():\n    pass\n",
        '@pytest.mark.parametrize("n", [pytest.param(1, marks=pytest.mark.skip)])\ndef test_a(n):\n    pass\n',
        "from pytest import mark\n\n@mark.skip\ndef test_a():\n    pass\n",
    ],
    ids=["built-by-a-helper", "skip-on-a-parameter", "skip-imported"],
)
def test_a_mark_the_scan_can_not_see_is_listed(source: str) -> None:
    _, [problem] = test_inventory.scan_source(
        "apps/backend/tests/integration/test_x.py", "import pytest\n" + source
    )
    assert "may show as green" in problem


# --- CI steps ---------------------------------------------------------------


def _ci_step(name: str) -> dict:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text("utf-8"))
    [step] = [s for s in workflow["jobs"]["tooling"]["steps"] if s.get("name") == name]
    return step


def _run_step(name: str, cwd: Path, python: str) -> subprocess.CompletedProcess:
    """Run a step's script as GitHub would, with ``python`` replaced by a stub."""
    step = _ci_step(name)
    assert step["timeout-minutes"] <= 5
    shell = (
        ["bash", "--noprofile", "--norc", "-eo", "pipefail"]
        if step.get("shell") == "bash"
        else ["bash", "-e"]
    )
    stub = cwd / "apps/backend/.venv/bin/python"
    stub.parent.mkdir(parents=True, exist_ok=True)
    stub.write_text(f"#!/usr/bin/env bash\n{python}\n")
    stub.chmod(0o755)
    env = {
        "PATH": "/usr/bin:/bin",
        "RUNNER_TEMP": str(cwd),
        "GITHUB_STEP_SUMMARY": str(cwd / "summary.md"),
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_RUN_ID": "1",
    }
    return subprocess.run(
        [*shell, "-c", step["run"]], cwd=cwd, env=env, capture_output=True, text=True
    )


# Each tool of the step is `python -m TOOL <two options> --markdown M [--previous P]`.
_BOARD_STUB = 'mkdir -p "$(dirname "$6")"; echo "# $2 ${@:7}" > "$6"'


def test_the_summary_holds_one_page_and_the_full_reports_go_to_the_log(
    tmp_path: Path,
) -> None:
    _write(tmp_path, {"test-board-main/uc_report.json": "{}"})
    done = _run_step("Report the test board", tmp_path, _BOARD_STUB)
    assert done.returncode == 0, done.stderr

    summary = (tmp_path / "summary.md").read_text()
    previous = f"{tmp_path}/test-board-main"
    assert summary == f"# common.testing.board_page --previous {previous}\n"
    assert f"uc_report --previous {previous}/uc_report.json" in done.stdout
    assert "# common.testing.classification_report \n" in done.stdout


def test_a_failed_report_still_leaves_the_page_and_fails_the_step(
    tmp_path: Path,
) -> None:
    fail = 'if [ "$2" = common.testing.uc_report ]; then exit 1; fi'
    done = _run_step("Report the test board", tmp_path, f"{fail}; {_BOARD_STUB}")

    assert done.returncode != 0
    summary = (tmp_path / "summary.md").read_text()
    assert summary.startswith("# common.testing.board_page")


def test_the_baseline_step_shows_its_line_and_still_fails_when_the_tool_does(
    tmp_path: Path,
) -> None:
    done = _run_step(
        "Fetch the test board of main",
        tmp_path,
        "echo 'Test board baseline: main at abc'",
    )
    assert (
        done.returncode == 0 and "main at abc" in (tmp_path / "summary.md").read_text()
    )
    assert _run_step("Fetch the test board of main", tmp_path, "exit 1").returncode != 0


# --- baseline download ------------------------------------------------------


def _zip(members: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, text in members.items():
            bundle.writestr(name, text)
    return buffer.getvalue()


def _fetch(artifacts: dict[int, list[dict]], archive: bytes = b""):
    def fetch(path: str) -> bytes:
        if "/workflows/ci.yml/runs?branch=main&event=push" in path:
            runs = [
                {
                    "id": i,
                    "head_sha": f"{i}abcdef0123456",
                    "created_at": "2026-05-01T00:00:00Z",
                }
                for i in artifacts
            ]
            return json.dumps({"workflow_runs": runs}).encode()
        if path.endswith("/zip"):
            return archive
        run_id = int(path.split("/runs/")[1].split("/")[0])
        return json.dumps({"artifacts": artifacts[run_id]}).encode()

    return fetch


def _artifact(artifact_id: int, expired: bool = False) -> dict:
    return {"id": artifact_id, "name": "test-board", "expired": expired}


def test_baseline_is_the_newest_earlier_main_run_and_names_its_commit_and_age(
    tmp_path: Path, capsys
) -> None:
    fetch = _fetch(
        {
            9: [_artifact(900)],
            8: [],
            7: [_artifact(700, expired=True)],
            6: [_artifact(600)],
        },
        _zip({"uc_report.json": "{}", "classification_report.json": "{}", "../escape": "x"}),
    )
    out = tmp_path / "out"
    argv = ["--repo", "o/r", "--out-dir", str(out), "--current-run", "9"]
    assert board_baseline.main(argv, fetch, now=datetime(2026, 5, 13, tzinfo=UTC)) == 0
    said = capsys.readouterr().out
    assert (
        "main at 6abcdef0, 12 days old (run 6 of 2026-05-01T00:00:00Z; uc_report.json, classification_report.json)"
        in said
    )
    assert sorted(p.name for p in out.iterdir()) == ["classification_report.json", "uc_report.json"]
    assert not (tmp_path / "escape").exists()


def test_no_baseline_is_said_and_a_failing_call_is_not_no_baseline(
    tmp_path: Path, capsys
) -> None:
    out = tmp_path / "out"
    assert (
        board_baseline.main(["--repo", "o/r", "--out-dir", str(out)], _fetch({1: []}))
        == 0
    )
    assert "no baseline" in capsys.readouterr().out and not out.exists()

    def broken(path: str) -> bytes:
        raise subprocess.CalledProcessError(1, ["gh", "api", path])

    with pytest.raises(subprocess.CalledProcessError):
        board_baseline.main(["--repo", "o/r", "--out-dir", str(out)], broken)
