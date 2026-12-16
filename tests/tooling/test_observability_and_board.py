"""OpenPanel CLI payloads and fail-closed L3 invariant_core JUnit aggregation."""

from __future__ import annotations

import argparse
import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.observability import openpanel_query as op_cli  # noqa: E402


def test_openpanel_query_cli_payloads_security_and_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = op_cli.build_parser()
    assert isinstance(parser, argparse.ArgumentParser)
    with pytest.raises(SystemExit) as help_exc:
        parser.parse_args(["--help"])
    assert help_exc.value.code == 0
    assert "--api-key" not in parser.format_help()

    assert op_cli.resolve_api_key({"OPENPANEL_API_KEY": "abc"}) == "abc"
    with pytest.raises(SystemExit):
        op_cli.resolve_api_key({})

    events_ns = argparse.Namespace(
        command="events", env="staging", limit=50, event="upload_clicked", api_url=None
    )
    assert op_cli.build_payload(events_ns) == {
        "event": "upload_clicked",
        "limit": 50,
        "filters": [
            {"name": "deployment_environment", "operator": "is", "value": ["staging"]}
        ],
    }
    funnel_ns = argparse.Namespace(
        command="funnel", env=None, limit=10, steps="a, b , ,c", api_url=None
    )
    funnel_payload = op_cli.build_payload(funnel_ns)
    assert (
        funnel_payload["steps"] == ["a", "b", "c"] and "filters" not in funnel_payload
    )

    monkeypatch.setenv("OPENPANEL_API_KEY", "secret-key")
    captured: dict[str, object] = {}

    def _fake_transport(
        url: str, key: str, payload: dict[str, object]
    ) -> dict[str, object]:
        captured.update({"url": url, "key": key, "payload": payload})
        return {"ok": True}

    run_ns = argparse.Namespace(
        command="events",
        env="production",
        limit=5,
        event=None,
        api_url="https://op.example/api/",
    )
    assert op_cli.run(run_ns, transport=_fake_transport) == {"ok": True}
    assert (
        captured["url"] == "https://op.example/api/events"
        and captured["key"] == "secret-key"
    )

    monkeypatch.delenv("OPENPANEL_API_URL", raising=False)
    assert op_cli.resolve_api_url(None) == op_cli.DEFAULT_API_URL
    monkeypatch.setenv("OPENPANEL_API_URL", "https://env.example/api")
    assert op_cli.resolve_api_url(None) == "https://env.example/api"
    assert (
        op_cli.resolve_api_url("https://flag.example/api") == "https://flag.example/api"
    )
    assert (
        op_cli.resolve_api_url("http://localhost:3000/api")
        == "http://localhost:3000/api"
    )
    assert op_cli.resolve_api_url("http://127.0.0.1/api") == "http://127.0.0.1/api"
    for bad_url in ("http://op.example.com/api", "ftp://op.example.com/api"):
        with pytest.raises(SystemExit):
            op_cli.resolve_api_url(bad_url)

    monkeypatch.setattr(
        op_cli, "post_json", lambda url, key, payload: {"events": [], "url": url}
    )
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert op_cli.main(["--env", "staging", "events"]) == 0
    assert json.loads(out.getvalue())["url"].endswith("/events")

    def _boom(url: str, key: str, payload: dict[str, object]) -> dict[str, object]:
        raise urllib.error.URLError("down")

    monkeypatch.setattr(op_cli, "post_json", _boom)
    err = io.StringIO()
    monkeypatch.setattr("sys.stderr", err)
    assert op_cli.main(["funnel", "--steps", "a,b"]) == 1 and "failed" in err.getvalue()

    preset_ns = argparse.Namespace(
        command="funnel",
        env="production",
        limit=100,
        steps=None,
        preset="core-funnel",
        api_url=None,
    )
    assert op_cli.build_payload(preset_ns)["steps"] == [
        "upload_started",
        "upload_succeeded",
        "review_approved",
        "report_generated",
    ]
    with pytest.raises(SystemExit):
        op_cli.resolve_funnel_steps(argparse.Namespace(steps="only_one", preset=None))
    with pytest.raises(SystemExit):
        op_cli.resolve_funnel_steps(
            argparse.Namespace(steps=None, preset="unknown-preset")
        )

    monkeypatch.setattr(
        op_cli,
        "post_json",
        lambda url, key, payload: {
            "steps": [
                {"event": "upload_started", "count": 20},
                {"event": "upload_succeeded", "count": 15},
                {"event": "review_approved", "count": 12},
                {"event": "report_generated", "count": 10},
            ]
        },
    )
    out_md = io.StringIO()
    monkeypatch.setattr("sys.stdout", out_md)
    assert (
        op_cli.main(
            [
                "--env",
                "production",
                "--format",
                "markdown",
                "funnel",
                "--preset",
                "core-funnel",
            ]
        )
        == 0
    )
    md = out_md.getvalue()
    assert "### OpenPanel Funnel Summary (production)" in md
    assert "| 1 | `upload_started` | 20 | 100.0% |" in md
    assert "| 4 | `report_generated` | 10 | 50.0% |" in md

    out_events = io.StringIO()
    monkeypatch.setattr("sys.stdout", out_events)
    monkeypatch.setattr(
        op_cli,
        "post_json",
        lambda url, key, payload: {"events": [{"id": 1}, {"id": 2}]},
    )
    assert op_cli.main(["--env", "staging", "--format", "markdown", "events"]) == 0
    assert "Total returned: 2" in out_events.getvalue()
    assert "| 1 |" not in op_cli.format_markdown_summary(
        {"steps": ["not-a-dict"]}, command="funnel"
    )
    assert "(no funnel steps returned)" in op_cli.format_markdown_summary(
        {"steps": []}, command="funnel"
    )


