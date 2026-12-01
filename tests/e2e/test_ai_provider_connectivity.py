from __future__ import annotations

import os

import httpx
import pytest

from common.testing.sse_chat import parse_chat_sse_stream
from tests.e2e._journey_helpers import (
    api_url,
    register_e2e_user,
    release_ephemeral_e2e_user,
)
from tests.e2e.conftest import TestConfig

PROVIDER_CONNECTIVITY_TIMEOUT_MS = int(
    os.getenv("PROVIDER_CONNECTIVITY_TIMEOUT_MS", "90000")
)


def _sdk_large_model() -> str:
    from infra2_sdk.llm import LlmSettings

    return LlmSettings().role_model("large")


@pytest.mark.e2e
@pytest.mark.critical
@pytest.mark.llm
async def test_staging_ai_provider_chat_connectivity(config: TestConfig) -> None:
    state = await register_e2e_user(config.APP_URL, "e2e-ai-connectivity")
    try:
        async with httpx.AsyncClient(
            verify=False,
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
    assert resp.status_code == 200, (
        f"AI provider chat connectivity failed: {resp.status_code} {body[:500]}"
    )
    parsed = parse_chat_sse_stream(body, resp.headers)
    assert parsed.text.strip(), "AI provider chat connectivity returned an empty response"
    # Staging pins no model (#2566): the answer comes from the SDK default of the large role.
    answered_by = parsed.model_name
    assert answered_by == _sdk_large_model(), (
        f"staging must answer with {_sdk_large_model()}, got {answered_by}"
    )
