"""Deterministic non-LLM Prefect worker task execution smoke check for staging.post."""

from __future__ import annotations

import asyncio
import time
import uuid

import httpx
import pytest

from tests.e2e._journey_helpers import (
    api_url,
    e2e_tls_verify,
    get_json,
    post_json,
    upload_statement,
    wait_for_no_active_statement_runs,
)

WORKER_SMOKE_TIMEOUT_SECONDS = 20.0
_PARSED_STATUSES = frozenset({"parsed", "review_pending", "approved"})
_TERMINAL_FAILURE_STATES = frozenset({"failed", "cancelled"})


@pytest.mark.e2e
@pytest.mark.critical
async def test_staging_deterministic_prefect_worker_smoke(
    auth_headers_unique: dict[str, str],
) -> None:
    """Prove S3/DB roundtrip and Prefect worker task pickup/execution in <15s with zero LLM calls."""
    run_token = uuid.uuid4().hex[:12]
    csv_bytes = (
        "Date,Description,Amount,Currency\n"
        f"2026-05-02,Worker Smoke {run_token},100.00,SGD\n"
    ).encode("utf-8")
    async with httpx.AsyncClient(
        headers=auth_headers_unique,
        verify=e2e_tls_verify(),
        timeout=15.0,
    ) as client:
        statement_id = await upload_statement(
            client,
            filename="worker-smoke.csv",
            content=csv_bytes,
            content_type="text/csv",
            institution="Generic Worker Smoke",
        )
        parse_deadline = time.monotonic() + 10.0
        statement: dict[str, object] = {}
        while time.monotonic() < parse_deadline:
            statement = await get_json(client, f"/statements/{statement_id}")
            if str(statement.get("status") or "") in _PARSED_STATUSES:
                break
            assert str(statement.get("status") or "") not in {"rejected", "failed"}, (
                f"CSV statement parse failed: {statement}"
            )
            await asyncio.sleep(0.5)
        else:
            raise AssertionError(
                f"CSV statement {statement_id} did not reach parsed state within 10s: {statement}"
            )

        await wait_for_no_active_statement_runs(
            client, statement_id, timeout_seconds=10.0, poll_seconds=0.5
        )

        doc_resp = await client.get(api_url(f"/statements/{statement_id}/document"))
        assert doc_resp.status_code == 200 and doc_resp.content == csv_bytes, (
            f"S3 document readback mismatch: status={doc_resp.status_code} len={len(doc_resp.content)}"
        )

        classify_run = await post_json(
            client,
            f"/statements/{statement_id}/runs",
            json={"kind": "classify"},
            expected_status=(200, 202),
            label="worker smoke classify",
        )
        run_id = str(classify_run.get("id") or "")
        assert run_id and classify_run.get("kind") == "classify", classify_run

        deadline = time.monotonic() + WORKER_SMOKE_TIMEOUT_SECONDS
        last_state = str(classify_run.get("state") or "requested")
        while time.monotonic() < deadline:
            runs_payload = await get_json(client, f"/statements/{statement_id}/runs")
            matched = next(
                (item for item in (runs_payload.get("items") or []) if str(item.get("id")) == run_id),
                None,
            )
            if matched is not None:
                last_state = str(matched.get("state") or "")
                if last_state == "succeeded":
                    assert matched.get("outcome") == "skipped_disabled", matched
                    return
                assert last_state not in _TERMINAL_FAILURE_STATES, (
                    f"Prefect worker classify run {run_id} failed: {matched}"
                )
            await asyncio.sleep(0.5)
    raise AssertionError(
        f"Prefect worker did not execute classify run {run_id} for statement {statement_id} "
        f"within {WORKER_SMOKE_TIMEOUT_SECONDS}s (last state: {last_state!r})"
    )