def test_invariant_core_junit_aggregation_and_fail_closed(
    tmp_path: Path,
) -> None:
    """invariant_core aggregates JUnit XML across lanes and fails closed on misses, skips, or corrupt XML."""
    from common.testing import invariant_core

    junit_dir = tmp_path / "junit"
    junit_dir.mkdir()
    (junit_dir / "backend-shard-1.xml").write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" tests="4" failures="0" errors="0" skipped="0">
    <testcase classname="tests.ledger.test_accounting_equation" name="test_a" time="0.1" />
    <testcase classname="tests.ledger.test_accounting_equation.Suite" name="test_b" time="0.1" />
    <testcase classname="tests.reporting.test_report_integrity" name="test_c" time="0.1" />
    <testcase classname="tests.api.test_unrelated" name="test_d" time="0.1"><failure message="boom" /></testcase>
  </testsuite>
</testsuites>
""",
        encoding="utf-8",
    )
    (junit_dir / "vitest-junit.xml").write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="src/__tests__/auth.test.ts" tests="2" failures="0" errors="0" skipped="0">
    <testcase classname="src/__tests__/auth.test.ts" name="auth" time="0.01" />
    <testcase classname="src/__tests__/unrelated.test.ts" name="other" time="0.01"><failure message="ignored" /></testcase>
  </testsuite>
</testsuites>
""",
        encoding="utf-8",
    )
    ic_json = tmp_path / "invariant-core-summary.json"
    assert (
        invariant_core.main(
            ["--junit-dir", str(junit_dir), "--output", str(ic_json), "--fail-on-error"]
        )
        == 0
    )
    ic_summary = json.loads(ic_json.read_text(encoding="utf-8"))
    assert ic_summary["passed"] == 4
    assert ic_summary["failed"] == 0
    assert ic_summary["skipped"] == 0
    assert ic_summary["errors"] == 0
    assert ic_summary["files_covered"] == [
        "src/__tests__/auth.test.ts",
        "tests/ledger/test_accounting_equation.py",
        "tests/reporting/test_report_integrity.py",
    ]
    # Missing expected lane fails closed with missing_files populated
    assert (
        invariant_core.main(
            [
                "--junit-dir",
                str(junit_dir),
                "--output",
                str(tmp_path / "ic-missing-lane.json"),
                "--expect-lane",
                "schema-migrations",
                "--fail-on-error",
            ]
        )
        == 1
    )
    missing_sum = json.loads(
        (tmp_path / "ic-missing-lane.json").read_text(encoding="utf-8")
    )
    assert missing_sum["missing_files"] == [
        "tests/schema_migrations/test_trigger_function_drift.py"
    ]

    # Adding schema-migrations JUnit XML satisfies --expect-lane schema-migrations
    (junit_dir / "schema-migrations.xml").write_text(
        '<testsuite tests="1"><testcase classname="tests.schema_migrations.test_trigger_function_drift" name="test_trig"/></testsuite>',
        encoding="utf-8",
    )
    assert (
        invariant_core.main(
            [
                "--junit-dir",
                str(junit_dir),
                "--output",
                str(tmp_path / "ic-lane-ok.json"),
                "--expect-lane",
                "schema-migrations",
                "--fail-on-error",
            ]
        )
        == 0
    )

    # Skipped invariant_core test fails closed
    (junit_dir / "vitest-skip.xml").write_text(
        '<testsuites><testsuite name="src/__tests__/middleware.test.ts" tests="1" skipped="1"><testcase classname="src/__tests__/middleware.test.ts" name="mw"><skipped message="skip"/></testcase></testsuite></testsuites>',
        encoding="utf-8",
    )
    assert (
        invariant_core.main(
            [
                "--junit-dir",
                str(junit_dir),
                "--output",
                str(tmp_path / "ic-skip.json"),
                "--fail-on-error",
            ]
        )
        == 1
    )
    assert (
        json.loads((tmp_path / "ic-skip.json").read_text(encoding="utf-8"))["ok"]
        is False
    )

    # Corrupt XML fails closed
    (junit_dir / "corrupt.xml").write_text("<not-closed", encoding="utf-8")
    assert (
        invariant_core.main(
            [
                "--junit-dir",
                str(junit_dir),
                "--output",
                str(tmp_path / "ic-corrupt.json"),
                "--fail-on-error",
            ]
        )
        == 1
    )
    (junit_dir / "vitest-skip.xml").unlink()
    (junit_dir / "corrupt.xml").unlink()

    (junit_dir / "vitest-fail.xml").write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="src/lib/audit/money/money.conformance.test.ts" tests="1" failures="1">
    <testcase classname="src/lib/audit/money/money.conformance.test.ts" name="money" time="0.01"><failure message="drift" /></testcase>
  </testsuite>
