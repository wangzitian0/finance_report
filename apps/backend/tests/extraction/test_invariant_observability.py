from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from src.extraction import DocumentSource
from src.extraction.base.validation import count_within_document_dedup_collapse
from src.extraction.extension.service import ExtractionService
from src.observability import telemetry_metrics

pytestmark = pytest.mark.no_db


class _FakeCounter:
    def __init__(self) -> None:
        self.add_calls: list[tuple[int, dict[str, str]]] = []

    def add(self, value: int, attributes: dict[str, str]) -> None:
        self.add_calls.append((value, attributes))


def test_dedup_collapse_and_invariant_recorder(monkeypatch) -> None:
    assert [
        count_within_document_dedup_collapse(c)
        for c in (
            [],
            ["a", "b", "c"],
            ["a", "a", "b"],
            ["a", "a", "a"],
            ["a", "a", "b", "b", "c"],
            [f"hash-{i}" for i in range(25)],
        )
    ] == [0, 0, 1, 2, 2, 0]

    counter = _FakeCounter()
    monkeypatch.setitem(telemetry_metrics._instruments, "financial_invariant_violation", counter)
    telemetry_metrics.record_financial_invariant_violation(kind="balance_mismatch", institution_class="bank")
    telemetry_metrics.record_financial_invariant_violation(
        kind="dedup_within_doc_collapse", institution_class="brokerage"
    )
    assert counter.add_calls == [
        (1, {"kind": "balance_mismatch", "institution_class": "bank"}),
        (1, {"kind": "dedup_within_doc_collapse", "institution_class": "brokerage"}),
    ]
    assert all(
        k in telemetry_metrics.INVARIANT_VIOLATION_KINDS
        for k in ("balance_mismatch", "per_currency_nav", "chain_break", "dedup_within_doc_collapse")
    )

    counter.add_calls.clear()
    telemetry_metrics.record_financial_invariant_violation(kind="totally_bogus_kind")
    assert counter.add_calls == []
    telemetry_metrics.record_financial_invariant_violation(
        kind="balance_mismatch", institution_class="DBS Bank Account 1234"
    )
    assert counter.add_calls == [(1, {"kind": "balance_mismatch", "institution_class": "unknown"})]

    monkeypatch.delitem(telemetry_metrics._instruments, "financial_invariant_violation", raising=False)
    telemetry_metrics.record_financial_invariant_violation(kind="chain_break")
