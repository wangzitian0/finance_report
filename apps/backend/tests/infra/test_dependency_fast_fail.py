"""Fast-fail no-DB dependency and prompt-cache contract smoke tests (#3149)."""

from __future__ import annotations

import pytest
from infra2_sdk.llm import DecodingSpec

import src.config
from src.config import DEFAULT_LLM_MODEL, Settings
from src.extraction.base.decoding import JSON_MAX_TOKENS
from src.extraction.base.types import RunHints
from src.extraction.extension.prompts.hints import run_prompt_digest
from src.llm.base.errors import ModelCallFailed, ModelFailureKind
from src.llm.extension.agent import CallSite, _agent

pytestmark = pytest.mark.no_db


def test_single_multimodal_model_config_and_fail_closed_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolve one single multimodal model consistently and reject blank LLM settings fail-closed."""
    for env_key in (
        "LLM_PROVIDER",
        "LLM_API_KEY",
        "LLM_BASE_URL",
        "LLM_LARGE_MODEL",
        "LLM_SMALL_MODEL",
        "LLM_MULTIMODAL_MODEL",
    ):
        monkeypatch.delenv(env_key, raising=False)

    cfg = Settings(LLM_API_KEY="test-key", _env_file=None)
    assert cfg.large_model == DEFAULT_LLM_MODEL
    assert cfg.small_model == DEFAULT_LLM_MODEL
    assert cfg.multimodal_model == DEFAULT_LLM_MODEL

    llm_settings = cfg.to_llm_settings()
    for role in ("large", "small", "multimodal"):
        assert llm_settings.role_model(role) == DEFAULT_LLM_MODEL

    blank_url = Settings(LLM_API_KEY="test-key", LLM_BASE_URL="   ", _env_file=None)
    with pytest.raises(ValueError, match="LLM_BASE_URL must not be blank"):
        blank_url.to_llm_settings()

    missing_key = Settings(LLM_API_KEY="", _env_file=None)
    with pytest.raises(ValueError):
        missing_key.to_llm_settings(allow_empty_api_key=False)

    monkeypatch.setattr(src.config, "settings", missing_key)
    with pytest.raises(ModelCallFailed) as exc_info:
        _agent(
            CallSite.EXTRACTION_STATEMENT,
            "multimodal",
            DecodingSpec(
                decoding_version="extraction.statement.v1",
                thinking=False,
                temperature=0.0,
                max_tokens=JSON_MAX_TOKENS,
                timeout=120.0,
            ),
            extra_body=None,
            max_attempts=1,
        )
    assert exc_info.value.kind == ModelFailureKind.NOT_CONFIGURED


def test_decoding_spec_escalation_contract_rejects_extra_body_overrides() -> None:
    """Reject raw extra_body thinking or max_tokens overrides and accept DecodingSpec escalation."""
    spec = DecodingSpec(
        decoding_version="extraction.statement.v1",
        thinking="high",
        temperature=0.0,
        max_tokens=JSON_MAX_TOKENS,
        timeout=120.0,
    )
    assert spec.thinking == "high"
    assert spec.max_tokens == JSON_MAX_TOKENS

    for key in ("thinking", "max_tokens"):
        with pytest.raises(ValueError, match="DecodingSpec"):
            _agent(
                CallSite.EXTRACTION_STATEMENT,
                "multimodal",
                spec,
                extra_body={key: "override"},
                max_attempts=1,
            )


def test_run_prompt_digest_changes_on_model_and_few_shot_updates() -> None:
    """Change run_prompt_digest whenever template_version, model, hints, or few_shot_examples change."""
    base_hints = RunHints()
    base = run_prompt_digest("v1", DEFAULT_LLM_MODEL, base_hints, few_shot_examples=())
    assert base == run_prompt_digest("v1", DEFAULT_LLM_MODEL, base_hints, few_shot_examples=())

    assert run_prompt_digest("v2", DEFAULT_LLM_MODEL, base_hints, few_shot_examples=()) != base
    assert run_prompt_digest("v1", "other-model", base_hints, few_shot_examples=()) != base
    assert run_prompt_digest("v1", DEFAULT_LLM_MODEL, RunHints(keywords=("FX",)), few_shot_examples=()) != base
    assert (
        run_prompt_digest(
            "v1",
            DEFAULT_LLM_MODEL,
            base_hints,
            few_shot_examples=({"description": "TRANSFER TO SAVINGS", "category": "TRANSFER"},),
        )
        != base
    )
