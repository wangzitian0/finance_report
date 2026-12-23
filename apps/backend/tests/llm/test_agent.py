"""The one model entry point: content parts, the fake model, the request guard and the error text (#3153)."""

import asyncio

import pytest
from infra2_sdk.llm import DecodingSpec
from pydantic_ai import BinaryContent, ImageUrl
from pydantic_ai.exceptions import ModelHTTPError

import src.llm.extension.agent as agent_module
from src.llm import ModelCallFailed, ModelFailureKind
from src.llm.extension.agent import (
    CallSite,
    complete_text,
    iterate_text,
    to_message_history,
    to_user_content,
)

pytestmark = pytest.mark.no_db

DECODING = DecodingSpec(decoding_version="test.v1", thinking=False, timeout=5.0)
SITE = CallSite.RECONCILIATION_SEMANTIC_SCORE


def test_to_user_content_maps_the_media_dicts_to_parts() -> None:
    parts = to_user_content(
        [
            {"type": "text", "text": "read the page"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
            "plain",
        ]
    )
    assert parts[0] == "read the page" and parts[2] == "plain"
    assert isinstance(parts[1], ImageUrl) and parts[1].url == "data:image/png;base64,AAAA"
    assert to_user_content("one string") == "one string"
    with pytest.raises(ValueError, match="Unsupported content part: 'audio'"):
        to_user_content([{"type": "audio"}])


def test_to_user_content_maps_a_file_part_to_binary_content() -> None:
    import base64

    data = base64.b64encode(b"%PDF-1.4 test").decode()
    (part,) = to_user_content(
        [{"type": "file", "file": {"filename": "s.pdf", "file_data": f"data:application/pdf;base64,{data}"}}]
    )
    assert isinstance(part, BinaryContent) and part.data == b"%PDF-1.4 test" and part.media_type == "application/pdf"
    with pytest.raises(ValueError, match="base64 data URI"):
        to_user_content([{"type": "file", "file": {"file_data": "https://example.com/s.pdf"}}])


async def test_a_model_error_does_not_carry_the_prompt_or_the_provider_body(fake_llm) -> None:
    """#3058: the error text that a caller logs holds the class, the status and the provider code only."""

    def fail(content):
        raise ModelHTTPError(
            status_code=429, model_name="m", body={"error": {"code": "1302", "message": f"echo {content}"}}
        )

    fake_llm(fail)
    with pytest.raises(ModelCallFailed) as raised:
        await complete_text(SITE, "small", "SECRET-ACCOUNT-1234", decoding=DECODING, max_attempts=1)
    error = raised.value
    assert error.kind is ModelFailureKind.RATE_LIMIT and "429" in str(error)
    # Neither the message of the error nor the text of its cause holds the prompt.
    assert "SECRET-ACCOUNT-1234" not in str(error) and "SECRET-ACCOUNT-1234" not in str(error.__cause__)


def test_a_file_part_with_a_bad_payload_is_refused_not_turned_into_an_empty_document() -> None:
    import base64

    good = base64.b64encode(b"%PDF").decode()
    for bad in (
        {"type": "file", "file": {"file_data": "data:application/pdf;base64,@@@@"}},
        {"type": "file", "file": {"file_data": f"data:application/pdf;base64,{good[:4]}@{good[4:]}"}},
        {"type": "file", "file": {"file_data": "data:application/pdf;base64,"}},
        {"type": "file", "file": {"file_data": "data:application/pdf;base64"}},
        {"type": "file", "file": {"file_data": f"data:;base64,{good}"}},
        {"type": "file", "file": {"file_data": f"DATA:application/pdf;base64,{good}"}},
        {"type": "file", "file": {}},
        {"type": "file", "file": "text"},
        {"type": "file"},
        {"type": "image_url"},
        {"type": "image_url", "image_url": "https://example.com/a.png"},
    ):
        with pytest.raises(ValueError):
            to_user_content([bad])


async def test_system_and_history_reach_the_model_as_instructions_and_earlier_turns(fake_llm) -> None:
    sent = fake_llm("reply")
    history = [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}]
    assert await complete_text(SITE, "small", "q2", decoding=DECODING, system="Be brief.", history=history) == "reply"
    request = sent.requests[0]
    assert sent == ["q2"] and request[-1].instructions == "Be brief."
    assert [type(message).__name__ for message in request] == ["ModelRequest", "ModelResponse", "ModelRequest"]
    assert (request[0].parts[0].content, request[1].parts[0].content) == ("q1", "a1")
    assert (
        "".join(
            [
                piece
                async for piece in iterate_text(
                    SITE, "small", "q3", decoding=DECODING, system="Be brief.", history=history
                )
            ]
        )
        == "reply"
    )
    assert sent.requests[1][-1].instructions == "Be brief." and len(sent.requests[1]) == 3
    # No system and no history is the same call as before.
    await complete_text(SITE, "small", "plain", decoding=DECODING)
    assert len(sent.requests[2]) == 1 and sent.requests[2][0].instructions is None


def test_history_accepts_user_and_assistant_turns_only() -> None:
    assert to_message_history([]) == []
    with pytest.raises(ValueError, match="Unsupported history role: 'system'"):
        to_message_history([{"role": "system", "content": "a system prompt is not a turn"}])


@pytest.mark.parametrize(
    ("exc_factory", "expected_kind"),
    [
        (
            lambda: ModelHTTPError(
                status_code=429, model_name="m", body={"error": {"message": "PROMPT_SECRET_MARKER"}}
            ),
            ModelFailureKind.RATE_LIMIT,
        ),
        (
            lambda: __import__("pydantic_ai.exceptions", fromlist=["ContentFilterError"]).ContentFilterError(
                "PROMPT_SECRET_MARKER"
            ),
            ModelFailureKind.BAD_REPLY,
        ),
        (
            lambda: __import__("pydantic_ai.exceptions", fromlist=["UnexpectedModelBehavior"]).UnexpectedModelBehavior(
                "PROMPT_SECRET_MARKER"
            ),
            ModelFailureKind.BAD_REPLY,
        ),
        (lambda: RuntimeError("PROMPT_SECRET_MARKER"), ModelFailureKind.UNCLASSIFIED),
    ],
)
async def test_failed_model_calls_log_only_class_not_raw_summary(fake_llm, exc_factory, expected_kind) -> None:
    """#3058: model failures across complete_text and iterate_text never log prompt/provider text."""
    from tests._support.log_capture import capture_structured_logs

    def fail(_content):
        raise exc_factory()

    fake_llm(fail)
    with capture_structured_logs() as logs:
        with pytest.raises(ModelCallFailed) as r1:
            await complete_text(SITE, "small", "PROMPT_SECRET_MARKER", decoding=DECODING, max_attempts=1)
        with pytest.raises(ModelCallFailed) as r2:
            async for _piece in iterate_text(SITE, "small", "PROMPT_SECRET_MARKER", decoding=DECODING, max_attempts=1):
                pass

    for raised in (r1, r2):
        assert raised.value.kind is expected_kind
        assert "PROMPT_SECRET_MARKER" not in raised.value.summary
        assert "PROMPT_SECRET_MARKER" not in str(raised.value)
    model_logs = [entry for entry in logs if entry.get("event") == "Model call failed"]
    assert len(model_logs) == 2
    for entry in model_logs:
        assert "PROMPT_SECRET_MARKER" not in repr(entry)
        assert "summary" not in entry and "error_class" in entry
