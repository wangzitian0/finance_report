from __future__ import annotations

import types
from unittest.mock import patch

import pytest
from infra2_sdk.service import ProbeResult

from src.boot import Bootloader
from src.config import settings

_REAL_CHECK_DATABASE = Bootloader._check_database
_REAL_CHECK_S3 = Bootloader._check_s3
_MOCK_MESSAGE = "Mocked for tests"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.no_ledger_journey(reason="Startup probes of the database and object storage"),
]
_as_static = lambda func: staticmethod(func) if isinstance(func, types.FunctionType) else func
_real_checks_patched = lambda: patch.multiple(
    Bootloader, _check_database=_as_static(_REAL_CHECK_DATABASE), _check_s3=_as_static(_REAL_CHECK_S3)
)


async def _ensure_bucket_exists() -> None:
    from infra2_sdk.storage import S3

    S3(
        bucket=settings.s3_bucket,
        endpoint_url=settings.s3_endpoint,
        access_key_id=settings.s3_access_key,
        secret_access_key=settings.s3_secret_key,
        region=settings.s3_region,
        use_path_style=True,
    ).ensure_bucket()


async def test_real_database_check_passes_against_live_service() -> None:
    with _real_checks_patched():
        status: ProbeResult = await Bootloader._check_database()
    assert status.detail != _MOCK_MESSAGE and status.ok and status.duration_ms > 0


async def test_real_s3_check_passes_against_live_service() -> None:
    await _ensure_bucket_exists()
    with _real_checks_patched():
        status: ProbeResult = await Bootloader._check_s3()
    assert status.detail != _MOCK_MESSAGE and status.ok and status.duration_ms > 0


async def test_real_database_check_reds_on_dead_port(monkeypatch) -> None:
    monkeypatch.setattr(
        settings, "database_url", "postgresql+asyncpg://postgres:placeholder-password@127.0.0.1:9/finance_report_test"
    )
    with _real_checks_patched():
        status: ProbeResult = await Bootloader._check_database()
    assert status.detail != _MOCK_MESSAGE and not status.ok
