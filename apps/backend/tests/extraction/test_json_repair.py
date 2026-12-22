from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.config import Settings
from src.extraction.base.decoding import JSON_MAX_TOKENS
from src.extraction.extension.service import ExtractionError, ExtractionService
from tests._support.fake_llm import install_fake_model

pytestmark = pytest.mark.no_db


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('```json\n{"institution": "DBS", "transactions": []}\n```', {"institution": "DBS", "transactions": []}),
        ('Here is the result:\n```\n{"a": 1, "nested": {"b": 2}}\n```\nDone.', {"a": 1, "nested": {"b": 2}}),
        ('```json {"institution": "DBS", "transactions": []}```', {"institution": "DBS", "transactions": []}),
        ('{"x": "y"}', {"x": "y"}),
        ('```json\n{"note": "balance {pending}", "ok": true}\n```', {"note": "balance {pending}", "ok": True}),
        (
            '{"path": "C:\\\\Users\\\\x", "quote": "she said \\"hi\\"", "ok": true}',
            {"path": "C:\\Users\\x", "quote": 'she said "hi"', "ok": True},
        ),
        (
            'Here is the format I will use: {"institution": "Example", "transactions": []}\nNow the actual data:\n{"institution": "DBS", "opening_balance": "1000.00", "closing_balance": "1100.00", "transactions": [{"amount": "100.00", "direction": "IN"}]}',
            {
                "institution": "DBS",
                "opening_balance": "1000.00",
                "closing_balance": "1100.00",
                "transactions": [{"amount": "100.00", "direction": "IN"}],
            },
        ),
        ('{"institution": "DBS", "transactions": []}\nnote: {oops', {"institution": "DBS", "transactions": []}),
        ('note: {oops\n{"institution": "DBS", "transactions": []}', {"institution": "DBS", "transactions": []}),
    ],
)
def test_repair_json_object_recovers_valid_objects(raw, expected):
    repaired = ExtractionService._repair_json_object(raw)
    assert repaired is not None and json.loads(repaired) == expected
