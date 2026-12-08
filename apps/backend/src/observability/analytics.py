"""Server-side OpenPanel product-analytics emitter (BE->OpenPanel)."""

from __future__ import annotations

from typing import Any

from infra2_sdk.telemetry import track_event

import src.config

settings = src.config.settings
_TIMEOUT_SECONDS = 5.0


def is_configured() -> bool:
    return bool((settings.openpanel_client_id or "").strip() and (settings.openpanel_api_url or "").strip())


def track(event: str, properties: dict[str, Any] | None = None) -> bool:
    if not is_configured():
        return False
    env = (settings.openpanel_environment or "").strip() or settings.environment
    return track_event(
        event,
        {"source": "backend", "deployment_environment": env, **(properties or {})},
        client_id=(settings.openpanel_client_id or "").strip(),
        api_url=(settings.openpanel_api_url or "").strip(),
        environment=env,
        timeout_seconds=_TIMEOUT_SECONDS,
        background=True,
    )
