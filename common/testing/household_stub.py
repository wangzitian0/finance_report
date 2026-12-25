"""The model, answered from the truth ledger: an OpenAI-compatible server on this host.

It answers what an ideal model would read. For a parse request it looks at the page images it was
sent, finds which statement and pages they are from their markers, and states what the ledger says
those pages print. For a classification request it names the category the ledger states for each
row.

A recorded real-model reply would take the place of ``ModelStub.extraction_reply``: an
``ExtractionCall`` names what was asked (statement, kind of call, pages) without any detail of the
run, so it can key a recording.
"""

from __future__ import annotations

import base64
import json
import re
import threading
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from common.testing import household_pdf
from common.testing.household_client import RunFailed
from common.testing.household_ledger import PDF, Ledger, Statement

STUB_CONFIDENCE = 95
CLASSIFY_PROMPT = "Classify each personal-finance transaction"
PAYERS_PROMPT = "These are the payers and payees on the bank and card statements"
NATURE_PROMPT = "Say what each account of one person holds"
PARSER_PROMPT = "financial statement parser"
BROKERAGE_PROMPT = "securities statement parser"
META_PROMPTS = ("HEADER & BALANCES CHECK ONLY", "DOCUMENT METADATA")
CHECKPOINTS_PROMPT = "PAGE CHECKPOINTS CALIBER ONLY"
# A part of a long document carries its first page for the headers only.
CONTEXT_PROMPTS = ("included only as context", "for column/currency context ONLY")
_INDEX_LINE = re.compile(r'^\s*\{.*"index"\s*:\s*\d+.*\}\s*$')

RowKey = tuple[str, str, Decimal, str, str]


def _row_key(day: str, direction: str, amount: Decimal, currency: str, text: str) -> RowKey:
    return day, direction.upper(), amount, currency, text


def _statement_answers(ledger: Ledger, statement: Statement) -> dict[RowKey, str | None]:
    """The answer to each row one statement prints; None for a row the model gives no answer for."""
    currency = ledger.accounts[statement.account].currency
    answers: dict[RowKey, str | None] = {}
    for row, text in ledger.listed(statement):
        direction = "IN" if row.amount > 0 else "OUT"
        key = _row_key(row.day.isoformat(), direction, abs(row.amount), currency, text)
        answers[key] = None if row.unanswered else row.category
    return answers


@dataclass(frozen=True, slots=True)
class ExtractionCall:
    statement_id: str
    kind: str  # "meta", "rows", "checkpoints" or "positions"
    pages: tuple[int, ...]


def _amount(value: Decimal | None) -> str | None:
    return None if value is None else f"{value:.2f}"


