"""Tests for Prefect deployment registration and fail-closed statement pipeline dispatch."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.extraction.base.types import ParseJob
from src.extraction.extension import statement_pipeline

pytestmark = pytest.mark.no_db


def _parse_job(filename: str = "stmt.pdf", *, force_prefect: bool = False) -> ParseJob:
    return ParseJob(
        statement_id=uuid4(),
        run_id=uuid4(),
        filename=filename,
        institution="DBS",
        user_id=uuid4(),
        account_id=None,
        file_hash="abc",
        storage_key=f"statements/{filename}",
        request_id="req-1",
        force_prefect=force_prefect,
    )


async def test_prefect_api_url_fails_closed_for_parse_and_classify(monkeypatch: pytest.MonkeyPatch) -> None:
    """When PREFECT_API_URL is set, Prefect dispatch errors must fail closed instead of falling back in-process."""
    import prefect.deployments as prefect_deployments

    monkeypatch.setattr(statement_pipeline.settings, "prefect_api_url", "http://prefect:4200/api")
    monkeypatch.setattr(prefect_deployments, "run_deployment", AsyncMock(side_effect=RuntimeError("prefect down")))

    factory = MagicMock()
    with pytest.raises(RuntimeError, match="prefect down"):
        await statement_pipeline.submit_parse_pipeline(job=_parse_job(), content=b"pdf", use_case_factory=factory)
    factory.assert_not_called()

    create_task_called = False
    orig_create_task = asyncio.create_task

    def guarded_create_task(coro, *args, **kwargs):
        nonlocal create_task_called
        create_task_called = True
        return orig_create_task(coro, *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_task", guarded_create_task)
    with pytest.raises(RuntimeError, match="prefect down"):
        await statement_pipeline.submit_classify_run(
            uuid4(), session_maker=MagicMock(), posting_dependencies=MagicMock()
        )
    assert create_task_called is False


async def test_csv_parse_runs_in_process_when_prefect_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deterministic CSV uploads run in-process without calling Prefect even when PREFECT_API_URL is set."""
    import prefect.deployments as prefect_deployments

    monkeypatch.setattr(statement_pipeline.settings, "prefect_api_url", "http://prefect:4200/api")
    run_deployment_mock = AsyncMock(side_effect=AssertionError("CSV parse must not submit to Prefect"))
    monkeypatch.setattr(prefect_deployments, "run_deployment", run_deployment_mock)

    logger_info_calls: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        statement_pipeline.logger,
        "info",
        lambda event, **kwargs: logger_info_calls.append((event, kwargs)),
    )

    use_case = MagicMock()
    use_case.execute = AsyncMock(return_value=None)
    factory = MagicMock(return_value=use_case)

    csv_job = _parse_job(filename="Statement.CSV")
    assert csv_job.force_prefect is False
    task = await statement_pipeline.submit_parse_pipeline(
        job=csv_job,
        content=b"date,description,amount\n",
        use_case_factory=factory,
    )
    assert isinstance(task, asyncio.Task)
    await task

    factory.assert_called_once()
    use_case.execute.assert_awaited_once_with(csv_job, content=b"date,description,amount\n")
    run_deployment_mock.assert_not_called()
    assert any(event == "statement.parse.submitted_in_process" for event, _ in logger_info_calls)


async def test_csv_parse_with_force_prefect_dispatches_to_prefect(monkeypatch: pytest.MonkeyPatch) -> None:
    """Explicit force_prefect=True dispatches deterministic CSV reruns to Prefect instead of running in-process."""
    import prefect.deployments as prefect_deployments

    monkeypatch.setattr(statement_pipeline.settings, "prefect_api_url", "http://prefect:4200/api")
    run_deployment_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(prefect_deployments, "run_deployment", run_deployment_mock)

    logger_info_calls: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        statement_pipeline.logger,
        "info",
        lambda event, **kwargs: logger_info_calls.append((event, kwargs)),
    )

    factory = MagicMock()
    forced_csv_job = _parse_job(filename="Statement.CSV", force_prefect=True)
    task = await statement_pipeline.submit_parse_pipeline(
        job=forced_csv_job,
        content=b"date,description,amount\n",
        use_case_factory=factory,
    )

    assert task is None
    factory.assert_not_called()
    run_deployment_mock.assert_awaited_once_with(
        name=statement_pipeline.PARSE_DEPLOYMENT,
        parameters={"job": forced_csv_job.to_prefect_params()},
        timeout=0,
    )
    assert any(event == "statement.parse.submitted_to_prefect" for event, _ in logger_info_calls)


def test_register_prefect_deployment_registers_all_pool_flows(monkeypatch: pytest.MonkeyPatch) -> None:
    """register_prefect_deployment deploys 5 core flows everywhere and adds staging-db-hygiene in staging."""
    import scripts.register_prefect_deployment as reg

    monkeypatch.setattr(reg, "_ensure_work_pool_exists", AsyncMock())
    registered: list[tuple[str, str, dict[str, object]]] = []

    class _FakeFlow:
        def from_source(self, *, source: str, entrypoint: str):
            def _deploy(**kwargs):
                registered.append((kwargs["name"], kwargs["work_pool_name"], kwargs))

            return type("_Deployable", (), {"deploy": staticmethod(_deploy)})()

    import src.statement_flow as sf

    for attr in (
        "parse_statement_flow",
        "classify_statement_flow",
        "market_data_sync_flow",
        "storage_sweep_flow",
        "parsing_supervisor_reap_flow",
        "staging_db_hygiene_flow",
    ):
        monkeypatch.setattr(sf, attr, _FakeFlow())

    monkeypatch.setenv("ENVIRONMENT", "production")
    assert reg.main() == 0
    assert [name for name, _, _ in registered] == [
        "parse-statement",
        "classify-statement",
        "market-data-sync",
        "storage-sweep",
        "parsing-supervisor-reap",
    ]
    assert all(pool == "finance-report" for _, pool, _ in registered)
    reap_entry = next(kwargs for name, _, kwargs in registered if name == "parsing-supervisor-reap")
    assert reap_entry["interval"] == 300

    registered.clear()
    monkeypatch.setenv("ENVIRONMENT", "staging")
    assert reg.main() == 0
    assert "staging-db-hygiene" in [name for name, _, _ in registered]


def test_prefect_flow_retry_policy_protects_parse_from_double_retry() -> None:
    """parse_statement_flow keeps retries=0 (#2994); idempotent non-parse flows allow bounded retries=2."""
    import src.statement_flow as sf

    assert sf.parse_statement_flow.retries == 0
    for flow_obj in (
        sf.classify_statement_flow,
        sf.market_data_sync_flow,
        sf.storage_sweep_flow,
        sf.parsing_supervisor_reap_flow,
        sf.staging_db_hygiene_flow,
    ):
        assert flow_obj.retries == 2
