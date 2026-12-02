import re

import pytest

from src.advisor.base.guardrails import StreamRedactor, redact_sensitive
from src.observability import pii_redaction
from src.observability.audit import _redact_detected_pii
from src.observability.pii_redaction import PIIType, detect_pii

pytestmark = pytest.mark.no_db


def test_detect_pii_skips_date_like_and_zero_heavy_numbers() -> None:
    original_patterns = pii_redaction.PII_PATTERNS
    pii_redaction.PII_PATTERNS = [(PIIType.BANK_ACCOUNT, re.compile(r"\b\d{8,12}\b"))]
    try:
        matches = detect_pii("Values: 20240301 90000000 812345678")
    finally:
        pii_redaction.PII_PATTERNS = original_patterns
    assert [m.original for m in matches] == ["812345678"]


def test_redact_detected_pii_preserves_canonical_uuids() -> None:
    text = "run=81234567-be7e-4746-ab80-cd0dfec38d82 phone=91234567"
    assert _redact_detected_pii(text) == "run=81234567-be7e-4746-ab80-cd0dfec38d82 phone=[PHONE]"


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("My PIN is 4821", "4821"),
        ("OTP 482913", "482913"),
        ("CVV 123", "123"),
        ("my password is hunter2", "hunter2"),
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


def test_stream_redactor_tail_buffer_and_empty_flush() -> None:
    redactor = StreamRedactor(tail_size=10)
    assert redactor.process("Hello") == ""
    assert redactor.process(" World") == "H"
    assert redactor.flush() == "ello World"
    assert StreamRedactor(tail_size=10).flush() == ""
