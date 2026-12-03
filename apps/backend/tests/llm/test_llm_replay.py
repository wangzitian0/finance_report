"""Replay of recorded calls and replay test-helper contracts (#3153).

Record again with: `LLM_API_KEY=<key> pytest --record-mode=rewrite tests/llm/test_llm_replay.py`.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from infra2_sdk.llm import DecodingSpec
from src.llm.extension.agent import CallSite, complete_text
from src.llm.extension.semantic_scoring import ai_semantic_score
from src.reconciliation.base.prompts import build_reconciliation_prompt
from tests._support.llm_replay import llm_body_matches, require_vcr_marker

pytestmark = pytest.mark.no_db

PROMPT = "Write a 400-word essay about the sea."
SAME_PAYMENT = build_reconciliation_prompt("GIRO SALARY ACME PTE LTD", "Monthly salary from Acme", 0, 100.0)
CASSETTE = Path(__file__).parent / "cassettes" / "test_llm_replay" / "test_the_recorded_reply_gives_a_high_score.yaml"


@pytest.mark.vcr
async def test_a_token_cap_of_20_stops_the_reply_of_the_provider(vcr_llm) -> None:
    """Recorded: `max_tokens` 20 in the request body gave a reply of 20 tokens. With `max_completion_tokens` the
    provider wrote 504 tokens. The replay matches the request body, so it fails if the cap leaves `max_tokens`."""
    reply = await complete_text(
        CallSite.RECONCILIATION_SEMANTIC_SCORE,
        "small",
        PROMPT,
        decoding=DecodingSpec(decoding_version="test.v1", thinking=False, max_tokens=20, timeout=60.0),
        max_attempts=1,
    )
    assert 0 < len(reply) < 200


@pytest.mark.vcr
async def test_the_recorded_reply_gives_a_high_score(vcr_llm) -> None:
    """The prompt that production builds, sent through the SDK agent, answered by the recorded reply."""
    assert await ai_semantic_score(SAME_PAYMENT) >= 80


@pytest.mark.vcr(str(CASSETTE), record_mode="none")
async def test_a_changed_prompt_has_no_recorded_reply(vcr_llm) -> None:
    """A recording answers only the request that it was recorded for, so a prompt change fails the replay."""
    changed = SAME_PAYMENT.replace("Monthly salary from Acme", "Office rent")
    with pytest.raises(Exception) as raised:
        await complete_text(
            CallSite.RECONCILIATION_SEMANTIC_SCORE,
            "small",
            changed,
            decoding=DecodingSpec(decoding_version="reconciliation.semantic_score.v1", thinking=False, timeout=30.0),
            max_attempts=1,
        )
    assert (
        "CannotOverwriteExistingCassetteException" in type(raised.value).__name__
        or "cassette" in str(raised.value).lower()
    )


def _request(body):
    return SimpleNamespace(body=body)


def test_the_body_matcher_accepts_equal_json_and_refuses_a_changed_value() -> None:
    llm_body_matches(_request(b'{"a": 1, "b": [1, 2]}'), _request('{"b": [1, 2], "a": 1}'))
    with pytest.raises(AssertionError, match="request body differs"):
        llm_body_matches(_request(b'{"max_tokens": 20}'), _request(b'{"max_tokens": 21}'))
    with pytest.raises(AssertionError):
        llm_body_matches(_request(b'{"do_sample": false}'), _request(None))


def test_the_body_matcher_does_not_equate_values_that_differ_on_the_wire() -> None:
    differing = [
        (b'{"a": true}', b'{"a": 1}'),
        (b'{"a": false}', b'{"a": 0}'),
        (b'{"max_tokens": 20}', b'{"max_tokens": 20.0}'),
        (None, b""),
        (b"", b"null"),
        (b"\xff\xfe", b"\xfe\xff"),
    ]
    for recorded, sent in differing:
        with pytest.raises(AssertionError):
            llm_body_matches(_request(recorded), _request(sent))


def test_a_test_that_lifts_the_model_block_needs_the_vcr_marker() -> None:
    config = SimpleNamespace(getoption=lambda _name, default=False: False)
    without = SimpleNamespace(node=SimpleNamespace(get_closest_marker=lambda _name: None), config=config)
    with_marker = SimpleNamespace(
        node=SimpleNamespace(get_closest_marker=lambda name: object() if name == "vcr" else None), config=config
    )
    require_vcr_marker(with_marker)
    with pytest.raises(pytest.fail.Exception, match="needs @pytest.mark.vcr"):
        require_vcr_marker(without)


def test_a_test_that_lifts_the_model_block_fails_when_recording_is_disabled() -> None:
    node = SimpleNamespace(get_closest_marker=lambda name: object() if name == "vcr" else None)
    off = SimpleNamespace(node=node, config=SimpleNamespace(getoption=lambda _name, default=False: True))
    on = SimpleNamespace(node=node, config=SimpleNamespace(getoption=lambda _name, default=False: False))
    require_vcr_marker(on)
    with pytest.raises(pytest.fail.Exception, match="disable-recording"):
        require_vcr_marker(off)
