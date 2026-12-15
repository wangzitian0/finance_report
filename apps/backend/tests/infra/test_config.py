from __future__ import annotations

import asyncio
import importlib
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from infra2_sdk.llm import LlmSettings
from pydantic import ValidationError

from src.config import (
    DEFAULT_LLM_ROLE_MODELS,
    Settings,
    _extract_env_candidate_names,
    build_env_manifest,
    parse_comma_list,
    parse_key_value_pairs,
    settings,
)
from src.runtime.extension.adapters import LlmCheck


def test_parse_helpers_and_to_llm_settings() -> None:
    assert parse_comma_list(None, ["a"]) == ["a"]
    assert parse_comma_list(["x", "y"], ["a"]) == ["x", "y"]
    assert parse_comma_list("x, y, ,z", ["a"]) == ["x", "y", "z"]
    assert parse_key_value_pairs(None) == {}
    assert parse_key_value_pairs("a=1, ,invalid,b=two,=ignored,c=") == {"a": "1", "b": "two"}
    s = Settings(_env_file=None)
    with pytest.raises(ValueError, match="api_key is required"):
        s.to_llm_settings()
    llm = s.to_llm_settings(allow_empty_api_key=True)
    assert (
        llm.provider,
        llm.base_url,
        llm.role_model("small"),
        llm.role_model("large"),
        llm.role_model("multimodal"),
    ) == (
        s.ai_provider,
        s.ai_base_url,
        s.small_model,
        s.large_model,
        s.multimodal_model,
    )


