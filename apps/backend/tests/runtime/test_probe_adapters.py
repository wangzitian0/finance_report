from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from infra2_sdk import service as sdk_health
from infra2_sdk.config import EnvironmentTier

import src.runtime as runtime_package
from src.boot import Bootloader
from src.runtime import (
    AnalyticsCheck,
    DatabaseCheck,
    LlmCheck,
    MarketDataCheck,
    ObjectStorageCheck,
    RedisCheck,
    TelemetryCheck,
    WorkflowEngineCheck,
)

pytestmark = pytest.mark.no_db


def _http(code: int, payload: object = None) -> MagicMock:
    resp = MagicMock(status_code=code)
    if payload is None:
        resp.json.side_effect = ValueError("no json")
    else:
        resp.json.return_value = payload
    return resp


async def test_telemetry_check_http_and_tcp() -> None:
    absent = await TelemetryCheck(endpoint=None).probe()
    assert (absent.name, absent.ok) == ("telemetry", False) and isinstance(absent, sdk_health.ProbeResult)

    reader, writer = (
        AsyncMock(readline=AsyncMock(return_value=b"+PONG\r\n")),
        MagicMock(close=MagicMock(), wait_closed=AsyncMock()),
    )
    with patch("asyncio.open_connection", AsyncMock(return_value=(reader, writer))) as open_conn:
        assert (await TelemetryCheck(endpoint="otel-collector:4317").probe()).ok is True
    open_conn.assert_awaited_once_with("otel-collector", 4317)
    with patch("asyncio.open_connection", AsyncMock(side_effect=OSError("no route"))):
        assert (await TelemetryCheck(endpoint="otel-collector:4317").probe()).ok is False

    for code, expected in (
        (200, True),
        (400, True),
        (415, True),
        (401, False),
        (404, False),
        (405, False),
        (503, False),
    ):
        with patch("httpx.AsyncClient.post", AsyncMock(return_value=_http(code))) as post_fn:
            res = await TelemetryCheck(endpoint="https://otel.zitian.party").probe()
        assert res.ok is expected
        assert post_fn.await_args.args[0] == "https://otel.zitian.party/v1/traces"

    assert (await TelemetryCheck(endpoint="/sock").probe()).ok is False
    with patch("httpx.AsyncClient.post", AsyncMock(side_effect=httpx.ConnectError("down"))):
        assert (await TelemetryCheck(endpoint="http://otel-collector:4318/v1/traces").probe()).ok is False


async def test_analytics_check_requires_client_id_and_ready_healthcheck() -> None:
    assert (await AnalyticsCheck(api_url="", client_id="cid").probe()).ok is False
    missing_cid = await AnalyticsCheck(api_url="https://op.example.com/api", client_id="").probe()
    assert missing_cid.ok is False and "OPENPANEL_CLIENT_ID" in missing_cid.detail

    with patch("httpx.AsyncClient.get", AsyncMock(return_value=_http(200, {"ready": True}))) as get_fn:
        ok = await AnalyticsCheck(api_url="https://op.example.com/api", client_id="cid").probe()
    assert ok.ok is True
    assert get_fn.await_args.args[0] == "https://op.example.com/api/healthcheck"

    for outcome in (
        _http(200),
        _http(200, {"status": "ok"}),
        _http(200, {"ready": False}),
        _http(404),
        _http(503),
        httpx.ConnectError("down"),
    ):
        kw = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
        with patch("httpx.AsyncClient.get", AsyncMock(**kw)):
            assert (await AnalyticsCheck(api_url="https://op.example.com/api", client_id="cid").probe()).ok is False


