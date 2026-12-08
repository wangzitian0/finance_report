from __future__ import annotations

from typing import Any

import pytest

from src.config import settings
from src.observability import analytics

pytestmark = pytest.mark.no_db


def test_track_noop_posts_and_ignores_transport_errors(monkeypatch) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(analytics, "track_event", lambda *a, **kw: (calls.append((a, kw)), True)[1])
    for k, v in (
        ("openpanel_client_id", ""),
        ("openpanel_api_url", "https://openpanel.example/api"),
        ("openpanel_environment", "production"),
    ):
        monkeypatch.setattr(settings, k, v)
    assert analytics.track("report_generated") is False and calls == [] and analytics.is_configured() is False

    monkeypatch.setattr(settings, "openpanel_client_id", "62d5cfe0-test")
    assert analytics.track("report_generated", {"framework_id": "us_gaap_like"}) is True and len(calls) == 1
    args, kw = calls[0]
    assert args[0] == "report_generated"
    assert args[1] == {
        "source": "backend",
        "deployment_environment": "production",
        "framework_id": "us_gaap_like",
    }
    assert (kw["client_id"], kw["api_url"], kw["environment"], kw["background"]) == (
        "62d5cfe0-test",
        "https://openpanel.example/api",
        "production",
        True,
    )


def test_track_never_raises_on_transport_error(monkeypatch) -> None:
    for k, v in (
        ("openpanel_client_id", "62d5cfe0-test"),
        ("openpanel_api_url", "https://openpanel.example/api"),
        ("openpanel_environment", "production"),
    ):
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr("infra2_sdk.telemetry._post_openpanel_event", lambda *_a, **_k: False)
    assert analytics.track("report_generated") is True