</testsuites>
""",
        encoding="utf-8",
    )
    assert (
        invariant_core.main(
            [
                "--junit-dir",
                str(junit_dir),
                "--output",
                str(tmp_path / "invariant-core-fail.json"),
                "--fail-on-error",
            ]
        )
        == 1
    )


def test_openpanel_analytics_ssot_events_are_emitted_in_apps() -> None:
    """Every custom event declared in openpanel_analytics.json matches frontend/backend emitters (#3428)."""
    contract = json.loads(
        (ROOT / "common/observability/data/openpanel_analytics.json").read_text(
            encoding="utf-8"
        )
    )
    assert contract["events_board"]["breakdown"] == "deployment_environment"
    declared = set(contract["events_board"]["events"])
    for funnel in contract["funnels"]:
        declared.update(funnel["steps"])
    custom_events = declared - {"screen_view"}

    analytics_ts = (
        ROOT / "apps/frontend/src/lib/observability/analytics.ts"
    ).read_text(encoding="utf-8")
    backend_text = "\n".join(
        p.read_text(encoding="utf-8")
        for p in (ROOT / "apps/backend/src").rglob("*.py")
    )
    frontend_text = "\n".join(
        p.read_text(encoding="utf-8")
        for p in (ROOT / "apps/frontend/src").rglob("*.ts*")
        if "__tests__" not in p.parts
    )
    for event_name in sorted(custom_events):
        in_fe = f'"{event_name}"' in analytics_ts and (
            event_name in frontend_text
        )
        in_be = f'"{event_name}"' in backend_text
        assert in_fe or in_be, (
            f"Declared OpenPanel event {event_name!r} is missing from apps/"
        )