async def test_llm_check_probes_models_chat_fallback_and_redacts_key() -> None:
    assert (await LlmCheck(api_key=None, provider="zai", base_url="https://ai.example/v1").probe()).ok is False
    assert (await LlmCheck(api_key="   ", provider="zai", base_url="https://ai.example/v1").probe()).ok is False
    no_url = await LlmCheck(api_key="tok", provider="zai", base_url=None).probe()
    assert no_url.ok is False and "base_url" in no_url.detail

    for code, expected in (
        (200, True),
        (429, True),
        (401, False),
        (403, False),
        (503, False),
    ):
        with patch("httpx.AsyncClient.get", AsyncMock(return_value=_http(code))) as get_fn:
            res = await LlmCheck(
                api_key="secret-llm-key",
                provider="zai",
                base_url="https://ai.example/v1/",
            ).probe()
        assert res.ok is expected
        assert get_fn.await_args.args[0] == "https://ai.example/v1/models"
        assert get_fn.await_args.kwargs["headers"] == {"Authorization": "Bearer secret-llm-key"}

    for models_code, chat_code, expected in (
        (404, 200, True),
        (404, 400, True),
        (405, 422, True),
        (404, 429, True),
        (405, 401, False),
        (404, 404, False),
    ):
        with (
            patch("httpx.AsyncClient.get", AsyncMock(return_value=_http(models_code))),
            patch("httpx.AsyncClient.post", AsyncMock(return_value=_http(chat_code))) as post_fn,
        ):
            res = await LlmCheck(
                api_key="secret-llm-key",
                provider="zai",
                base_url="https://ai.example/v1",
            ).probe()
        assert res.ok is expected
        assert post_fn.await_args.args[0] == "https://ai.example/v1/chat/completions"
        if chat_code == 401:
            assert "Authentication failed" in res.detail

    with patch("httpx.AsyncClient.get", AsyncMock(side_effect=RuntimeError("boom secret-llm-key"))):
        err = await LlmCheck(
            api_key="secret-llm-key",
            provider="zai",
            base_url="https://ai.example/v1",
        ).probe()
    assert err.ok is False and "secret-llm-key" not in err.detail and "[REDACTED]" in err.detail


async def test_redis_check_uses_redis_ping_and_rejects_auth_errors() -> None:
    absent = await RedisCheck(url=None).probe()
    assert (absent.name, absent.ok) == ("cache", False)

    invalid = await RedisCheck(url="http://:secret_pw@cache:6379/0").probe()
    assert (invalid.name, invalid.ok) == ("cache", False)
    assert "secret_pw" not in invalid.detail

    ok_client = MagicMock(ping=MagicMock(return_value=True))
    with patch("redis.Redis.from_url", return_value=ok_client) as conn:
        res = await RedisCheck(url="redis://:secret_pw@cache:6379/0").probe()
    assert (res.name, res.ok) == ("cache", True)
    conn.assert_called_once()
    ok_client.close.assert_called_once()

    auth_client = MagicMock(
        ping=MagicMock(side_effect=RuntimeError("ERR Authentication required for redis://:secret_pw@cache:6379/0"))
    )
    with patch("redis.Redis.from_url", return_value=auth_client):
        auth_res = await RedisCheck(url="redis://:secret_pw@cache:6379/0").probe()
    assert (auth_res.name, auth_res.ok) == ("cache", False)
    assert "secret_pw" not in auth_res.detail
    auth_client.close.assert_called_once()

    with patch(
        "redis.Redis.from_url", side_effect=ConnectionRefusedError("refused for redis://:secret_pw@cache:6379/0")
    ):
        refused_res = await RedisCheck(url="redis://:secret_pw@cache:6379/0").probe()
    assert (refused_res.name, refused_res.ok) == ("cache", False)
    assert "secret_pw" not in refused_res.detail


