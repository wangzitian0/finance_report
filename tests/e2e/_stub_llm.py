"""Lightweight OpenAI-compatible SSE/JSON stub LLM server for PR CI browser E2E."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import re
import struct
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

_GXS_TRANSACTIONS: tuple[dict[str, Any], ...] = (
    {
        "date": "2025-03-02",
        "description": "Interest Earned",
        "amount": "1.20",
        "direction": "IN",
        "reference": None,
        "currency": "SGD",
        "balance_after": "8501.20",
        "page": 1,
    },
    {
        "date": "2025-03-03",
        "description": "PayNow from ALVIN GOH",
        "amount": "450.00",
        "direction": "IN",
        "reference": None,
        "currency": "SGD",
        "balance_after": "8951.20",
        "page": 1,
    },
    {
        "date": "2025-03-05",
        "description": "Payment to GrabPay Wallet",
        "amount": "120.00",
        "direction": "OUT",
        "reference": None,
        "currency": "SGD",
        "balance_after": "8831.20",
        "page": 1,
    },
    {
        "date": "2025-03-09",
        "description": "Interest Earned",
        "amount": "1.22",
        "direction": "IN",
        "reference": None,
        "currency": "SGD",
        "balance_after": "8832.42",
        "page": 1,
    },
    {
        "date": "2025-03-14",
        "description": "PayNow to MERCHANT HAWKER",
        "amount": "45.60",
        "direction": "OUT",
        "reference": None,
        "currency": "SGD",
        "balance_after": "8786.82",
        "page": 1,
    },
    {
        "date": "2025-03-18",
        "description": "Interest Earned",
        "amount": "1.18",
        "direction": "IN",
        "reference": None,
        "currency": "SGD",
        "balance_after": "8788.00",
        "page": 1,
    },
    {
        "date": "2025-03-26",
        "description": "Payment to GrabPay Wallet",
        "amount": "80.00",
        "direction": "OUT",
        "reference": None,
        "currency": "SGD",
        "balance_after": "8708.00",
        "page": 1,
    },
    {
        "date": "2025-03-30",
        "description": "Interest Earned",
        "amount": "1.21",
        "direction": "IN",
        "reference": None,
        "currency": "SGD",
        "balance_after": "8709.21",
        "page": 1,
    },
)

_INDEX_LINE_RE = re.compile(r'^\s*\{.*"index"\s*:\s*(\d+).*\}\s*$')


def _flatten_prompt(messages: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    parts.append(str(item.get("text") or ""))
    return "\n".join(parts)


# A picture can carry the statement that the stubbed model reads off it, in a PNG text chunk. The answer then
# depends on the bytes that reached the model: a journey that gets these rows back has had its picture read.
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PICTURE_KEYWORD = b"stub-statement\x00"


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def picture_of_statement(statement: dict[str, Any], *, width: int = 64, height: int = 96) -> bytes:
    """A grey PNG that carries ``statement`` for the stubbed model."""
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)  # 8-bit greyscale
    pixels = b"".join(b"\x00" + bytes((x * y) % 256 for x in range(width)) for y in range(height))
    return (
        _PNG_SIGNATURE
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"tEXt", _PICTURE_KEYWORD + json.dumps(statement).encode("ascii"))
        + _png_chunk(b"IDAT", zlib.compress(pixels))
        + _png_chunk(b"IEND", b"")
    )


def _statement_in_picture(picture: bytes) -> dict[str, Any] | None:
    if not picture.startswith(_PNG_SIGNATURE):
        return None
    offset = len(_PNG_SIGNATURE)
    while offset + 8 <= len(picture):
        (length,) = struct.unpack_from(">I", picture, offset)
        kind, data = picture[offset + 4 : offset + 8], picture[offset + 8 : offset + 8 + length]
        if kind == b"tEXt" and data.startswith(_PICTURE_KEYWORD):
            return json.loads(data[len(_PICTURE_KEYWORD) :])
        offset += 12 + length
    return None


def read_pictures(messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The statement of the first picture of the request that carries one, with each row marked by its bytes."""
    for msg in messages:
        content = msg.get("content")
        for item in content if isinstance(content, list) else []:
            if not (isinstance(item, dict) and item.get("type") == "image_url"):
                continue
            url = str((item.get("image_url") or {}).get("url") or "")
            header, _, payload = url.partition(",")
            if not (header.startswith("data:image/") and header.endswith(";base64")):
                continue
            try:
                picture = base64.b64decode(payload, validate=True)
            except (binascii.Error, ValueError):
                continue
            statement = _statement_in_picture(picture)
            if statement is None:
                continue
            seen = picture_mark(picture)
            rows = [{**row, "description": f"{row['description']} {seen}"} for row in statement["transactions"]]
            return {**statement, "transactions": rows}
    return None


def picture_mark(picture: bytes) -> str:
    """What the stubbed model adds to each row it reads off a picture: a digest of the bytes it received."""
    return f"[picture {hashlib.sha256(picture).hexdigest()[:12]}]"


