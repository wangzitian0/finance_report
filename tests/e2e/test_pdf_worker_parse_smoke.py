"""Minimal 1-page PDF upload -> Prefect worker parse smoke check for staging.post."""

from __future__ import annotations

import asyncio
import time
import uuid

import httpx
import pytest

from tests.e2e._journey_helpers import e2e_tls_verify, get_json, upload_statement
from tests.e2e.pdf_fixture_paths import committed_fixture_pdf

PDF_WORKER_PARSE_TIMEOUT_SECONDS = 40.0
_PARSED_TERMINAL_STATUSES = frozenset({"parsed", "review_pending", "approved"})


@pytest.mark.e2e
@pytest.mark.critical
@pytest.mark.llm
async def test_staging_pdf_upload_prefect_worker_parse_smoke(
    auth_headers_unique: dict[str, str],
) -> None:
    """Upload 1 small PDF and prove Prefect worker completes parsing within <45s."""
    pdf_bytes = committed_fixture_pdf("gxs_statement_fixture.pdf").read_bytes() + (
        f"\n% worker smoke {uuid.uuid4()}\n".encode()
    )
    async with httpx.AsyncClient(
        headers=auth_headers_unique,
        verify=e2e_tls_verify(),
        timeout=30.0,
    ) as client:
        statement_id = await upload_statement(
            client,
            filename="gxs-worker-smoke.pdf",
            content=pdf_bytes,
            content_type="application/pdf",
        )
        deadline = time.monotonic() + PDF_WORKER_PARSE_TIMEOUT_SECONDS
        last_status = "uploaded"
        while time.monotonic() < deadline:
            statement = await get_json(client, f"/statements/{statement_id}")
            last_status = str(statement.get("status") or "")
            if last_status in _PARSED_TERMINAL_STATUSES:
                assert statement.get("validation_error") is None, statement
                assert statement.get("transactions"), (
                    f"parsed statement {statement_id} has no transactions"
                )
                return
            assert last_status not in {"rejected", "failed"}, (
                f"Prefect parse failed: {statement}"
            )
            await asyncio.sleep(2.0)
    raise AssertionError(
        f"PDF statement {statement_id} did not finish parsing via Prefect worker within "
        f"{PDF_WORKER_PARSE_TIMEOUT_SECONDS}s (last status: {last_status!r})"
    )
