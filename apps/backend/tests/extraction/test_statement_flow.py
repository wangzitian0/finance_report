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
