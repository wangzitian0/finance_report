from __future__ import annotations

import re
from urllib.parse import urlparse

_AUTH_HEADER_RE = re.compile(r"(?i)\b(cookie|set-cookie|authorization)\s*:\s*[^\r\n]+")
_ACCESS_TOKEN_COOKIE_RE = re.compile(r"(?i)\b(finance_access_token)\s*=\s*[^\s;'\"']+")


def redact_playwright_auth_headers(text: str) -> str:
    return _ACCESS_TOKEN_COOKIE_RE.sub(r"\1=[REDACTED]", _AUTH_HEADER_RE.sub(r"\1: [REDACTED]", text))


def build_auth_cookie(app_url: str, access_token: str) -> dict[str, object]:
    parsed = urlparse(app_url)
    if not parsed.hostname:
        raise ValueError(f"APP_URL must include a hostname for auth cookie injection: {app_url}")
    cookie: dict[str, object] = {
        "name": "finance_access_token",
        "value": str(access_token),
        "domain": parsed.hostname,
        "path": "/",
        "httpOnly": True,
        "sameSite": "Lax",
    }
    if parsed.scheme == "https":
        cookie["secure"] = True
    return cookie
