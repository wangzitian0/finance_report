"""The test-board tools, exercised on small fixture trees.

Nothing here asserts a fact about this repository's tests: those are shown on the
board, which does not gate.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from common.testing import (
    mutation_probe,
    mutation_report,
    test_inventory,
    uc_report,
)
import io  # noqa: E402
import zipfile  # noqa: E402
from datetime import UTC, datetime  # noqa: E402
from common.testing import board_baseline  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def _write(root: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")


# --- a fixture repository ---------------------------------------------------

_COMMANDS = """\
pytest tests -n auto -m "not e2e and not integration" --ignore=tests/integration --ignore=tests/schema_migrations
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


# --- false-green counters ---------------------------------------------------


# --- CI steps ---------------------------------------------------------------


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
        _zip({"uc_report.json": "{}", "../escape": "x"}),
    )
    out = tmp_path / "out"
    argv = ["--repo", "o/r", "--out-dir", str(out), "--current-run", "9"]
    assert board_baseline.main(argv, fetch, now=datetime(2026, 5, 13, tzinfo=UTC)) == 0
    said = capsys.readouterr().out
    assert (
        "main at 6abcdef0, 12 days old (run 6 of 2026-05-01T00:00:00Z; uc_report.json)"
        in said
    )
    assert [p.name for p in out.iterdir()] == ["uc_report.json"]
    assert not (tmp_path / "escape").exists()


# --- mutation sample --------------------------------------------------------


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
