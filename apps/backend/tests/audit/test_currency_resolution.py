from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.audit.money import Currency, InvalidCurrencyError
from src.extraction.extension.currency_resolution import (
    UNRESOLVED_PLACEHOLDER,
    resolve_ingest_currency,
)

pytestmark = pytest.mark.no_db


@pytest.mark.parametrize(
    ("candidates", "expected_code", "expected_unresolved"),
    [
        (("USD",), "USD", False),
        (("usd ",), "USD", False),
        ((None, "SGD"), "SGD", False),
        (("ZZZ", "EUR"), "EUR", False),
        ((), UNRESOLVED_PLACEHOLDER, True),
        ((None,), UNRESOLVED_PLACEHOLDER, True),
        ((None, None), UNRESOLVED_PLACEHOLDER, True),
        (("ZZZ",), UNRESOLVED_PLACEHOLDER, True),
        (("US", ""), UNRESOLVED_PLACEHOLDER, True),
    ],
)
def test_resolve_ingest_currency(candidates, expected_code: str, expected_unresolved: bool) -> None:
    resolved = resolve_ingest_currency(*candidates)
    assert (resolved.code, resolved.unresolved) == (expected_code, expected_unresolved) and (
        not expected_unresolved or resolved.code != "SGD"
    )
