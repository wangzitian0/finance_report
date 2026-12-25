import re

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.advisor.orm.chat import ChatMessage, ChatSession
from src.advisor.base.guardrails import StreamRedactor, redact_sensitive
from src.config import settings
from src.identity.extension.sql import User
from src.observability import pii_redaction
from src.observability.audit import _redact_detected_pii
from src.observability.pii_redaction import PIIType, detect_pii


@pytest.mark.no_db
def test_detect_pii_skips_date_like_and_zero_heavy_numbers() -> None:
    original_patterns = pii_redaction.PII_PATTERNS
    pii_redaction.PII_PATTERNS = [(PIIType.BANK_ACCOUNT, re.compile(r"\b\d{8,12}\b"))]
    try:
        matches = detect_pii("Values: 20240301 90000000 812345678")
    finally:
        pii_redaction.PII_PATTERNS = original_patterns
    assert [m.original for m in matches] == ["812345678"]


@pytest.mark.no_db
def test_redact_detected_pii_preserves_canonical_uuids() -> None:
    text = "run=81234567-be7e-4746-ab80-cd0dfec38d82 phone=91234567"
    assert _redact_detected_pii(text) == "run=81234567-be7e-4746-ab80-cd0dfec38d82 phone=[PHONE]"


@pytest.mark.no_db
@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("My PIN is 4821", "4821"),
        ("OTP 482913", "482913"),
        ("CVV 123", "123"),
        ("my password is hunter2", "hunter2"),
        ("Bearer eyJhbGciOiJIUzI1NiJ9" + ".supersecret.sig", "supersecret"),
        ("api_key=" + "mysecret" + "apikey123", "mysecret" + "apikey123"),
        ("token sk-live" + "-secret987654321", "sk-live" + "-secret987654321"),
    ],
)
@pytest.mark.parametrize("chunk_size", [1, 3, 5, 16, 48, 64])
def test_redact_sensitive_and_stream_redactor_mask_labeled_credentials(text: str, secret: str, chunk_size: int) -> None:
    for prefix in ("", "x" * 55 + " "):
        full_text = f"{prefix}{text} ok"
        redacted = redact_sensitive(full_text)
        assert secret not in redacted and "[REDACTED]" in redacted
        redactor = StreamRedactor()
        streamed = (
            "".join(redactor.process(full_text[i : i + chunk_size]) for i in range(0, len(full_text), chunk_size))
            + redactor.flush()
        )
        assert streamed == redacted and secret not in streamed


@pytest.mark.no_db
@pytest.mark.parametrize(
    "text",
    [
        "my 2024 income is 5000",
        "How much did I spend on shopping last month?",
        "What is the promo code fee on my statement?",
        "我的PIN码是多少",
    ],
)
def test_redact_sensitive_leaves_benign_financial_questions_unchanged(text: str) -> None:
    assert redact_sensitive(text) == text
    redactor = StreamRedactor()
    streamed = "".join(redactor.process(text[i : i + 3]) for i in range(0, len(text), 3)) + redactor.flush()
    assert streamed == text


@pytest.mark.no_db
def test_stream_redactor_tail_buffer_and_empty_flush() -> None:
    redactor = StreamRedactor(tail_size=10)
    assert redactor.process("Hello") == ""
    assert redactor.process(" World") == "H"
    assert redactor.flush() == "ello World"
    assert StreamRedactor(tail_size=10).flush() == ""


async def test_chat_endpoint_redacts_credentials_before_persistence_and_llm(
    client: AsyncClient, db: AsyncSession, test_user: User, fake_llm, monkeypatch
) -> None:
    """#3296: PIN/OTP/CVV/password must never hit PostgreSQL chat_messages, session title, or LLM payloads."""
    monkeypatch.setattr(settings, "ai_api_key", "synthetic-test-key")
    sent = fake_llm("Advisory guidance.")
    jwt_tok = "eyJhbGciOiJIUzI1NiJ9" + ".supersecret.sig"
    sk_tok = "sk-live" + "-secret987654321"
    api_tok = "mysecret" + "apikey123"
    pwd_tok = "Hunter2" + "Secret!"
    secrets = ("4821", "482913", "789", pwd_tok, jwt_tok, sk_tok, api_tok)
    prompt = (
        f"My PIN is 4821, OTP 482913, CVV 789, password={pwd_tok}, "
        f"Bearer {jwt_tok}, api_key={api_tok}, key={sk_tok}. Please advise."
    )

    resp = await client.post("/chat", json={"message": prompt})
    assert resp.status_code == 200, resp.text

    request_parts: list[str] = []
    for req_msgs in sent.requests:
        for msg in req_msgs:
            if getattr(msg, "instructions", None):
                request_parts.append(str(msg.instructions))
            for part in getattr(msg, "parts", ()):
                content = getattr(part, "content", None)
                if content is not None:
                    request_parts.append(str(content))
    outbound_payload = "\n".join(request_parts) + "\n" + str(list(sent))
    assert "[REDACTED]" in outbound_payload
    for secret in secrets:
        assert secret not in outbound_payload

    user_id = test_user.id
    db.expire_all()
    sessions = (await db.execute(select(ChatSession).where(ChatSession.user_id == user_id))).scalars().all()
    messages = (
        (await db.execute(select(ChatMessage).where(ChatMessage.session_id.in_([s.id for s in sessions]))))
        .scalars()
        .all()
    )
    assert sessions and messages
    persisted_text = " ".join([*(s.title or "" for s in sessions), *(m.content for m in messages)])
    assert "[REDACTED]" in persisted_text
    for secret in secrets:
        assert secret not in persisted_text