def test_env_aliases_and_closed_modes(monkeypatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("CORS_ORIGIN_REGEX", raising=False)
    s = Settings(_env_file=None)
    assert (s.environment, s.ai_base_url, s.cors_origin_regex) == (
        "staging",
        "https://api.z.ai/api/coding/paas/v4",
        "^$",
    )
    assert "https://report.zitian.party" not in s.cors_origins

    monkeypatch.setenv("CORS_ORIGIN_REGEX", r"^https://.*\.example\.com$")
    assert Settings(_env_file=None).cors_origin_regex == r"^https://.*\.example\.com$"

    monkeypatch.setenv("STATEMENT_DISPOSITION_MODE", "observe")
    assert Settings(_env_file=None).statement_disposition_mode == "observe"
    monkeypatch.setenv("STATEMENT_DISPOSITION_MODE", "unsafe-default")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_runtime_env_empty_values_2_settings_empty_env_resolution(monkeypatch, tmp_path) -> None:
    import src.config

    for k in ("LLM_API_KEY", "CORS_ORIGINS", "API_RATE_LIMIT_REQUESTS"):
        monkeypatch.setenv(k, "")
    s = Settings(_env_file=None)
    assert s.ai_api_key == "" and "http://localhost:3000" in s.cors_origins and s.api_rate_limit_requests == 300

    for k in ("LLM_API_KEY", "CORS_ORIGINS", "API_RATE_LIMIT_REQUESTS"):
        monkeypatch.delenv(k, raising=False)
    env_file = tmp_path / "test.env"
    env_file.write_text("LLM_API_KEY=\nCORS_ORIGINS=\nAPI_RATE_LIMIT_REQUESTS=\n", encoding="utf-8")
    dotenv_s = Settings(_env_file=str(env_file))
    assert (
        dotenv_s.ai_api_key == ""
        and "http://localhost:3000" in dotenv_s.cors_origins
        and dotenv_s.api_rate_limit_requests == 300
    )

    monkeypatch.setenv("DATABASE_URL", "")
    assert Settings(_env_file=None).database_url == ""

    orig = src.config.settings
    try:
        monkeypatch.setenv("API_RATE_LIMIT_REQUESTS", "")
        reloaded = importlib.reload(src.config)
        assert reloaded.settings.api_rate_limit_requests == 300
    finally:
        reloaded.settings = orig


def test_explicit_empty_cors_rate_limits_and_thresholds(monkeypatch) -> None:
    from pydantic.fields import FieldInfo

    assert _extract_env_candidate_names(FieldInfo(), "fallback_field") == ["fallback_field"]
    assert Settings._empty_cors_origins_is_none("   ") is None
    assert Settings._empty_cors_origins_is_none("http://localhost:3000") == "http://localhost:3000"
    assert (
        Settings._empty_rate_limits_use_default("", type("I", (), {"field_name": "api_rate_limit_requests"})()) == 300
    )

    s = Settings(_env_file=None, cors_origins_str="   ", api_rate_limit_requests="  ")
    assert "http://localhost:3000" in s.cors_origins and s.api_rate_limit_requests == 300

    for k, v in (
        ("TRUST_PROXY", "true"),
        ("RECONCILIATION_AUTO_ACCEPT_THRESHOLD", "92"),
        ("RECONCILIATION_REVIEW_THRESHOLD", "75"),
    ):
        monkeypatch.setenv(k, v)
    s2 = Settings(_env_file=None)
    assert (s2.trust_proxy, s2.reconciliation_auto_accept_threshold, s2.reconciliation_review_threshold) == (
        True,
        92,
        75,
    )

    monkeypatch.setenv("RECONCILIATION_AUTO_ACCEPT_THRESHOLD", "")
    monkeypatch.setenv("RECONCILIATION_REVIEW_THRESHOLD", "   ")
    s3 = Settings(_env_file=None)
    direct = Settings(_env_file=None, reconciliation_auto_accept_threshold="", reconciliation_review_threshold="  ")
    assert (s3.reconciliation_auto_accept_threshold, s3.reconciliation_review_threshold) == (None, None)
    assert (direct.reconciliation_auto_accept_threshold, direct.reconciliation_review_threshold) == (None, None)


def test_config_contracts_formats_pool_and_model_roles(monkeypatch) -> None:
    assert (
        settings.ai_provider == "zai"
        and settings.small_model.startswith("glm-")
        and re.match(r"^glm-[\d.a-z-]+", settings.small_model)
    )
    env_example = (Path(__file__).parents[4] / ".env.example").read_text()
    match = re.search(r"^LLM_SMALL_MODEL=(.+)$", env_example, re.MULTILINE)
    assert match and settings.small_model == match.group(1).strip()
    assert settings.base_currency.isalpha() and len(settings.base_currency) == 3 and settings.base_currency.isupper()
    assert 3 <= len(settings.s3_bucket) <= 63 and re.match(r"^[a-z0-9][a-z0-9-]*[a-z0-9]$", settings.s3_bucket)
    assert settings.jwt_algorithm in {"HS256", "RS256"} and (
        "postgresql+asyncpg://" in settings.database_url or "sqlite" in settings.database_url
    )

    for k in ("DB_POOL_SIZE", "DB_POOL_MAX_OVERFLOW", "LLM_LARGE_MODEL", "LLM_SMALL_MODEL", "LLM_MULTIMODAL_MODEL"):
        monkeypatch.delenv(k, raising=False)
    for k in ("NEXT_PUBLIC_APP_URL", "OTEL_RESOURCE_ATTRIBUTES"):
        monkeypatch.setenv(k, "")
    s = Settings(_env_file=None)
    # The pool keeps each connection that it opens: no overflow (#3347).
    assert (s.db_pool_size, s.db_pool_max_overflow) == (15, 0)
    assert (s.large_model, s.small_model, s.multimodal_model) == (
        DEFAULT_LLM_ROLE_MODELS["large_model"],
        DEFAULT_LLM_ROLE_MODELS["small_model"],
        DEFAULT_LLM_ROLE_MODELS["multimodal_model"],
    )
    by_field = {f.field: f for f in build_env_manifest().fields}
    assert all(
        not by_field[field].required and not by_field[field].required_in
        for field in ("large_model", "small_model", "multimodal_model")
    )
    assert (s.next_public_app_url, s.otel_resource_attributes) == ("http://localhost:3000", None)

    monkeypatch.setenv("DB_POOL_SIZE", "20")
    monkeypatch.setenv("DB_POOL_MAX_OVERFLOW", "25")
    overridden = Settings()
    assert (overridden.db_pool_size, overridden.db_pool_max_overflow) == (20, 25)


def _ai_alias_settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    for name in ("LLM_API_KEY", "AI_API_KEY", "ZAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Settings(_env_file=None)


@pytest.mark.no_db
def test_runtime_env_ai_key_alias_1_resolution_and_probe(monkeypatch, tmp_path: Path) -> None:
    assert _ai_alias_settings(monkeypatch, LLM_API_KEY="canonical").ai_api_key == "canonical"
    assert _ai_alias_settings(monkeypatch, AI_API_KEY="legacy-ai", ZAI_API_KEY="legacy-zai").ai_api_key == ""
    assert _ai_alias_settings(monkeypatch, LLM_API_KEY="", ZAI_API_KEY="old").ai_api_key == ""
    assert _ai_alias_settings(monkeypatch).ai_api_key == ""

    for name in ("LLM_API_KEY", "AI_API_KEY", "ZAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    for filename, content, expected in (
        ("legacy.env", "ZAI_API_KEY=old\nAI_API_KEY=old-ai\n", ""),
        ("canonical.env", "ZAI_API_KEY=old\nLLM_API_KEY=canonical\n", "canonical"),
    ):
        p = tmp_path / filename
        p.write_text(content, encoding="utf-8")
        assert Settings(_env_file=str(p)).ai_api_key == expected

    for env, expected_status in (
        ({"LLM_API_KEY": "canonical"}, "present"),
        ({"AI_API_KEY": "legacy-ai", "ZAI_API_KEY": "legacy-zai"}, "absent"),
    ):
        s = _ai_alias_settings(monkeypatch, **env)
        with patch("httpx.AsyncClient.get", AsyncMock(return_value=MagicMock(status_code=200))):
            assert asyncio.run(
                LlmCheck(
                    api_key=s.ai_api_key,
                    provider=s.ai_provider,
                    base_url=s.ai_base_url,
                ).probe()
            ).ok is (expected_status == "present")


_LLM_NAMES = ("LLM_PROVIDER", "AI_PROVIDER", "LLM_BASE_URL", "AI_BASE_URL")


def _llm_settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    for name in _LLM_NAMES:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Settings(_env_file=None)


@pytest.mark.no_db
def test_runtime_env_llm_alias_retired_provider_and_base_url(monkeypatch) -> None:
    default = _llm_settings(monkeypatch)
    legacy = _llm_settings(monkeypatch, AI_PROVIDER="legacy-provider", AI_BASE_URL="https://legacy.example/v1")
    assert legacy.ai_provider == default.ai_provider
    assert legacy.ai_base_url == default.ai_base_url

    canonical = _llm_settings(monkeypatch, LLM_PROVIDER="canon-provider", LLM_BASE_URL="https://canon.example/v1")
    assert canonical.ai_provider == "canon-provider"
    assert canonical.ai_base_url == "https://canon.example/v1"

    both = _llm_settings(monkeypatch, LLM_PROVIDER="canon-provider", AI_PROVIDER="legacy-provider")
    assert both.ai_provider == "canon-provider"


@pytest.mark.no_db
def test_telemetry_contract_resolves_alias_and_fails_closed_on_unknown_tier(monkeypatch) -> None:
    from pydantic import ValidationError

    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "deployment.environment=production")
    assert Settings(_env_file=None).environment == "prod"

    monkeypatch.setenv("ENVIRONMENT", "prod-eu")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "service.version=abc")
    with pytest.raises(ValidationError, match="deployment.environment"):
        Settings(_env_file=None)