@pytest.mark.parametrize(
    ("make_check", "name", "outcomes"),
    [
        (lambda: WorkflowEngineCheck(api_url=None), "workflow_engine", []),
        (
            lambda: WorkflowEngineCheck(api_url="http://prefect:4200/api"),
            "workflow_engine",
            [(_http(200), True), (httpx.ConnectError("down"), False)],
        ),
        (
            lambda: MarketDataCheck(timeout_seconds=5),
            "market_data",
            [
                (_http(200), True),
                (_http(429), True),
                (_http(503), False),
                (httpx.ConnectError("down"), False),
            ],
        ),
    ],
)
async def test_http_checks(make_check, name: str, outcomes: list[tuple[object, bool]]) -> None:
    check = make_check()
    if not outcomes:
        assert (await check.probe()).ok is False
        return
    for outcome, expected in outcomes:
        kw = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
        with patch("httpx.AsyncClient.get", AsyncMock(**kw)):
            assert (await check.probe()).ok is expected


async def test_database_and_object_storage_checks() -> None:
    from src.database import engine as shared_engine

    injected = MagicMock(dispose=AsyncMock())
    injected.connect.return_value.__aenter__.return_value = AsyncMock(execute=AsyncMock())
    with patch("src.runtime.extension.adapters.create_async_engine") as create_fn:
        ok_injected = await DatabaseCheck(
            "postgresql+asyncpg://postgres:secret123@127.0.0.1:5432/finance", engine=injected
        ).probe()
    assert (ok_injected.name, ok_injected.ok, ok_injected.detail) == (
        "database",
        True,
        "Connection successful",
    )
    create_fn.assert_not_called()
    injected.dispose.assert_not_awaited()

    shared_mock = MagicMock(url=shared_engine.url, dispose=AsyncMock())
    shared_mock.connect.return_value.__aenter__.return_value = AsyncMock(execute=AsyncMock())
    with (
        patch("src.database.engine", shared_mock),
        patch("src.runtime.extension.adapters.create_async_engine") as create_fn,
    ):
        ok_shared = await DatabaseCheck(shared_engine.url.render_as_string(hide_password=False)).probe()
    assert (ok_shared.name, ok_shared.ok, ok_shared.detail) == (
        "database",
        True,
        "Connection successful",
    )
    create_fn.assert_not_called()
    shared_mock.dispose.assert_not_awaited()

    eng = MagicMock(dispose=AsyncMock())
    eng.connect.return_value.__aenter__.return_value = AsyncMock(execute=AsyncMock())
    with patch("src.runtime.extension.adapters.create_async_engine", return_value=eng):
        assert (
            (ok := await DatabaseCheck("postgresql+asyncpg://postgres:secret123@127.0.0.1:5999/other").probe()).name,
            ok.ok,
            ok.detail,
        ) == ("database", True, "Connection successful")
    eng.dispose.assert_awaited_once()

    dsn = "postgresql+asyncpg://postgres:super_secret_password@127.0.0.1:5999/other"
    with patch("src.runtime.extension.adapters.create_async_engine", side_effect=Exception(f"failed {dsn}")):
        err = await DatabaseCheck(dsn).probe()
        assert (err.name, err.ok) == ("database", False) and "super_secret_password" not in err.detail

    kw = {"endpoint": "http://localhost:9000", "access_key": "minio", "region": "us-east-1", "bucket": "statements"}
    sdk_res = sdk_health.ProbeResult(name="object_storage", ok=True, detail="bucket accessible", duration_ms=1.2)
    with patch("infra2_sdk.storage.S3.probe", return_value=sdk_res) as probe_fn:
        assert await ObjectStorageCheck(secret_key="minio123", **kw).probe() is sdk_res
    assert probe_fn.call_args.kwargs["name"] == "object_storage"
    assert ((bad := await ObjectStorageCheck(secret_key=None, **kw).probe()).name, bad.ok) == (
        "object_storage",
        False,
    ) and "secret key" in bad.detail


