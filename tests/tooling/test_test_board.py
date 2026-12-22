"""The test board: inventory, user-case proof, false-green shapes, mutation sample."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from common.testing import (
    board_baseline,
    board_io,
    false_green,
    mutation_probe,
    mutation_report,
    test_inventory,
    uc_report,
)
from common.testing.test_inventory import InventoryError

ROOT = Path(__file__).resolve().parents[2]


def _source(text: str) -> str:
    return textwrap.dedent(text)


def _write(root: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_source(text), encoding="utf-8")


# --- inventory --------------------------------------------------------------


def test_scan_reads_layers_and_user_case_claims() -> None:
    backend = test_inventory.scan_source(
        "apps/backend/tests/ledger/test_x.py",
        _source(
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
    assert [(n.qualname, n.layer, n.uc_ids) for n in backend] == [
        ("test_pure", "unit", ()),
        ("test_through_a_fixture", "api", ("UC-01", "UC-02")),
        ("TestGroup::test_method", "unit", ("UC-03", "UC-04", "UC-05")),
    ]
    e2e = test_inventory.scan_source(
        "tests/e2e/test_x.py",
        "async def test_ui(page):\n    pass\nasync def test_http():\n    pass\n",
    )
    assert [n.layer for n in e2e] == ["browser", "api"]
    for path, layer in (
        ("apps/backend/tests/integration/test_x.py", "integration"),
        ("tests/tooling/test_x.py", "tooling"),
    ):
        [node] = test_inventory.scan_source(path, "def test_a(client):\n    pass\n")
        assert node.layer == layer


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
def test_a_claim_the_scan_can_not_read_is_an_error(source: str) -> None:
    with pytest.raises(InventoryError):
        test_inventory.scan_source("apps/backend/tests/test_x.py", source)


def test_stages_follow_markers_and_a_skip_means_no_stage() -> None:
    plan = test_inventory.StagePlan(
        frozenset(test_inventory.CI_STAGE_ANCHORS),
        (("preview.post", frozenset({"tests/e2e/test_x.py"}), "e2e and not llm"),),
    )
    nodes = test_inventory.scan_source(
        "tests/e2e/test_x.py",
        _source(
            """
            import pytest

            @pytest.mark.e2e
            def test_selected():
                pass

            @pytest.mark.e2e
            @pytest.mark.llm
            def test_filtered_out():
                pass

            @pytest.mark.e2e
            @pytest.mark.skip(reason="later")
            def test_skipped():
                pass
            """
        ),
    )
    assert [n.stages for n in test_inventory.with_stages(nodes, plan)] == [
        ("preview.post",),
        (),
        (),
    ]
    backend = test_inventory.scan_source(
        "apps/backend/tests/test_x.py",
        "import pytest\n@pytest.mark.integration\ndef test_a():\n    pass\n",
    )
    assert plan.stages_for(backend[0]) == ()


def test_a_ci_command_that_is_gone_stops_the_scan(tmp_path: Path) -> None:
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    _write(tmp_path, {"runtime-hooks.manifest.json": '{"checks": []}'})
    _write(tmp_path, {".github/workflows/ci.yml": "x"})
    (tmp_path / ".github/workflows/ci.yml").write_text(
        ci.replace("pytest tests/integration", "pytest tests/nothing"), encoding="utf-8"
    )
    with pytest.raises(InventoryError, match="ci/backend-integration"):
        test_inventory.load_stage_plan(tmp_path)


def test_every_python_test_file_is_under_a_scanned_root() -> None:
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "test_*.py", "*/test_*.py"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    outside = {p for p in listed if not p.startswith(tuple(f"{r}/" for r in test_inventory.TEST_ROOTS))}
    # Modules of the tooling itself that only look like test files.
    assert outside == {
        "common/testing/test_inventory.py",
        "common/testing/test_selection.py",
        "common/testing/test_timing.py",
    }


# --- user-case report -------------------------------------------------------


def _case(uc_id: str, level: str = "core") -> uc_report.UserCase:
    return uc_report.UserCase(uc_id, f"Case {uc_id}", level, "ledger")


def _node(layer: str, ucs: tuple[str, ...], stages: tuple[str, ...], name: str = "") -> test_inventory.TestNode:
    return test_inventory.TestNode("t.py", name or f"test_{layer}", 1, layer, frozenset(), ucs, stages)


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
    assert report["layer_counts"]["browser"] == {
        "test_functions": 2,
        "pre_merge": 0,
        "post_merge_only": 2,
        "no_stage": 0,
    }


@pytest.mark.parametrize(
    ("node", "message"),
    [
        (_node("unit", ("UC-77",), ("ci/backend",)), "unknown user case id 'UC-77'"),
        (_node("tooling", ("UC-01",), ("ci/tooling",)), "does not exercise the product"),
    ],
)
def test_a_claim_that_can_not_be_proof_is_an_error(node, message: str) -> None:
    with pytest.raises(InventoryError, match=message):
        uc_report.build_report([_case("UC-01")], [node])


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
def test_a_broken_registry_is_an_error(tmp_path: Path, entry: str) -> None:
    path = tmp_path / "cases.yaml"
    path.write_text(f"user_cases:\n- {entry}\n", encoding="utf-8")
    with pytest.raises(InventoryError):
        uc_report.load_registry(path)


def test_the_repository_registry_and_claims_are_readable() -> None:
    cases = uc_report.load_registry(ROOT / uc_report.REGISTRY)
    assert [c.id for c in cases] == [f"UC-{n:02d}" for n in range(1, 51)]
    # Raises on an unknown id or a claim on a tooling test; no count is required.
    report = uc_report.build_report(cases, test_inventory.build_inventory(ROOT))
    assert set(report["use_cases"]) == {c.id for c in cases}


def test_delta_shows_what_changed_and_says_when_there_is_no_baseline(tmp_path: Path) -> None:
    cases = [_case("UC-01")]
    before = uc_report.build_report(cases, [_node("unit", ("UC-01",), ("ci/backend",))])
    after = uc_report.build_report(
        cases,
        [
            _node("unit", ("UC-01",), ("ci/backend",)),
            _node("api", ("UC-01",), ("ci/backend",)),
        ],
    )
    text = uc_report.render_delta(after, before, "")
    assert "UC-01 strongest pre-merge proof: unit -> api" in text
    assert "api test functions: 1 (+1)" in text

    previous, note = board_io.load_previous(None, uc_report.SCHEMA_VERSION)
    assert previous is None
    assert "no baseline" in uc_report.render_delta(after, previous, note)

    stale = tmp_path / "stale.json"
    stale.write_text(json.dumps({**before, "schema_version": 0}), encoding="utf-8")
    previous, note = board_io.load_previous(stale, uc_report.SCHEMA_VERSION)
    assert previous is None and "no comparable baseline" in note
    with pytest.raises(FileNotFoundError):
        board_io.load_previous(tmp_path / "absent.json", uc_report.SCHEMA_VERSION)


# --- false-green counters ---------------------------------------------------


def _lines(path: str, source: str, counter: str) -> list[int]:
    found = false_green.scan_source(path, _source(source))[counter]
    return [int(place.rsplit(":", 1)[1]) for place in found]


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
    assert _lines("tests/e2e/test_a.py", source, "assertions_under_if_without_else") == [4, 6, 8, 17]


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
    assert _lines("tests/e2e/test_a.py", source, "all_without_size_assertion") == [3, 4, 8]


def test_lists_e2e_tests_that_no_stage_runs() -> None:
    nodes = [
        test_inventory.TestNode("tests/e2e/test_a.py", "test_run", 1, "api", frozenset(), (), ("preview.post",)),
        test_inventory.TestNode("tests/e2e/test_a.py", "test_orphan", 2, "api", frozenset(), ()),
        test_inventory.TestNode("apps/backend/tests/test_b.py", "test_b", 1, "unit", frozenset(), ()),
    ]
    report = false_green.build_report(ROOT, nodes)
    assert report["counters"]["e2e_tests_no_stage_runs"] == {
        "count": 1,
        "locations": ["tests/e2e/test_a.py::test_orphan"],
    }


# --- CI wiring --------------------------------------------------------------


def _ci_step(name: str) -> str:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text("utf-8"))
    [step] = [s for s in workflow["jobs"]["tooling"]["steps"] if s.get("name") == name]
    return step["run"]


def _run_report_step(runner_temp: Path) -> str:
    summary = runner_temp / "summary.md"
    summary.unlink(missing_ok=True)
    subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", _ci_step("Report the test board")],
        cwd=ROOT,
        check=True,
        env={**os.environ, "RUNNER_TEMP": str(runner_temp), "GITHUB_STEP_SUMMARY": str(summary)},
    )
    return summary.read_text(encoding="utf-8")


def test_the_ci_step_writes_the_board_and_compares_with_the_baseline(tmp_path: Path) -> None:
    first = _run_report_step(tmp_path)
    assert "# User case proof" in first and "# Shapes that can pass without proof" in first
    assert first.count("no baseline") == 2
    reports = tmp_path / "test-board"
    baseline = tmp_path / "test-board-main"
    baseline.mkdir()
    earlier = json.loads((reports / "false_green.json").read_text())
    earlier["counters"]["status_in_set_assertions"]["count"] -= 3
    (baseline / "false_green.json").write_text(json.dumps(earlier))
    (baseline / "uc_report.json").write_text((reports / "uc_report.json").read_text())

    second = _run_report_step(tmp_path)
    assert "no baseline" not in second
    assert "| status_in_set_assertions | " in second and "| +3 |" in second
    assert "covered_pre_merge:" in second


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
            return json.dumps({"workflow_runs": [{"id": i} for i in artifacts]}).encode()
        if path.endswith("/zip"):
            return archive
        run_id = int(path.split("/runs/")[1].split("/")[0])
        return json.dumps({"artifacts": artifacts[run_id]}).encode()

    return fetch


def _artifact(artifact_id: int, expired: bool = False) -> dict:
    return {"id": artifact_id, "name": "test-board", "expired": expired}


def test_baseline_is_the_newest_earlier_main_run_that_kept_one(tmp_path: Path) -> None:
    fetch = _fetch(
        {9: [_artifact(900)], 8: [], 7: [_artifact(700, expired=True)], 6: [_artifact(600)]},
        _zip({"uc_report.json": "{}", "../escape": "x"}),
    )
    assert board_baseline.find_artifact_id(fetch, "o/r", current_run="9") == 600
    out = tmp_path / "out"
    assert board_baseline.main(["--repo", "o/r", "--out-dir", str(out), "--current-run", "9"], fetch) == 0
    assert [p.name for p in out.iterdir()] == ["uc_report.json"]
    assert not (tmp_path / "escape").exists()


def test_no_baseline_is_said_and_a_failing_call_is_not_no_baseline(tmp_path: Path, capsys) -> None:
    out = tmp_path / "out"
    assert board_baseline.main(["--repo", "o/r", "--out-dir", str(out)], _fetch({1: []})) == 0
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
    assert mutation_report.apply(source, compare) == source.replace(b"a >= b", b"(a > b)")


def test_the_sample_depends_only_on_the_seed_and_the_domain() -> None:
    body = "".join(f"def f{n}(a):\n    return a + {n}\n" for n in range(20))
    sites = mutation_report.sites_in("ledger", "src/ledger/many.py", body)
    source = {"src/ledger/many.py": body.encode()}

    def draw(seed: int, domain: str = "ledger", uncovered: tuple[int, str] | None = None) -> list[tuple[int, str]]:
        picked = mutation_report.sample(sites, 5, seed, domain, source, lambda s: (s.line, s.kind) != uncovered)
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
    ("code", "failed", "outcome"),
    [
        (0, [], "survived"),
        (1, ["t::a"], "caught"),
        (1, [], "unscored"),
        (2, [], "unscored"),
        (4, [], "unscored"),
        (None, [], "unscored"),
    ],
)
def test_only_a_failed_test_counts_as_caught(code, failed, outcome: str) -> None:
    assert mutation_report.classify(code, failed)[0] == outcome


def test_a_catch_by_a_test_that_fails_anyway_is_not_counted() -> None:
    site = mutation_report.sites_in("ledger", "src/ledger/rule.py", _MODULE)[0]
    verdicts = [
        mutation_report.Verdict(site, "caught", 1, failed=["t::always_red"]),
        mutation_report.Verdict(site, "caught", 2, failed=["t::always_red", "t::real"]),
        mutation_report.Verdict(site, "survived", 1),
    ]
    mutation_report.void_unreliable(verdicts, ["t::always_red"])
    assert [v.outcome for v in verdicts] == ["unscored", "caught", "survived"]


def test_the_probe_stops_a_run_that_imports_src_from_elsewhere(tmp_path: Path, monkeypatch) -> None:
    imported = SimpleNamespace(__file__=str(tmp_path / "checkout/src/__init__.py"))
    monkeypatch.setitem(sys.modules, "src", imported)
    monkeypatch.setenv("MUTATION_SOURCE_ROOT", str(tmp_path / "checkout"))
    mutation_probe.pytest_configure(None)
    monkeypatch.setenv("MUTATION_SOURCE_ROOT", str(tmp_path / "copy"))
    with pytest.raises(pytest.UsageError, match="not from the scratch copy"):
        mutation_probe.pytest_configure(None)


def _mutation_repo(root: Path, test_body: str) -> None:
    _write(
        root,
        {
            "common/__init__.py": "",
            "common/testing/__init__.py": "",
            "common/testing/mutation_probe.py": (ROOT / "common/testing/mutation_probe.py").read_text(),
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
        },
    )
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)


def _run_mutation(root: Path, tmp_path: Path) -> tuple[int, Path]:
    out = tmp_path / "report.json"
    code = mutation_report.main(
        [
            "--root",
            str(root),
            "--per-domain",
            "10",
            "--domains",
            "ledger",
            "--workers",
            "2",
            "--work-dir",
            str(tmp_path / "work"),
            "--json",
            str(out),
            "--markdown",
            str(tmp_path / "report.md"),
        ]
    )
    return code, out


def _add_recorded_baseline(root: Path) -> None:
    target = root / mutation_report.BASELINE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text((ROOT / mutation_report.BASELINE).read_text())


def test_a_mutant_the_tests_check_is_caught_and_an_unchecked_one_survives(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _mutation_repo(
        root,
        """\
        from src.ledger.rule import fee, over_limit

        def test_limit():
            assert over_limit(10) is False
            assert over_limit(11) is True

        def test_fee_runs():
            assert fee(1)
        """,
    )
    _add_recorded_baseline(root)
    original = (root / "apps/backend/src/ledger/rule.py").read_bytes()
    code, out = _run_mutation(root, tmp_path)
    assert code == 0
    report = json.loads(out.read_text())
    # `>`, `10` and `2` and `+`: the limit test sees the first two, nothing sees the fee.
    assert report["total"] == {"caught": 2, "survived": 2, "unscored": 0, "scored": 4}
    assert {(item["line"], item["kind"]) for item in report["not_caught"]} == {
        (5, "arithmetic"),
        (5, "off by one"),
    }
    assert (root / "apps/backend/src/ledger/rule.py").read_bytes() == original
    assert "Recorded baseline" in (tmp_path / "report.md").read_text()


def test_a_module_that_imports_only_in_the_application_order_is_measured(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _mutation_repo(
        root,
        """\
        from src.ledger.first import over_limit

        def test_limit():
            assert over_limit(10) is False
        """,
    )
    _write(
        root,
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
        },
    )
    _add_recorded_baseline(root)
    code, out = _run_mutation(root, tmp_path)
    assert code == 0
    assert json.loads(out.read_text())["total"] == {"caught": 1, "survived": 0, "unscored": 0, "scored": 1}


@pytest.mark.parametrize(
    ("output", "reason"),
    [
        ("+++++ Timeout +++++", "per-test timeout"),
        ("E   ImportError: cannot import name 'x'", "ImportError: cannot import name 'x'"),
    ],
)
def test_an_unscored_run_says_why(output: str, reason: str) -> None:
    outcome, why = mutation_report.classify(1, [], output)
    assert outcome == "unscored" and reason in why


def test_a_suite_that_is_red_without_a_mutant_stops_the_measurement(tmp_path: Path, capsys) -> None:
    root = tmp_path / "repo"
    _mutation_repo(
        root,
        """\
        from src.ledger.rule import over_limit

        def test_wrong():
            assert over_limit(1) is True

        def test_right():
            assert over_limit(11) is True
        """,
    )
    _add_recorded_baseline(root)
    code, out = _run_mutation(root, tmp_path)
    assert code == 1 and not out.exists()
    assert "tests fail without any mutant" in capsys.readouterr().err
