from __future__ import annotations

import os

import httpx
import pytest
from infra2_sdk.llm import LlmSettings

from common.testing.provider_gate import (
    clear_provider_rate_limit,
    is_rate_limit_response,
    is_rate_limit_text,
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
_DEFAULT_LARGE_MODEL = "glm-5.3-flash"


def _sdk_large_model() -> str:
    provider = (os.getenv("LLM_PROVIDER") or "zai").strip() or "zai"
    large = (os.getenv("LLM_LARGE_MODEL") or "").strip() or _DEFAULT_LARGE_MODEL
    return LlmSettings(
        provider=provider, api_key="validation-placeholder", large_model=large
    ).role_model("large")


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
            resp = await client.post(
                api_url("/chat", config.APP_URL),
                json={
                    "message": "In one short sentence, confirm you can answer finance questions."
                },
                headers={"Authorization": f"Bearer {state.access_token}"},
            )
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
        raise
    assert parsed.text.strip(), (
        "AI provider chat connectivity returned an empty response"
    )
    # Staging pins no model (#2566): the answer comes from the SDK default of the large role.
    answered_by = parsed.model_name
    assert answered_by == _sdk_large_model(), (
        f"staging must answer with {_sdk_large_model()}, got {answered_by}"
    )
