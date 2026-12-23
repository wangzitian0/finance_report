"""The test-board tools, exercised on small fixture trees.

Nothing here asserts a fact about this repository's tests: those are shown on the
board, which does not gate.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import textwrap
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from common.testing import (
    board_baseline,
    board_io,
    board_page,
    false_green,
    mutation_probe,
    mutation_report,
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
pytest ${{ matrix.select }} -n auto -m "not e2e and not integration"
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
    shapes = _report(false_green, root)
    # The two claim problems belong to the user-case report alone.
    assert shapes["problems"] == [p for p in report["problems"] if "claim" not in p]
    assert "a count that fell may be a file that was not read" in shapes["markdown"]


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


def _false_green(broken: int) -> dict:
    return {
        "counters": {"journeys_with_a_broken_invariant": {"count": broken}},
        "problems": [],
    }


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
            "false_green.json": '{"counters": []}',
        },
    )
    page_file = tmp_path / "board.md"

    code = board_page.main(["--reports", str(reports), "--markdown", str(page_file)])

    assert code == 1
    assert "1 green, 1 red" in page_file.read_text()
    assert "broken books check: not available" in page_file.read_text()


def test_the_page_lists_a_problem_once_and_says_it_ran_nothing(tmp_path: Path) -> None:
    now = {**_journey_report(tmp_path), "problems": ["a.py: not parsed"]}
    shapes = {**_false_green(0), "problems": ["a.py: not parsed"]}

    page = board_page.render({"uc_report": now, "false_green": shapes}, {})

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
            "false_green": _false_green(6),
            "classification_report": _CLASSIFIED,
        },
        {"uc_report": before, "false_green": _false_green(7)},
    )

    assert "1 green, 1 red, 2 without a journey (of 4 user cases)" in page
    assert "| UC-02 | Case UC-02 | ends at 85.00, the balance is 55.00 |" in page
    assert "UC-02: none -> red" in page
    assert "Journeys that end with a declared broken books check: 6 (-1)" in page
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
    assert "broken books check: not available" in first
    assert "Journeys: not available" in empty


def test_the_page_tool_reads_the_report_folders(tmp_path: Path) -> None:
    now = _journey_report(tmp_path)
    reports = tmp_path / "reports"
    _write(reports, {"uc_report.json": json.dumps(now), "false_green.json": "not json"})
    page_file = tmp_path / "board.md"

    code = board_page.main(["--reports", str(reports), "--markdown", str(page_file)])

    assert code == 1
    assert "1 green, 1 red" in page_file.read_text()
    assert "broken books check: not available" in page_file.read_text()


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


# --- false-green counters ---------------------------------------------------


def _lines(path: str, source: str, counter: str) -> list[int]:
    found = false_green.scan_source(path, textwrap.dedent(source))[counter]
    return [int(place.rsplit(":", 1)[1]) for place in found]


def test_the_board_counts_journeys_that_break_or_skip_the_books_check(
    tmp_path: Path,
) -> None:
    source = """
    import pytest

    @pytest.mark.known_invariant_gap("x", reason="r")
    def test_broken():
        pass

    @pytest.mark.no_ledger_journey(reason="r")
    def test_outside():
        pass

    def test_checked():
        pass

    @pytest.mark.parametrize("posts", [pytest.param(False, marks=pytest.mark.no_ledger_journey(reason="r")), True])
    def test_one_case_outside(posts):
        pass
    """
    path = "apps/backend/tests/integration/test_flow.py"
    browser = "tests/e2e/test_screen.py"
    counters = _report(
        false_green, _board_repo(tmp_path / "repo", {path: source, browser: source})
    )["counters"]
    assert counters["journeys_with_a_broken_invariant"]["locations"] == [
        f"{path}::test_broken",
        f"{browser}::test_broken",
    ]
    outside = counters["journeys_without_the_books_check"]["locations"]
    assert outside == [
        f"{path}:15",
        f"{path}::test_outside",
        f"{browser}:15",
        f"{browser}::test_outside",
    ]


def test_counts_patches_of_product_code_only_in_journey_tests() -> None:
    source = """
        from unittest.mock import patch
        from src.ledger import service
        from src.config import settings
        import helpers

        def test_a(monkeypatch):
            worker = service.Worker()
            patch("src.ledger.post")
            monkeypatch.setattr(settings, "flag", True)
            monkeypatch.setattr(worker, "run", None)
            patch.object(service, "post")
            patch("httpx.get")
            monkeypatch.setattr(helpers, "x", 1)
        """
    counter = "src_patches_in_journey_tests"
    for path in (
        "apps/backend/tests/integration/test_a.py",
        "apps/backend/tests/ledger/test_a_journey.py",
        "tests/e2e/test_a.py",
    ):
        assert _lines(path, source, counter) == [9, 10, 11, 12], path
    assert _lines("apps/backend/tests/ledger/test_a.py", source, counter) == []


def test_counts_assertions_that_an_untaken_if_skips() -> None:
    source = """
        async def test_a(x, page):
            if x:
                assert x
            if x:
                assert x
            elif not x:
                await expect(page).to_have_url("/")
            if x:
                assert x
            else:
                assert not x
            assert x
            if x:
                for item in x:
                    if item:
                        assert item
        """
    assert _lines(
        "tests/e2e/test_a.py", source, "assertions_under_if_without_else"
    ) == [4, 6, 8, 17]


def test_counts_a_status_accepted_from_a_set() -> None:
    source = """
        def test_a(resp, body, value):
            assert resp.status_code in (200, 201)
            assert body["status"] in {"parsed", "approved"}
            assert resp.status_code == 200
            assert resp.status_code in (200,)
            assert value in (1, 2)
            assert resp.status_code in ALLOWED
        """
    assert _lines("tests/e2e/test_a.py", source, "status_in_set_assertions") == [3, 4]


def test_counts_all_over_a_collection_nothing_proves_non_empty() -> None:
    source = """
        def test_unproven(rows, items):
            assert all(r.ok for r in rows)
            assert len(items) >= 0 and all(items)

        def test_zero_is_no_proof(rows):
            assert len(rows) == 0
            assert all(r.ok for r in rows)

        def test_length(rows):
            assert len(rows) == 2
            assert all(r.ok for r in rows)

        def test_truth_and_membership(rows, more, other):
            assert rows and all(r.ok for r in rows)
            assert "a" in more
            assert all(more)
            assert {r.kind for r in other} == {"x"}
            assert all(r.ok for r in other)

        def test_tuple(rows):
            assert (200, len(rows), all(r.ok for r in rows)) == (200, 1, True)

        def test_literal():
            assert all(x for x in (1, 2))
            assert all(n >= 0 for n in range(3))
        """
    assert _lines("tests/e2e/test_a.py", source, "all_without_size_assertion") == [
        3,
        4,
        8,
    ]


def test_a_size_that_is_only_sometimes_asserted_proves_nothing() -> None:
    source = """
        def test_branch(rows, flag):
            if flag:
                assert len(rows) == 2
                assert all(r.ok for r in rows)
            assert all(r.done for r in rows)

        def test_other_branch(rows, flag):
            if flag:
                assert rows
            else:
                assert all(rows)

        def test_loop_and_handler(rows, more):
            for row in rows:
                assert len(more) == 1
            try:
                pass
            except ValueError:
                assert rows
            assert all(more)
            assert all(rows)

        def test_either_or_neither(rows, more, flag):
            assert flag or len(rows) == 1
            assert not (len(more) == 1)
            assert all(rows)
            assert all(more)

        def test_proof_around_the_branch(rows, flag):
            assert rows
            if flag:
                assert all(rows)
        """
    assert _lines("tests/e2e/test_a.py", source, "all_without_size_assertion") == [
        6,
        12,
        21,
        22,
        27,
        28,
    ]


def test_lists_e2e_tests_that_no_stage_runs(tmp_path: Path) -> None:
    nodes = [
        test_inventory.TestNode(
            "tests/e2e/test_a.py",
            "test_run",
            1,
            "api",
            frozenset(),
            (),
            ("preview.post",),
        ),
        test_inventory.TestNode(
            "tests/e2e/test_a.py", "test_orphan", 2, "api", frozenset(), ()
        ),
        test_inventory.TestNode(
            "apps/backend/tests/test_b.py", "test_b", 1, "unit", frozenset(), ()
        ),
    ]
    report = false_green.build_report(tmp_path, nodes)
    assert report["counters"]["e2e_tests_no_stage_runs"] == {
        "count": 1,
        "locations": ["tests/e2e/test_a.py::test_orphan"],
    }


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
    _write(tmp_path, {"test-board-main/false_green.json": "{}"})
    done = _run_step("Report the test board", tmp_path, _BOARD_STUB)
    assert done.returncode == 0, done.stderr

    summary = (tmp_path / "summary.md").read_text()
    previous = f"{tmp_path}/test-board-main"
    assert summary == f"# common.testing.board_page --previous {previous}\n"
    assert "# common.testing.uc_report \n" in done.stdout
    assert f"false_green --previous {previous}/false_green.json" in done.stdout
    assert "# common.testing.classification_report \n" in done.stdout


def test_a_failed_report_still_leaves_the_page_and_fails_the_step(
    tmp_path: Path,
) -> None:
    fail = 'if [ "$2" = common.testing.false_green ]; then exit 1; fi'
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


# --- mutation sample --------------------------------------------------------

_MODULE = """\
def rule(a, b, flag):
    logger.info("skipped", a > 1)
    label = f"{a + 1}"
    if not flag and a >= b:
        return a - b, True, 3
    return label