async def test_object_storage_public_and_write_delete_probe() -> None:
    kw = {
        "endpoint": "http://minio:9000",
        "access_key": "minio",
        "secret_key": "secret-s3-key",
        "region": "us-east-1",
        "bucket": "statements",
    }
    ok_primary = sdk_health.ProbeResult(name="object_storage", ok=True, detail="bucket accessible", duration_ms=1.0)
    ok_public = sdk_health.ProbeResult(name="object_storage", ok=True, detail="bucket accessible", duration_ms=1.1)
    bad_public = sdk_health.ProbeResult(
        name="object_storage", ok=False, detail="DNS error with secret-s3-key", duration_ms=1.1
    )

    with patch("infra2_sdk.storage.S3.probe", side_effect=[ok_primary, bad_public]):
        failed_pub = await ObjectStorageCheck(public_endpoint="https://s3.zitian.party", **kw).probe()
    assert failed_pub.ok is False and "public S3 probe failed" in failed_pub.detail
    assert "secret-s3-key" not in failed_pub.detail and "[REDACTED]" in failed_pub.detail

    asym = await ObjectStorageCheck(
        public_endpoint="https://s3.zitian.party", public_access_key="pub-only", public_secret_key="  ", **kw
    ).probe()
    assert asym.ok is False and "Incomplete public S3 credentials" in asym.detail

    with patch("infra2_sdk.storage.S3.probe", side_effect=[ok_primary, ok_public]) as probe_fn:
        ok = await ObjectStorageCheck(
            public_endpoint="https://s3.zitian.party",
            public_access_key=" ",
            public_secret_key="",
            public_bucket="  ",
            verify_write=True,
            **kw,
        ).probe()
    assert ok.ok is True and "write/delete ok" in ok.detail
    assert probe_fn.call_count == 2
    assert probe_fn.call_args_list[0].kwargs == {
        "name": "object_storage",
        "key_prefix": "_health_probe/",
        "write": True,
    }
    assert probe_fn.call_args_list[1].kwargs == {"name": "object_storage"}
    with patch("infra2_sdk.storage.S3.probe", side_effect=[ok_primary, ok_public]) as custom_fn:
        custom_ok = await ObjectStorageCheck(
            public_endpoint="https://s3.zitian.party",
            public_bucket="statements-pub",
            public_access_key="pub-ak",
            public_secret_key="pub-sk",
            **kw,
        ).probe()
    assert custom_ok.ok is True
    assert custom_fn.call_count == 2

    failing_round_trip = sdk_health.ProbeResult(
        name="object_storage",
        ok=False,
        detail="PermissionError: AccessDenied secret-s3-key",
        duration_ms=1.0,
    )
    with patch("infra2_sdk.storage.S3.probe", return_value=failing_round_trip) as fail_fn:
        err = await ObjectStorageCheck(verify_write=True, **kw).probe()
    assert err.ok is False and "AccessDenied" in err.detail
    assert "secret-s3-key" not in err.detail and "[REDACTED]" in err.detail
    assert fail_fn.call_args.kwargs == {
        "name": "object_storage",
        "key_prefix": "_health_probe/",
        "write": True,
    }


def test_every_declared_dependency_has_a_probe_adapter() -> None:
    assert all(Bootloader._required_checks(tier)[1] == [] for tier in EnvironmentTier)
    sdk_owned = {
        "EnvironmentTier",
        "ProbeResult",
        "resolve_tier",
    }
    sources = sorted(Path(runtime_package.__file__).resolve().parent.rglob("*.py"))
    assert sdk_owned.isdisjoint(runtime_package.__all__) and any(p.name == "adapters.py" for p in sources)
    assert not [
        f"{p.name}:{n.lineno}:{n.name}"
        for p in sources
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8")))
        if isinstance(n, ast.ClassDef) and n.name in sdk_owned
    ]


