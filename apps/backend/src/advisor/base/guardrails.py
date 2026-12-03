"""Prompt guardrails: language, redaction, disclaimer.

Moved from ``src/services/ai_advisor/_guardrails.py`` (#1671 Wave B) — pure
text predicates and transforms, no I/O, so they live in ``base/``.
"""

from __future__ import annotations

import hashlib
import re

from src.advisor.base.constants import (
    DISCLAIMER_BY_LANG,
    SENSITIVE_API_KEY_RE,
    SENSITIVE_BEARER_RE,
    SENSITIVE_NUMBER_RE,
    SENSITIVE_PASSWORD_RE,
    SENSITIVE_PATTERNS,
    SENSITIVE_SECRET_CODE_RE,
    SENSITIVE_SK_TOKEN_RE,
)
from src.advisor.base.prompt import DISCLAIMER_EN


def detect_language(message: str) -> str:
    """Detect message language based on CJK presence."""
    if re.search(r"[\u4e00-\u9fff]", message):
        return "zh"
    return "en"


def normalize_question(message: str) -> str:
    """Normalize question string for caching while preserving Unicode letters and digits."""
    cleaned = re.sub(r"\s+", " ", message.strip().lower())
    normalized = re.sub(r"\s+", " ", re.sub(r"[^\w\s]|_", "", cleaned)).strip()
    if normalized:
        return normalized
    return hashlib.sha1(message.encode("utf-8")).hexdigest()


def redact_sensitive(text: str) -> str:
    """Redact sensitive numbers, labeled credentials, and tokens to avoid leaks."""
    redacted = SENSITIVE_BEARER_RE.sub(r"\1[REDACTED]", text)
    redacted = SENSITIVE_API_KEY_RE.sub(r"\1[REDACTED]", redacted)
    redacted = SENSITIVE_SK_TOKEN_RE.sub("[REDACTED]", redacted)
    redacted = SENSITIVE_NUMBER_RE.sub("[REDACTED]", redacted)
    redacted = SENSITIVE_SECRET_CODE_RE.sub(r"\1[REDACTED]", redacted)
    return SENSITIVE_PASSWORD_RE.sub(r"\1[REDACTED]", redacted)


def ensure_disclaimer(text: str, language: str) -> str:
    """Ensure the output ends with the disclaimer."""
    disclaimer = DISCLAIMER_BY_LANG.get(language, DISCLAIMER_EN)
    if text.strip().endswith(disclaimer):
        return text
    if not text.endswith("\n"):
        text += "\n\n"
    return f"{text}{disclaimer}"


class StreamRedactor:
    """Streaming redactor that masks sensitive numbers without breaking chunks.

    ``tail_size`` must be at least 19, the length of the longest card pattern. A digit run without a separator stays
    whole in the buffer until it ends; the cost grows with the run, which a model reply does not reach in practice.
    """

    def __init__(self, tail_size: int = 64) -> None:
        self._tail_size = tail_size
        self._buffer = ""

    def process(self, chunk: str) -> str:
        combined = self._buffer + chunk
        cut = len(combined) - self._tail_size
        if cut <= 0:
            self._buffer = combined
            return ""
        # Hold any sensitive match that crosses the cut so streamed deltas never split a secret across chunks (#3209, #3218).
        while True:
            next_cut = cut
            for pattern in SENSITIVE_PATTERNS:
                for match in pattern.finditer(combined):
                    if match.start() < cut < match.end():
                        next_cut = min(next_cut, match.start())
                        break
            if next_cut == cut:
                break
            cut = next_cut
        self._buffer = combined[cut:]
        return redact_sensitive(combined[:cut])

    def flush(self) -> str:
        if not self._buffer:
            return ""
        output = redact_sensitive(self._buffer)
        self._buffer = ""
        return output