"""


def test_every_kind_of_site_is_found_and_applied_alone() -> None:
    sites = mutation_report.sites_in("ledger", "src/ledger/rule.py", _MODULE)
    assert [(s.line, s.kind, s.old) for s in sites] == [
        (4, "and/or", "not flag and a >= b"),
        (4, "drop not", "not flag"),
        (4, "compare", "a >= b"),
        (5, "arithmetic", "a - b"),
        (5, "bool flip", "True"),
        (5, "off by one", "3"),
    ]
    source = _MODULE.encode()
    compare = sites[2]
    assert mutation_report.apply(source, compare) == source.replace(
        b"a >= b", b"(a > b)"
    )


def test_the_sample_depends_only_on_the_seed_and_the_domain() -> None:
    body = "".join(f"def f{n}(a):\n    return a + {n}\n" for n in range(20))
    sites = mutation_report.sites_in("ledger", "src/ledger/many.py", body)
    source = {"src/ledger/many.py": body.encode()}

    def draw(
        seed: int, domain: str = "ledger", uncovered: tuple[int, str] | None = None
    ) -> list[tuple[int, str]]:
        picked = mutation_report.sample(
            sites, 5, seed, domain, source, lambda s: (s.line, s.kind) != uncovered
        )
        return [(s.line, s.kind) for s in picked]

    assert len(draw(1)) == 5
    assert draw(1) == draw(1)
    assert draw(1) != draw(2)
    assert draw(1) != draw(1, "pricing")
    # One site fewer in the coverage run moves no other site in or out of the sample.
    first = draw(1)
    unchosen = next((s.line, s.kind) for s in sites if (s.line, s.kind) not in first)
    assert draw(1, uncovered=unchosen) == first
    assert draw(1, uncovered=first[0])[:4] == first[1:]


@pytest.mark.parametrize(
    ("run", "outcome", "reason"),
    [
        ({"code": 0}, "survived", ""),
        ({"code": 1, "failed": ["t::a"]}, "caught", ""),
        (
            {"code": 1, "errored": ["t::a"]},
            "unscored",
            "setup or teardown error in t::a",
        ),
        ({"code": 0, "errored": ["t::a"]}, "unscored", "setup or teardown"),
        ({"code": 1}, "unscored", "no failed test"),
        ({"code": 2}, "unscored", "exit 2"),
        ({"code": None}, "unscored", "--mutant-timeout"),
        ({"code": 1, "output": "+++++ Timeout +++++"}, "unscored", "per-test timeout"),
        (
            {"code": 1, "output": "E   ImportError: cannot"},
            "unscored",
            "ImportError: cannot",
        ),
    ],
)
def test_only_a_test_that_failed_in_its_body_is_a_catch(
    run: dict, outcome: str, reason: str
) -> None:
    found, why = mutation_report.classify(mutation_report.Run(**run))
    assert found == outcome and reason in why


def test_the_probe_stops_a_run_that_imports_src_from_elsewhere(
    tmp_path: Path, monkeypatch
) -> None:
    imported = SimpleNamespace(__file__=str(tmp_path / "checkout/src/__init__.py"))
    monkeypatch.setitem(sys.modules, "src", imported)
    monkeypatch.setenv("MUTATION_SOURCE_ROOT", str(tmp_path / "checkout"))
    mutation_probe.pytest_configure(None)
    monkeypatch.setenv("MUTATION_SOURCE_ROOT", str(tmp_path / "copy"))
    with pytest.raises(pytest.UsageError, match="not from the scratch copy"):
        mutation_probe.pytest_configure(None)


_JOURNEY = """\
import pytest
from src.ledger.rule import fee

