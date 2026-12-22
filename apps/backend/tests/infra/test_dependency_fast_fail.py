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