def _classify_row(row: dict[str, Any]) -> tuple[str, str]:
    desc = str(row.get("description") or "").lower()
    money_in = str(row.get("direction") or "").upper() == "IN"
    if "income tax" in desc and not money_in:
        return "INCOME_TAX", "Income tax payment"
    if "interest" in desc:
        return ("INTEREST", "Interest income entry") if money_in else ("INTEREST_EXPENSE", "Interest paid")
    if "hawker" in desc or "dining" in desc:
        return "DINING", "Dining expense"
    if "grab" in desc or "transport" in desc:
        return "TRANSPORT", "Transport payment"
    if "paynow" in desc or "transfer" in desc:
        return "OTHER_INCOME" if money_in else "OTHER_EXPENSE", "PayNow movement"
    return ("OTHER_INCOME", "Default income") if money_in else ("OTHER_EXPENSE", "Default expense")


def _account_nature(name: str) -> str | None:
    """What the stubbed model says an account is, from words that no rule of the product reads."""
    lowered = name.lower()
    if "instalment" in lowered:
        return "loan"
    if "endowment" in lowered:
        return "retirement_and_insurance"
    return None


def build_stub_content(prompt_text: str, picture: dict[str, Any] | None = None) -> str:
    """Return structured JSON (extraction or classification) or chat text based on prompt context."""
    if "Say what each account of one person holds" in prompt_text:
        accounts = [json.loads(line) for line in prompt_text.splitlines() if _INDEX_LINE_RE.match(line)]
        return json.dumps(
            [{"index": row["index"], "nature": _account_nature(str(row.get("name") or ""))} for row in accounts]
        )

    if "Classify each personal-finance transaction" in prompt_text:
        proposals: list[dict[str, Any]] = []
        for line in prompt_text.splitlines():
            if not _INDEX_LINE_RE.match(line):
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            category, reason = _classify_row(row)
            proposals.append(
                {
                    "index": int(row["index"]),
                    "category": category,
                    "confidence": 92,
                    "reason": reason,
                }
            )
        return json.dumps(proposals)

    if "financial statement parser" in prompt_text or "brokerage / securities statement parser" in prompt_text:
        if picture is not None:
            if "HEADER & BALANCES CHECK ONLY" in prompt_text:
                return json.dumps({**picture, "transactions": []})
            if "TRANSACTION ROWS EXTRACTION" in prompt_text:
                return json.dumps({**picture, "opening_balance": None, "closing_balance": None})
            return json.dumps(picture)
        mismatch = "MISMATCH" in prompt_text.upper()
        closing = "9999.00" if mismatch else "8709.21"
        base_meta: dict[str, Any] = {
            "institution": "GXS",
            "account_last4": "9912",
            "currency": "SGD",
            "period_start": "2025-03-01",
            "period_end": "2025-03-31",
            "opening_balance": "8500.00",
            "closing_balance": closing,
        }
        if "HEADER & BALANCES CHECK ONLY" in prompt_text:
            return json.dumps({**base_meta, "transactions": []})
        if "TRANSACTION ROWS EXTRACTION" in prompt_text:
            return json.dumps(
                {
                    "institution": "GXS",
                    "account_last4": "9912",
                    "currency": "SGD",
                    "period_start": "2025-03-01",
                    "period_end": "2025-03-31",
                    "opening_balance": None,
                    "closing_balance": None,
                    "transactions": list(_GXS_TRANSACTIONS),
                }
            )
        return json.dumps({**base_meta, "transactions": list(_GXS_TRANSACTIONS)})

    return "This is a deterministic local stub advisor summary. The above analysis is for reference only."


class StubLlmHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if self.path in {"/health", "/v1/health"}:
            self._send_json(200, {"status": "ok"})
            return
        if self.path in {"/v1/models", "/models"}:
            self._send_json(
                200,
                {"object": "list", "data": [{"id": "glm-5.3-flash", "object": "model"}]},
            )
            return
        self._send_json(404, {"error": f"Unknown path: {self.path}"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path not in {"/v1/chat/completions", "/chat/completions"}:
            self._send_json(404, {"error": f"Unknown path: {self.path}"})
            return
        length = int(self.headers.get("Content-Length") or "0")
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        model = str(body.get("model") or "glm-5.3-flash")
        messages = body.get("messages") if isinstance(body.get("messages"), list) else []
        prompt_text = _flatten_prompt(messages)
        content_text = build_stub_content(prompt_text, read_pictures(messages))

        if not body.get("stream"):
            self._send_json(
                200,
                {
                    "id": "chatcmpl-stub",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": content_text},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
                },
            )
            return

        mid = max(1, len(content_text) // 2)
        chunks = [content_text[:mid], content_text[mid:]] if len(content_text) > 1 else [content_text]
        frames: list[bytes] = []
        created = int(time.time())
        for idx, chunk in enumerate(chunks):
            delta: dict[str, Any] = {"content": chunk}
            if idx == 0:
                delta["role"] = "assistant"
            payload = {
                "id": "chatcmpl-stub",
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
            }
            frames.append(f"data: {json.dumps(payload)}\n\n".encode("utf-8"))
        stop_payload = {
            "id": "chatcmpl-stub",
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
        }
        frames.append(f"data: {json.dumps(stop_payload)}\n\n".encode("utf-8"))
        frames.append(b"data: [DONE]\n\n")

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        for frame in frames:
            self.wfile.write(frame)
            self.wfile.flush()
        self.close_connection = True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), StubLlmHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