pytestmark = pytest.mark.integration

def test_journey():
    fee(1)
"""


def _measure(
    tmp_path: Path,
    test_body: str,
    files: dict[str, str] | None = None,
    args: tuple[str, ...] = (),
) -> tuple[int, Path]:
    """Run the whole tool on a two-function ledger with ``test_body`` as its suite and one blind journey."""
    root = tmp_path / "repo"
    recorded = {"measured_on": "2026-01-01", "note": "", "sampled": 1, "suite_tests": 1}
    recorded |= {"total": {"caught": 1, "scored": 1}, "domains": {}}
    _write(
        root,
        {
            "common/__init__.py": "",
            "common/testing/__init__.py": "",
            "common/testing/mutation_probe.py": (
                ROOT / "common/testing/mutation_probe.py"
            ).read_text(),
            mutation_report.BASELINE: json.dumps(recorded),
            "apps/backend/pytest.ini": "[pytest]\n",
            "apps/backend/src/__init__.py": "",
            "apps/backend/src/ledger/__init__.py": "",
            "apps/backend/src/ledger/rule.py": """\
                def over_limit(amount):
                    return amount > 10

                def fee(amount):
                    return amount + 2
                """,
            "apps/backend/tests/test_rule.py": test_body,
            "apps/backend/tests/integration/test_journey.py": _JOURNEY,
            **(files or {}),
        },
    )
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    out = tmp_path / "report.json"
    argv = [
        "--root",
        str(root),
        "--domains",
        "ledger",
        "--workers",
        "1",
        "--work-dir",
        str(tmp_path / "work"),
    ]
    code = mutation_report.main(
        [*argv, "--json", str(out), "--markdown", str(tmp_path / "report.md"), *args]
    )
    return code, out


def test_a_mutant_the_tests_check_is_caught_and_an_unchecked_one_survives(
    tmp_path: Path,
) -> None:
    code, out = _measure(
        tmp_path,
        """\
        from src.ledger.rule import fee, over_limit

        def test_limit():
            assert over_limit(10) is False
            assert over_limit(11) is True

        def test_fee_runs():
            assert fee(1)
        """,
    )
    assert code == 0
    report = json.loads(out.read_text())
    # `>`, `10` and `2` and `+`: the limit test sees the first two, nothing sees the fee.
    assert report["total"] == {"caught": 2, "survived": 2, "unscored": 0, "scored": 4}
    assert {(item["line"], item["kind"]) for item in report["not_caught"]} == {
        (5, "arithmetic"),
        (5, "off by one"),
    }
    source = (tmp_path / "repo/apps/backend/src/ledger/rule.py").read_text()
    assert "amount > 10" in source and "amount + 2" in source
    markdown = (tmp_path / "report.md").read_text()
    assert "Recorded baseline" in markdown and "2 of 4 sampled (50%)" in markdown


def test_a_test_that_needs_the_state_of_another_catches_nothing(tmp_path: Path) -> None:
    # Alone, the second test fails with and without a mutant: it never checks ``fee``.
    code, out = _measure(
        tmp_path,
        """\
        from src.ledger.rule import fee, over_limit

        SEEN = []

        def test_a_limit():
            assert over_limit(10) is False
            assert over_limit(11) is True
            SEEN.append(True)

        def test_b_needs_the_state_of_a():
            fee(1)
            assert SEEN
        """,
        {
            "apps/backend/tests/integration/test_journey.py": """\
                import pytest
                from src.ledger.rule import fee

                pytestmark = pytest.mark.integration
                SEEN = []

                def test_a_first():
                    SEEN.append(True)

                def test_b_needs_the_state_of_a():
                    fee(1)
                    assert SEEN
                """,
        },
    )
    assert code == 0
    report = json.loads(out.read_text())
    assert report["total"] == {"caught": 2, "survived": 0, "unscored": 2, "scored": 2}
    assert all("without the mutant" in item["reason"] for item in report["not_caught"])
    journeys = {(m["line"], m["kind"]): m["journeys"] for m in report["mutants"]}
    assert [journeys[5, k]["outcome"] for k in ("arithmetic", "off by one")] == [
        "unscored",
        "unscored",
    ]
    assert all(
        "without the mutant" in journeys[5, k]["reason"]
        for k in ("arithmetic", "off by one")
    )


def test_an_error_in_setup_or_teardown_is_not_a_catch(tmp_path: Path) -> None:
    code, out = _measure(
        tmp_path,
        """\
        import pytest
        from src.ledger.rule import fee, over_limit

        @pytest.fixture
        def priced():
            assert fee(1) == 3

        def test_limit():
            assert over_limit(10) is False
            assert over_limit(11) is True

        def test_priced(priced):
            pass
        """,
    )
    assert code == 0
    report = json.loads(out.read_text())
    assert report["total"] == {"caught": 2, "survived": 0, "unscored": 2, "scored": 2}
    assert all(
        "setup or teardown error" in item["reason"] for item in report["not_caught"]
    )


def test_a_module_that_imports_only_in_the_application_order_is_measured(
    tmp_path: Path,
) -> None:
    code, out = _measure(
        tmp_path,
        """\
        from src.ledger.first import over_limit

        def test_limit():
            assert over_limit(10) is False
        """,
        {
            "apps/backend/src/main.py": "import src.ledger.second\n",
            "apps/backend/src/ledger/first.py": """\
                from src.ledger.second import helper

                BASE = 10

                def over_limit(amount):
                    return amount > BASE
                """,
            "apps/backend/src/ledger/second.py": """\
                def helper():
                    return None

                from src.ledger.first import BASE
                """,
            "apps/backend/src/ledger/rule.py": "",
            "apps/backend/tests/integration/test_journey.py": """\
                import pytest
                from src.ledger.first import over_limit

                pytestmark = pytest.mark.integration

                def test_journey():
                    over_limit(50)
                """,
        },
    )
    assert code == 0
    assert json.loads(out.read_text())["total"] == {
        "caught": 1,
        "survived": 0,
        "unscored": 0,
        "scored": 1,
    }


def test_a_suite_that_is_red_without_a_mutant_stops_the_measurement(
    tmp_path: Path, capsys
) -> None:
    code, out = _measure(
        tmp_path,
        """\
        from src.ledger.rule import over_limit

        def test_wrong():
            assert over_limit(1) is True

        def test_right():
            assert over_limit(11) is True
        """,
    )
    assert code == 1 and not out.exists()
    assert "tests fail without any mutant" in capsys.readouterr().err


def test_journey_catches_are_counted_beside_the_unit_catches(tmp_path: Path) -> None:
    earlier = tmp_path / "earlier.json"
    earlier.write_text(
        json.dumps(
            {"schema_version": 1, "seed": 7, "total": {"caught": 1, "scored": 3}}
        )
    )
    code, out = _measure(
        tmp_path,
        """\
        from src.ledger.rule import both, fee, over_limit, spare, tax

        def test_limit():
            assert over_limit(10) is False
            assert over_limit(11) is True
            assert both(False) is True

        def test_the_rest_only_runs():
            fee(1)
            tax(2)
            spare(9)
        """,
        {
            "apps/backend/src/ledger/rule.py": """\
                def over_limit(amount):
                    return amount > 10

                def fee(amount):
                    return amount + 2

                def tax(amount):
                    return amount * 3

                def both(flag):
                    return not flag

                def spare(amount):
                    return amount - 5
                """,
            "apps/backend/tests/integration/test_journey.py": """\
                import pytest
                from src.ledger.rule import both, fee, over_limit, tax

                pytestmark = pytest.mark.integration

                def test_journey():
                    over_limit(50)
                    assert fee(1) == 3
                    assert tax(2) == 6
                    assert both(False) is True
                """,
        },
        ("--previous", str(earlier)),
    )
    assert code == 0
    report = json.loads(out.read_text())
    # Nine sites: `>` `10` | `+` `2` | `*` `3` | `not` | `-` `5`. The unit tests see the limit and `not`;
    # the journey sees fee, tax and `not`, runs the limit without seeing it, and never runs `spare`.
    assert report["total"] == {"caught": 3, "survived": 6, "unscored": 0, "scored": 9}
    row = {
        "caught": 5,
        "survived": 4,
        "unscored": 0,
        "scored": 9,
        "either_caught": 7,
        "either_scored": 9,
        "only_journeys": 4,
        "only_unit": 2,
    }
    assert report["journeys"]["total"] == row
    assert report["journeys"]["domains"] == {"ledger": row}
    spare = [m for m in report["mutants"] if m["line"] == 14]
    assert [(m["journeys"]["outcome"], m["journeys"]["covering"]) for m in spare] == [
        ("survived", 0)
    ] * 2
    markdown = (tmp_path / "report.md").read_text()
    assert "| total | 5 | 9 | 0 | 7 | 9 | 4 | 2 |" in markdown
    assert "| ledger | 5 | 9 | 0 | 7 | 9 | 4 | 2 |" in markdown
    assert "Earlier run (seed 7): 1 of 3 (33%)." in markdown


_STUB_CONFTEST = """\
import pytest