class ModelStub:
    """Serves the ledger's answers and remembers which of them the product asked for."""

    def __init__(self, ledger: Ledger) -> None:
        self.statements = {s.id: _statement_answers(ledger, s) for s in ledger.statements}
        self.answers: dict[RowKey, str | None] = {}
        for answers in self.statements.values():
            self.answers.update(answers)
        printed = [household_pdf.document(ledger, s) for s in ledger.statements if s.format == PDF]
        self.documents = {d.index: d for d in printed}
        self.by_id = {d.statement.id: d for d in printed}
        self.calls: Counter[str] = Counter()
        self.answered: set[RowKey] = set()
        self.read: set[tuple[str, int]] = set()
        self.unknown_rows: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self._server: ThreadingHTTPServer | None = None

    def learn(self, ledger: Ledger, prefix: str) -> None:
        """Answer the rows of another book too; ``check`` knows its statements as ``prefix`` + id."""
        for statement in ledger.statements:
            answers = _statement_answers(ledger, statement)
            self.statements[prefix + statement.id] = answers
            self.answers.update(answers)

    def begin(self) -> None:
        """Forget what the previous upload order asked."""
        self.answered.clear()
        self.read.clear()
        self.unknown_rows.clear()
        self.errors.clear()

    def check(self, statement_ids: Sequence[str]) -> dict[str, int]:
        """Fail unless every row of these statements was read and every row the ledger answers answered.

        The product reads a failed or empty model answer as "no suggestion" and goes on, so the
        books would look like a measurement of the product while they measure the stub.
        """
        if self.errors:
            raise RunFailed(f"the model stub failed {len(self.errors)} times: {self.errors[:3]}")
        if self.unknown_rows:
            raise RunFailed(f"the stub did not know the rows the product asked about: {self.unknown_rows[:3]}")
        rows: dict[RowKey, str | None] = {}
        for statement_id in statement_ids:
            rows.update(self.statements[statement_id])
        expected = {key for key, answer in rows.items() if answer is not None}
        silent = sorted(expected - self.answered)
        if not expected or silent:
            raise RunFailed(
                f"the model stub answered {len(expected) - len(silent)} of the {len(expected)} rows "
                f"the ledger answers; without an answer: {silent[:3]}"
            )
        pages = {
            (statement_id, page.number)
            for statement_id in statement_ids
            if statement_id in self.by_id
            for page in self.by_id[statement_id].pages
            if page.rows or page.positions
        }
        if unread := sorted(pages - self.read):
            raise RunFailed(f"{len(unread)} PDF pages whose rows or holdings no call asked for: {unread[:3]}")
        return {
            "rows the ledger answers": len(expected),
            "answered by the stub": len(expected) - len(silent),
            "left without an answer by design": len(rows) - len(expected),
            "pdf pages with rows read": len(pages),
        }

    def extraction_reply(self, call: ExtractionCall) -> dict[str, Any]:
        """What an ideal model reads on the pages of one call."""
        document = self.by_id[call.statement_id]
        pages = [document.pages[number - 1] for number in call.pages]
        if call.kind == "positions":
            return self._holdings(document, pages)
        if call.kind == "checkpoints":
            return {
                "page_checkpoints": [
                    {
                        "page": page.number,
                        "opening_balance": _amount(
                            page.brought_forward if page.brought_forward is not None else page.opening
                        ),
                        "carried_forward_balance": _amount(
                            page.carried_forward if page.carried_forward is not None else page.closing
                        ),
                        "row_count": len(page.rows),
                    }
                    for page in pages
                ],
                "transactions": [],
            }
        opening = next((p.opening for p in pages if p.opening is not None), None)
        closing = next((p.closing for p in reversed(pages) if p.closing is not None), None)
        statement = document.statement
        return {
            "institution": document.institution,
            "account_last4": document.last4,
            "currency": document.currency,
            "period_start": statement.start.isoformat(),
            "period_end": statement.end.isoformat(),
            "opening_balance": _amount(opening),
            "closing_balance": _amount(closing),
            "transactions": []
            if call.kind == "meta"
            else [
                {
                    "date": row.day.isoformat(),
                    "description": row.text,
                    "amount": f"{abs(row.amount):.2f}",
                    "direction": "IN" if row.amount > 0 else "OUT",
                    "currency": document.currency,
                    "balance_after": _amount(row.balance_after),
                    "page": page.number,
                }
                for page in pages
                for row in page.rows
            ],
        }

    def _holdings(self, document: household_pdf.Document, pages: Sequence[household_pdf.Page]) -> dict[str, Any]:
        statement = document.statement
        total = next((p.closing for p in reversed(pages) if p.closing is not None), None)
        return {
            "institution": document.institution,
            "account_last4": document.last4,
            "currency": document.currency,
            "snapshot_date": statement.end.isoformat(),
            "period_start": statement.start.isoformat(),
            "period_end": statement.end.isoformat(),
            "opening_balance": None,
            "closing_balance": _amount(total),
            "positions": [
                {
                    "symbol": position.symbol,
                    "asset_identifier": position.symbol,
                    "quantity": str(position.quantity),
                    "price": _amount(position.price),
                    "market_value": _amount(position.market_value),
                    "cost_basis": _amount(position.cost_basis),
                    "currency": document.currency,
                    "asset_type": "stock",
                }
                for page in pages
                for position in page.positions
            ],
            "transactions": [],
        }

    def _extraction(self, prompt: str, images: Sequence[bytes]) -> str | None:
        markers = [household_pdf.read_marker(image) for image in images]
        if None in markers or len({index for index, _ in markers if markers}) != 1:  # type: ignore[misc]
            self.errors.append(f"page images the stub can not name: {markers}")
            return None
        index = markers[0][0]  # type: ignore[index]
        if any(context in prompt for context in CONTEXT_PROMPTS):
            markers = markers[1:]
        document = self.documents[index]
        kind = "rows"
        if BROKERAGE_PROMPT in prompt:
            kind = "positions"
        elif CHECKPOINTS_PROMPT in prompt:
            kind = "checkpoints"
        elif any(meta in prompt for meta in META_PROMPTS):
            kind = "meta"
        call = ExtractionCall(document.statement.id, kind, tuple(page for _, page in markers))  # type: ignore[misc]
        self.calls[f"extraction {kind}"] += 1
        answer = self.extraction_reply(call)
        if kind in ("rows", "positions"):
            self.read.update((call.statement_id, page) for page in call.pages)
        return json.dumps(answer)

    def reply(self, prompt: str, images: Sequence[bytes] = ()) -> str | None:
        """The answer to one request, or None for a request that the ledger can not answer."""
        if images and (PARSER_PROMPT in prompt or BROKERAGE_PROMPT in prompt):
            return self._extraction(prompt, images)
        rows = [json.loads(line) for line in prompt.splitlines() if _INDEX_LINE.match(line)]
        if CLASSIFY_PROMPT in prompt:
            self.calls["classify"] += 1
            proposals = []
            for row in rows:
                key = _row_key(
                    row["date"], row["direction"], Decimal(row["amount"]), row["currency"], row["description"]
                )
                if key not in self.answers:
                    self.unknown_rows.append(row)
                elif self.answers[key] is not None:
                    self.answered.add(key)
                    proposals.append(
                        {
                            "index": row["index"],
                            "category": self.answers[key],
                            "confidence": STUB_CONFIDENCE,
                            "reason": "stated by the truth ledger",
                        }
                    )
            return json.dumps(proposals)
        if PAYERS_PROMPT in prompt:
            self.calls["payers"] += 1
            said = {(key[4], key[1]): (key, category) for key, category in self.answers.items() if category}
            judged = []
            for row in rows:
                key, category = said.get((row["text"], row["money"].upper()), (None, "TO_CONFIRM"))
                self.answered |= {
                    known for known in self.answers if known[4] == row["text"] and known[1] == row["money"].upper()
                }
                judged.append({"index": row["index"], "category": category, "why": "stated by the truth ledger"})
            return json.dumps(judged)
        if NATURE_PROMPT in prompt:
            self.calls["account nature"] += 1
            return json.dumps([{"index": row["index"], "nature": None} for row in rows])
        self.calls["unanswered: " + " ".join(prompt.split())[:60]] += 1
        return None

    def start(self) -> str:
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def _send(self, status: int, body: bytes, content_type: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                try:
                    self._answer()
                except Exception as exc:  # noqa: BLE001 - recorded, so that the run fails
                    stub.errors.append(f"{type(exc).__name__}: {exc}")
                    self._send(500, b'{"error": "the stub failed"}', "application/json")

            def _answer(self) -> None:
                request = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                parts: list[str] = []
                images: list[bytes] = []
                for message in request.get("messages", []):
                    content = message.get("content")
                    if isinstance(content, str):
                        parts.append(content)
                        continue
                    for item in content or []:
                        if not isinstance(item, dict):
                            continue
                        parts.append(str(item.get("text") or ""))
                        url = str((item.get("image_url") or {}).get("url") or "")
                        if url.startswith("data:"):
                            images.append(base64.b64decode(url.partition(",")[2]))
                content = stub.reply("\n".join(parts), images)
                if content is None:
                    self._send(400, b'{"error": "the stub has no answer"}', "application/json")
                    return
                head = {"id": "chatcmpl-stub", "created": 0, "model": str(request.get("model") or "stub")}
                usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
                if not request.get("stream"):
                    message = {"role": "assistant", "content": content}
                    body = {
                        **head,
                        "object": "chat.completion",
                        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                        "usage": usage,
                    }
                    self._send(200, json.dumps(body).encode(), "application/json")
                    return
                chunk = {**head, "object": "chat.completion.chunk"}
                first = {"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}
                last = {"index": 0, "delta": {}, "finish_reason": "stop"}
                frames = [{**chunk, "choices": [first]}, {**chunk, "choices": [last], "usage": usage}]
                stream = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n"
                self._send(200, stream.encode(), "text/event-stream")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
