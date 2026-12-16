from __future__ import annotations

import os

import httpx
import pytest

from common.testing.provider_gate import (
    TIMEOUT_ERROR_CODE,
    clear_provider_rate_limit,
    is_rate_limit_response,
    is_rate_limit_text,
    is_timeout_error_text,
    record_provider_rate_limit,
)
from common.testing.sse_chat import parse_chat_sse_stream
from tests.e2e._journey_helpers import (
    api_url,
    e2e_tls_verify,
    register_e2e_user,
    release_ephemeral_e2e_user,
)
from tests.e2e.conftest import TestConfig

PROVIDER_CONNECTIVITY_TIMEOUT_MS = int(
    os.getenv("PROVIDER_CONNECTIVITY_TIMEOUT_MS", "90000")
)


@pytest.mark.e2e
@pytest.mark.critical
@pytest.mark.llm
async def test_staging_ai_provider_chat_connectivity(config: TestConfig) -> None:
    clear_provider_rate_limit()
    state = await register_e2e_user(config.APP_URL, "e2e-ai-connectivity")
    try:
        async with httpx.AsyncClient(
            verify=e2e_tls_verify(config.APP_URL),
            timeout=PROVIDER_CONNECTIVITY_TIMEOUT_MS / 1000.0,
        ) as client:
            try:
                resp = await client.post(
                    api_url("/chat", config.APP_URL),
                    json={
                        "message": "In one short sentence, confirm you can answer finance questions."
                    },
                    headers={"Authorization": f"Bearer {state.access_token}"},
                )
            except httpx.TimeoutException as exc:
                record_provider_rate_limit(
                    f"{type(exc).__name__} after {PROVIDER_CONNECTIVITY_TIMEOUT_MS}ms: {exc}",
                    status_code=504,
                    error_code=TIMEOUT_ERROR_CODE,
                )
                raise
    finally:
        release_ephemeral_e2e_user(state)
    body = resp.text
    if is_rate_limit_response(resp.status_code, body):
        record_provider_rate_limit(
            f"HTTP {resp.status_code}: {body[:300]}",
            status_code=resp.status_code,
        )
    assert resp.status_code == 200, (
        f"AI provider chat connectivity failed: {resp.status_code} {body[:500]}"
    )
    try:
        parsed = parse_chat_sse_stream(body, resp.headers)
    except RuntimeError as exc:
        if is_rate_limit_text(str(exc)):
            record_provider_rate_limit(str(exc), status_code=429)
        elif is_timeout_error_text(str(exc)):
            record_provider_rate_limit(str(exc), status_code=504, error_code=TIMEOUT_ERROR_CODE)
        raise
    assert parsed.text.strip(), (
        "AI provider chat connectivity returned an empty response"
    )
    # Verify the live provider reported a non-empty model name without comparing against runner env defaults.
    answered_by = (parsed.model_name or "").strip()
    assert bool(answered_by), (
        f"AI provider chat connectivity must report a non-empty model_name, got {parsed.model_name!r}"
    )