class _Session:
    async def commit(self):
        return None

@pytest.fixture
def db_engine():
    return None

@pytest.fixture
def patch_database_connection():
    return None

@pytest.fixture
def db():
    return _Session()
"""


def test_a_failed_books_check_is_a_catch_but_no_other_setup_or_teardown_error(
    tmp_path: Path,
) -> None:
    conftest = (ROOT / "apps/backend/tests/integration/conftest.py").read_text()
    code, out = _measure(
        tmp_path,
        """\
        from src.ledger.rule import books, drop, seed, sweep

        def test_runs():
            books(1), seed(1), sweep(1), drop(1)
        """,
        {
            "apps/backend/pytest.ini": "[pytest]\nasyncio_mode = auto\n",
            "apps/backend/src/ledger/rule.py": """\
                def books(amount):
                    return amount + 1

                def seed(amount):
                    return amount + 2

                def sweep(amount):
                    return amount + 3

                def drop(amount):
                    return amount + 4
                """,
            "apps/backend/tests/__init__.py": "",
            "apps/backend/tests/conftest.py": _STUB_CONFTEST,
            "apps/backend/tests/_support/__init__.py": "",
            "apps/backend/tests/_support/journey_invariants.py": """\
                BOOK: list = []

                async def count_posted_entries(engine):
                    return len(BOOK)

                async def journey_violations(engine):
                    if BOOK == ["lost"]:
                        raise ConnectionError("the database went away")
                    return [] if BOOK == [2] else [f"wrong_books: {BOOK}"]
                """,
            "apps/backend/tests/integration/__init__.py": "",
            # The conftest of the real journeys, run as it is, with the rules that it reads.
            "apps/backend/tests/integration/conftest.py": conftest,
            "common/testing/journey_books.py": (ROOT / "common/testing/journey_books.py").read_text(),
            "apps/backend/tests/integration/test_journey.py": """\
                import pytest
                from src.ledger.rule import books, drop, seed, sweep
                from tests._support.journey_invariants import BOOK

                pytestmark = pytest.mark.integration

                @pytest.fixture(autouse=True)
                def fresh_book():
                    BOOK.clear()

                @pytest.fixture
                def seeded():
                    assert seed(1) == 3

                @pytest.fixture
                def swept():
                    yield
                    assert sweep(1) == 4

                async def test_books():
                    BOOK.append(books(1))

                async def test_seeded(seeded):
                    BOOK.append(2)

                async def test_swept(swept):
                    BOOK.append(2)

                async def test_dropped():
                    BOOK.append(2 if drop(1) == 5 else "lost")
                """,
        },
    )
    assert code == 0
    report = json.loads(out.read_text())
    outcomes = {
        (m["line"], m["kind"]): m["journeys"]["outcome"] for m in report["mutants"]
    }
    assert outcomes == {
        (2, "arithmetic"): "caught",  # only the books check, after the journey, sees it
        (2, "off by one"): "caught",
        (
            5,
            "arithmetic",
        ): "unscored",  # setup fails; the books check then fails too, over an empty book
        (5, "off by one"): "unscored",
        (8, "arithmetic"): "unscored",  # a teardown error that is not the books check
        (8, "off by one"): "unscored",
        (
            11,
            "arithmetic",
        ): "unscored",  # the books check itself breaks: that is no verdict
        (11, "off by one"): "unscored",
    }
    assert report["total"] == {"caught": 0, "survived": 8, "unscored": 0, "scored": 8}


def test_an_unscored_suite_is_in_no_only_column() -> None:
    def verdict(domain: str, unit: str, journeys: str) -> mutation_report.Verdict:
        site = mutation_report.Site(
            domain, f"src/{domain}/a.py", "compare", 1, 0, 1, 1, "a > b", "(a >= b)"
        )
        return mutation_report.Verdict(
            site, unit, 1, journeys=mutation_report.Judgement(journeys, 1)
        )

    pairs = [
        ("caught", "caught"),
        ("caught", "survived"),
        ("survived", "caught"),
        ("unscored", "caught"),
        ("caught", "unscored"),
        ("survived", "survived"),
    ]
    verdicts = [verdict("ledger", *pair) for pair in pairs]
    verdicts += [
        verdict("pricing", "survived", "caught"),
        verdict("pricing", "unscored", "unscored"),
    ]
    facts = {"sites": 9, "covered_sites": 9, "sampled": 9}
    report = mutation_report.build_report(
        verdicts,
        {"ledger": facts, "pricing": facts},
        seed=1,
        requested=9,
        suite_tests=1,
        flaky=[],
        journey_tests=1,
        journey_flaky=[],
        seconds={"baseline": 1, "journey_baseline": 1, "total": 3},
    )

    def row(*values: int) -> dict[str, int]:
        keys = (
            "caught",
            "survived",
            "unscored",
            "scored",
            "either_caught",
            "either_scored",
            "only_journeys",
        )
        keys = (*keys, "only_unit")
        return dict(zip(keys, values, strict=True))

    assert report["journeys"]["domains"]["ledger"] == row(3, 2, 1, 5, 5, 6, 1, 1)
    assert report["journeys"]["domains"]["pricing"] == row(1, 0, 1, 1, 1, 1, 1, 0)
    assert report["journeys"]["total"] == row(4, 2, 2, 6, 6, 7, 2, 1)
    assert report["total"] == {"caught": 3, "survived": 3, "unscored": 2, "scored": 6}


def test_the_mutation_workflow_provides_the_services_of_the_integration_job() -> None:
    def job(workflow: str, name: str) -> dict:
        return yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())[
            "jobs"
        ][name]

    def step_running(steps: list[dict], text: str) -> int:
        return next(
            index for index, step in enumerate(steps) if text in step.get("run", "")
        )

    ci, report = (
        job("ci.yml", "backend-integration"),
        job("mutation-report.yml", "mutation"),
    )
    assert report["services"] == ci["services"]
    minio = [
        step
        for step in report["steps"]
        if step.get("uses") == "./.github/actions/setup-minio"
    ]
    assert [step.get("with", {}).get("step", "start") for step in minio] == [
        "start",
        "wait",
    ]
    run = step_running(report["steps"], "common.testing.mutation_report")
    assert report["steps"].index(minio[-1]) < run
    needed = dict(
        ci["steps"][step_running(ci["steps"], "pytest tests/integration")]["env"]
    )
    del needed["CI_EVENT_NAME"]
    assert needed.items() <= report["steps"][run]["env"].items()