@pytest.mark.parametrize(
    ("make_check", "name", "target"),
    [
        (
            lambda: WorkflowEngineCheck(api_url="http://prefect:4200/api"),
            "workflow_engine",
            "src.runtime.extension.adapters._probe_http_get",
        ),
        (lambda: MarketDataCheck(timeout_seconds=5), "market_data", "src.runtime.extension.adapters._probe_http_get"),
    ],
)
async def test_http_adapters_return_the_sdk_probe_result_unchanged(make_check, name: str, target: str) -> None:
    sdk_res = sdk_health.ProbeResult(name=name, ok=True, detail="HTTP 200", duration_ms=1.5)
    with patch(target, AsyncMock(return_value=sdk_res)) as probe_fn:
        assert await make_check().probe() is sdk_res and probe_fn.await_args.kwargs["name"] == name


async def test_cached_s3_and_redis_probes_and_config_presence() -> None:
    import src.runtime.extension.adapters as adapters_mod

    adapters_mod._S3_PROBE_CACHE.clear()
    adapters_mod._REDIS_PROBE_CACHE.clear()

    ok_res = sdk_health.ProbeResult(name="object_storage", ok=True, detail="bucket accessible", duration_ms=0.5)
    with patch("infra2_sdk.storage.S3.probe", return_value=ok_res):
        chk = ObjectStorageCheck(
            endpoint="http://localhost:9000",
            access_key="minio",
            secret_key="secret-1",
            region="us-east-1",
            bucket="statements",
        )
        assert (await chk.probe()) is ok_res
        assert (await chk.probe()) is ok_res
    assert len(adapters_mod._S3_PROBE_CACHE) == 1

    fake_client = MagicMock()
    fake_client.ping.side_effect = [True, True, ConnectionError("lost")]
    with patch("infra2_sdk.storage.Redis.client", return_value=fake_client) as client_factory:
        rc = RedisCheck(url="redis://cache:6379/0")
        assert (await rc.probe()).ok is True
        assert (await rc.probe()).ok is True
        assert client_factory.call_count == 1
        err = await rc.probe()
        assert err.ok is False
        assert "redis://cache:6379/0" not in adapters_mod._REDIS_PROBE_CACHE
        fake_client.close.assert_called_once()

    assert LlmCheck(api_key="", provider="zai", base_url="https://ai.example/v1").probe_config().ok is False
    assert LlmCheck(api_key="k", provider="zai", base_url="https://ai.example/v1").probe_config().ok is True
    assert AnalyticsCheck(api_url="https://op.example", client_id="").probe_config().ok is False
    assert AnalyticsCheck(api_url="https://op.example", client_id="cid").probe_config().ok is True
    assert MarketDataCheck(timeout_seconds=0).probe_config().ok is False
    assert MarketDataCheck(timeout_seconds=5).probe_config().ok is True


async def test_workflow_engine_check_requires_online_worker() -> None:
    ok_health = sdk_health.ProbeResult(name="workflow_engine", ok=True, detail="HTTP 200", duration_ms=1.0)

    def _mock_client(status_code: int, payload: object):
        resp = MagicMock(status_code=status_code)
        resp.json.return_value = payload
        client = MagicMock()
        client.post = AsyncMock(return_value=resp)
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        return client

    with (
        patch("src.runtime.extension.adapters._probe_http_get", AsyncMock(return_value=ok_health)),
        patch(
            "src.runtime.extension.adapters.create_async_http_client",
            return_value=_mock_client(200, []),
        ),
    ):
        no_worker = await WorkflowEngineCheck(api_url="http://prefect:4200/api", require_active_worker=True).probe()
    assert no_worker.ok is False and "No ONLINE Prefect worker" in no_worker.detail

    with (
        patch("src.runtime.extension.adapters._probe_http_get", AsyncMock(return_value=ok_health)),
        patch(
            "src.runtime.extension.adapters.create_async_http_client",
            return_value=_mock_client(200, [{"id": "w1", "status": "ONLINE"}]),
        ),
    ):
        has_worker = await WorkflowEngineCheck(api_url="http://prefect:4200/api", require_active_worker=True).probe()
    assert has_worker.ok is True and "workers=1" in has_worker.detail
