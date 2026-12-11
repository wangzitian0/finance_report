"""Concrete external-dependency presence probes returning ``infra2_sdk.service.ProbeResult``."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import boto3
import redis
from infra2_sdk.http import create_async_http_client
from infra2_sdk.service import ProbeResult
from infra2_sdk.storage import Redis, S3
from infra2_sdk.telemetry import redact
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

_REAL_BOTO3_CLIENT = boto3.client
_REAL_SDK_S3_CLIENT = S3.client
_S3_PROBE_CACHE: dict[tuple[str, str, str, str, str], S3] = {}
_S3_PROBE_CACHE_LOCK = threading.Lock()

_REAL_REDIS_FROM_URL = getattr(redis.Redis.from_url, "__func__", redis.Redis.from_url)
_REDIS_PROBE_CACHE: dict[str, Any] = {}
_REDIS_PROBE_CACHE_LOCK = threading.Lock()


def _get_cached_s3(
    *,
    bucket: str,
    endpoint_url: str,
    access_key_id: str,
    secret_access_key: str,
    region: str,
) -> S3:
    cache_key = (bucket, endpoint_url, access_key_id, secret_access_key, region)
    use_cache = boto3.client is _REAL_BOTO3_CLIENT and S3.client is _REAL_SDK_S3_CLIENT
    if use_cache:
        with _S3_PROBE_CACHE_LOCK:
            cached = _S3_PROBE_CACHE.get(cache_key)
            if cached is not None:
                return cached
    instance = S3(
        bucket=bucket,
        endpoint_url=endpoint_url,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        region=region,
        connect_timeout=1.5,
        read_timeout=1.5,
        use_path_style=True,
    )
    if use_cache:
        with _S3_PROBE_CACHE_LOCK:
            _S3_PROBE_CACHE[cache_key] = instance
    return instance


def _ok(name: str, detail: str, start: float) -> ProbeResult:
    return ProbeResult(
        name=name,
        ok=True,
        detail=detail,
        duration_ms=(time.perf_counter() - start) * 1000,
    )


def _absent(name: str, detail: str = "Not configured", start: float | None = None) -> ProbeResult:
    elapsed = 0.0 if start is None else (time.perf_counter() - start) * 1000
    return ProbeResult(name=name, ok=False, detail=detail, duration_ms=elapsed)


class DatabaseCheck:
    """Postgres reachability via `SELECT 1`, reusing the shared pooled engine when URLs match."""

    name = "database"

    def __init__(self, database_url: str, *, engine: AsyncEngine | None = None) -> None:
        self._database_url = database_url
        self._engine = engine

    async def probe(self) -> ProbeResult:
        start = time.perf_counter()
        engine: AsyncEngine | None = self._engine
        owns_engine = False
        try:
            if engine is None:
                from src.database import engine as shared_engine

                if make_url(self._database_url) == shared_engine.url:
                    engine = shared_engine
                else:
                    engine = create_async_engine(self._database_url, echo=False, hide_parameters=True)
                    owns_engine = True
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return _ok(self.name, "Connection successful", start)
        except Exception as exc:  # noqa: BLE001
            detail = redact(exc, extra_secrets=(self._database_url,) if self._database_url else ())
            return _absent(self.name, detail, start)
        finally:
            if owns_engine and engine is not None:
                await engine.dispose()


class ObjectStorageCheck:
    """S3-compatible object storage reachability via SDK ``S3.probe``."""

    name = "object_storage"

    def __init__(
        self,
        *,
        endpoint: str | None,
        access_key: str | None,
        secret_key: str | None,
        region: str | None,
        bucket: str,
        public_endpoint: str | None = None,
        public_access_key: str | None = None,
        public_secret_key: str | None = None,
        public_bucket: str | None = None,
        verify_write: bool = False,
    ) -> None:
        self._endpoint = endpoint
        self._access_key = access_key
        self._secret_key = secret_key
        self._region = region
        self._bucket = bucket
        self._public_endpoint = public_endpoint
        self._public_access_key = public_access_key
        self._public_secret_key = public_secret_key
        self._public_bucket = public_bucket
        self._verify_write = verify_write

    async def probe(self) -> ProbeResult:
        start = time.perf_counter()
        secrets = tuple(
            s for s in (self._access_key, self._secret_key, self._public_access_key, self._public_secret_key) if s
        )
        if not isinstance(self._secret_key, str) or not self._secret_key.strip():
            return _absent(self.name, "Missing S3 secret key", start)
        region = self._region.strip() if isinstance(self._region, str) and self._region.strip() else "us-east-1"
        try:
            primary = _get_cached_s3(
                bucket=self._bucket,
                endpoint_url=self._endpoint or "",
                access_key_id=self._access_key or "",
                secret_access_key=self._secret_key,
                region=region,
            )
        except Exception as exc:  # noqa: BLE001
            return _absent(self.name, redact(exc, extra_secrets=secrets), start)

        public_ep = self._public_endpoint.strip() if isinstance(self._public_endpoint, str) else ""
        public: S3 | None = None
        if public_ep:
            pub_ak = (self._public_access_key or "").strip()
            pub_sk = (self._public_secret_key or "").strip()
            if bool(pub_ak) != bool(pub_sk):
                return _absent(
                    self.name,
                    "Incomplete public S3 credentials: set both S3_PUBLIC_ACCESS_KEY and S3_PUBLIC_SECRET_KEY",
                    start,
                )
            try:
                public = _get_cached_s3(
                    bucket=(self._public_bucket or "").strip() or self._bucket,
                    endpoint_url=public_ep,
                    access_key_id=pub_ak or (self._access_key or ""),
                    secret_access_key=pub_sk or self._secret_key,
                    region=region,
                )
            except Exception as exc:  # noqa: BLE001
                return _absent(
                    self.name,
                    redact(f"public S3 probe failed: {type(exc).__name__}: {exc}", extra_secrets=secrets),
                    start,
                )

        try:
            if public is not None:
                primary_res, pub_res = await asyncio.gather(
                    asyncio.to_thread(
                        primary.probe,
                        write=self._verify_write,
                        key_prefix="_health_probe/",
                        name=self.name,
                    ),
                    asyncio.to_thread(public.probe, name=self.name),
                )
            else:
                primary_res = await asyncio.to_thread(
                    primary.probe,
                    write=self._verify_write,
                    key_prefix="_health_probe/",
                    name=self.name,
                )
                pub_res = None
        except Exception as exc:  # noqa: BLE001
            return _absent(self.name, redact(exc, extra_secrets=secrets), start)

        if not primary_res.ok:
            return ProbeResult(
                name=self.name,
                ok=False,
                detail=redact(primary_res.detail, extra_secrets=secrets),
                duration_ms=primary_res.duration_ms,
            )

        parts = ["bucket accessible"]
        if pub_res is not None:
            if not pub_res.ok:
                return _absent(
                    self.name,
                    redact(f"public S3 probe failed: {pub_res.detail}", extra_secrets=secrets),
                    start,
                )
            parts.append("public endpoint accessible")

        if self._verify_write:
            parts.append("write/delete ok")

        if public is None and not self._verify_write:
            return primary_res
        return _ok(self.name, ", ".join(parts), start)


class LlmCheck:
    """AI provider reachability and authentication probe."""

    name = "llm"

    def __init__(
        self,
        *,
        api_key: str | None,
        provider: str,
        small_model: str = "",
        multimodal_model: str = "",
        base_url: str | None = None,
    ) -> None:
        self._api_key = api_key
        self._provider = provider
        _ = (small_model, multimodal_model)
        self._base_url = base_url

    def probe_config(self) -> ProbeResult:
        """Zero-network config-presence check for `/health`."""
        start = time.perf_counter()
        key = self._api_key.strip() if isinstance(self._api_key, str) else ""
        if not key:
            return _absent(self.name, "Not configured", start)
        base = self._base_url.strip().rstrip("/") if isinstance(self._base_url, str) else ""
        if not base:
            return _absent(self.name, "Missing LLM base_url", start)
        return _ok(self.name, f"provider={self._provider} configured", start)

    async def probe(self) -> ProbeResult:
        start = time.perf_counter()
        key = self._api_key.strip() if isinstance(self._api_key, str) else ""
        if not key:
            return _absent(self.name, "Not configured", start)
        base = self._base_url.strip().rstrip("/") if isinstance(self._base_url, str) else ""
        if not base:
            return _absent(self.name, "Missing LLM base_url", start)

        headers = {"Authorization": f"Bearer {key}"}
        try:
            async with create_async_http_client(timeout=1.5, connect_timeout=1.5, propagate_trace=False) as client:
                resp = await client.get(f"{base}/models", headers=headers)
                code = int(resp.status_code)
                if 200 <= code < 300 or code == 429:
                    return _ok(self.name, f"provider={self._provider} models={code}", start)
                if code in {401, 403}:
                    return _absent(self.name, f"Authentication failed (HTTP {code})", start)
                if code in {404, 405}:
                    chat_resp = await client.post(f"{base}/chat/completions", headers=headers, json={})
                    chat_code = int(chat_resp.status_code)
                    if chat_code in {200, 400, 422, 429}:
                        return _ok(self.name, f"provider={self._provider} chat_probe={chat_code}", start)
                    if chat_code in {401, 403}:
                        return _absent(self.name, f"Authentication failed (HTTP {chat_code})", start)
                    return _absent(self.name, f"LLM endpoint HTTP {chat_code}", start)
                return _absent(self.name, f"LLM endpoint HTTP {code}", start)
        except Exception as exc:  # noqa: BLE001
            return _absent(self.name, redact(f"{type(exc).__name__}: {exc}", extra_secrets=(key,)), start)


class RedisCheck:
    """Redis reachability via SDK ``Redis.probe``."""

    name = "cache"

    def __init__(self, *, url: str | None) -> None:
        self._url = url

    async def probe(self) -> ProbeResult:
        if not self._url:
            return _absent(self.name)
        start = time.perf_counter()
        try:
            redis_cfg = Redis(url=self._url, connect_timeout=2.0, socket_timeout=2.0)
        except Exception as exc:  # noqa: BLE001
            return _absent(self.name, redact(exc, extra_secrets=(self._url,)), start)
        if getattr(redis.Redis.from_url, "__func__", redis.Redis.from_url) is not _REAL_REDIS_FROM_URL:
            return await asyncio.to_thread(redis_cfg.probe, write=False, name=self.name)
        url = redis_cfg.url

        def _ping_cached() -> ProbeResult:
            with _REDIS_PROBE_CACHE_LOCK:
                client = _REDIS_PROBE_CACHE.get(url)
                if client is None:
                    client = redis_cfg.client(decode_responses=True)
                    _REDIS_PROBE_CACHE[url] = client
            try:
                if not client.ping():
                    raise RuntimeError("Redis PING did not return PONG")
                return _ok(self.name, "ok", start)
            except Exception as exc:  # noqa: BLE001
                with _REDIS_PROBE_CACHE_LOCK:
                    if _REDIS_PROBE_CACHE.get(url) is client:
                        _REDIS_PROBE_CACHE.pop(url, None)
                if hasattr(client, "close"):
                    try:
                        client.close()
                    except Exception:  # noqa: BLE001
                        pass
                return _absent(self.name, redact(exc, extra_secrets=(url,)), start)

        return await asyncio.to_thread(_ping_cached)


async def _probe_http_get(
    url: str,
    *,
    name: str,
    timeout: float = 5.0,
    user_agent: str = "",
) -> ProbeResult:
    start = time.perf_counter()
    try:
        async with create_async_http_client(
            timeout=timeout,
            connect_timeout=timeout,
            user_agent=user_agent,
            propagate_trace=False,
        ) as client:
            resp = await client.get(url)
        code = int(resp.status_code)
        if 200 <= code < 300 or code == 429:
            return _ok(name, f"HTTP {code}", start)
        return _absent(name, f"HTTP {code}", start)
    except Exception as exc:  # noqa: BLE001
        return _absent(name, redact(exc), start)


class WorkflowEngineCheck:
    """Prefect API reachability via ``GET {api_url}/health`` and active pool worker verification on deployed tiers."""

    name = "workflow_engine"

    def __init__(
        self,
        *,
        api_url: str | None,
        work_pool: str = "finance-report",
        require_active_worker: bool = False,
    ) -> None:
        self._api_url = api_url
        self._work_pool = work_pool
        self._require_active_worker = require_active_worker

    async def probe(self) -> ProbeResult:
        if not self._api_url:
            return _absent(self.name)
        base = self._api_url.rstrip("/")
        health_res = await _probe_http_get(f"{base}/health", name=self.name, timeout=2.5)
        if not health_res.ok or not self._require_active_worker:
            return health_res
        start = time.perf_counter()
        url = f"{base}/work_pools/{self._work_pool}/workers/filter"
        try:
            async with create_async_http_client(
                timeout=2.5,
                connect_timeout=2.5,
                propagate_trace=False,
            ) as client:
                resp = await client.post(url, json={"workers": None, "offset": None, "limit": 20})
            code = int(resp.status_code)
            if not (200 <= code < 300):
                return _absent(self.name, f"Prefect workers HTTP {code}", start)
            payload = resp.json()
            workers = payload if isinstance(payload, list) else []
            online = [w for w in workers if isinstance(w, dict) and str(w.get("status") or "").upper() == "ONLINE"]
            if not online:
                return _absent(self.name, f"No ONLINE Prefect worker in pool {self._work_pool}", start)
            return _ok(self.name, f"HTTP 200, workers={len(online)}", start)
        except Exception as exc:  # noqa: BLE001
            return _absent(self.name, redact(exc), start)


class TelemetryCheck:
    """OTLP collector protocol/endpoint reachability."""

    name = "telemetry"

    def __init__(self, *, endpoint: str | None) -> None:
        self._endpoint = endpoint

    async def probe(self) -> ProbeResult:
        endpoint = self._endpoint.strip() if isinstance(self._endpoint, str) else ""
        if not endpoint:
            return _absent(self.name)
        start = time.perf_counter()
        parsed = urlparse(endpoint if "//" in endpoint else f"//{endpoint}")
        if parsed.scheme in {"http", "https"}:
            url = endpoint.rstrip("/")
            traces_url = url if url.endswith("/v1/traces") else f"{url}/v1/traces"
            try:
                async with create_async_http_client(timeout=2.0, connect_timeout=2.0, propagate_trace=False) as client:
                    resp = await client.post(traces_url, json={"resourceSpans": []})
                code = int(resp.status_code)
                if 200 <= code < 300 or code in {400, 415}:
                    return _ok(self.name, f"OTLP HTTP {code}", start)
                return _absent(self.name, f"OTLP HTTP {code}", start)
            except Exception as exc:  # noqa: BLE001
                return _absent(self.name, redact(f"{type(exc).__name__}: {exc}"), start)
        if not parsed.hostname:
            return _absent(self.name, "Invalid telemetry endpoint", start)
        try:
            port = parsed.port or 4317
            _reader, writer = await asyncio.wait_for(asyncio.open_connection(parsed.hostname, port), timeout=2)
            writer.close()
            await writer.wait_closed()
            return _ok(self.name, "Collector reachable", start)
        except Exception as exc:  # noqa: BLE001
            return _absent(self.name, redact(exc), start)


class AnalyticsCheck:
    """OpenPanel API readiness and client configuration check."""

    name = "analytics"

    def __init__(self, *, api_url: str | None, client_id: str | None = None) -> None:
        self._api_url = api_url
        self._client_id = client_id

    def probe_config(self) -> ProbeResult:
        """Zero-network config-presence check for `/health`."""
        start = time.perf_counter()
        api_url = self._api_url.strip().rstrip("/") if isinstance(self._api_url, str) else ""
        if not api_url:
            return _absent(self.name, start=start)
        client_id = self._client_id.strip() if isinstance(self._client_id, str) else ""
        if not client_id:
            return _absent(self.name, "Missing OPENPANEL_CLIENT_ID", start)
        return _ok(self.name, "configured", start)

    async def probe(self) -> ProbeResult:
        start = time.perf_counter()
        api_url = self._api_url.strip().rstrip("/") if isinstance(self._api_url, str) else ""
        if not api_url:
            return _absent(self.name, start=start)
        client_id = self._client_id.strip() if isinstance(self._client_id, str) else ""
        if not client_id:
            return _absent(self.name, "Missing OPENPANEL_CLIENT_ID", start)

        health_url = api_url if api_url.endswith("/healthcheck") else f"{api_url}/healthcheck"
        try:
            async with create_async_http_client(timeout=1.5, connect_timeout=1.5, propagate_trace=False) as client:
                resp = await client.get(health_url)
            code = int(resp.status_code)
            if code != 200:
                return _absent(self.name, f"Analytics HTTP {code}", start)
            try:
                payload = resp.json()
            except ValueError:
                return _absent(self.name, "Analytics returned non-JSON healthcheck response", start)
            if not isinstance(payload, dict) or payload.get("ready") is not True:
                return _absent(self.name, f"Analytics not ready: {payload}", start)
            return _ok(self.name, "Analytics HTTP 200", start)
        except Exception as exc:  # noqa: BLE001
            return _absent(self.name, redact(f"{type(exc).__name__}: {exc}"), start)


class MarketDataCheck:
    """Yahoo Finance reachability."""

    name = "market_data"
    _PROBE_URL = "https://query1.finance.yahoo.com/v8/finance/chart/EURUSD=X"

    def __init__(self, *, timeout_seconds: int) -> None:
        self._timeout_seconds = timeout_seconds

    def probe_config(self) -> ProbeResult:
        """Zero-network config-presence check for `/health`."""
        start = time.perf_counter()
        if int(self._timeout_seconds or 0) <= 0:
            return _absent(self.name, "Invalid MARKET_DATA_YAHOO_TIMEOUT_SECONDS", start)
        return _ok(self.name, "configured", start)

    async def probe(self) -> ProbeResult:
        return await _probe_http_get(
            self._PROBE_URL,
            name=self.name,
            timeout=min(float(self._timeout_seconds), 1.5),
            user_agent="finance-report-smoke/1.0",
        )
