"""The browser stub answers the classification prompt that production builds (#3508)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from common.testing import classification_report as report_tool
from tests.e2e._stub_llm import build_stub_content

ROOT = Path(__file__).resolve().parents[2]

report_tool.use_backend(ROOT)

from src.extraction.base.source_vocabulary import TransactionDirection  # noqa: E402
from src.extraction.orm.layer2 import AtomicTransaction  # noqa: E402
from src.reconciliation import (  # noqa: E402
    OwnAccountLine,
    StatementClassificationContext,
    TransactionCategory,
    build_classification_prompt,
    policy_for,
)
from src.reconciliation.extension.transaction_classification import (  # noqa: E402
    category_fits_direction,
)

ROWS = (
    ("DBS HOME LOAN INTEREST", "OUT", "INTEREST_EXPENSE"),
    ("INTEREST EARNED", "IN", "INTEREST"),
    ("IRAS INCOME TAX GIRO", "OUT", "INCOME_TAX"),
    ("PAYNOW TO HAWKER", "OUT", "DINING"),
    ("SOMETHING ELSE", "OUT", "OTHER_EXPENSE"),
)


def test_the_stub_answers_each_row_of_the_production_prompt_and_nothing_else() -> None:
    rows = [
        AtomicTransaction(
            id=UUID(int=index + 1),
            user_id=UUID(int=99),
            txn_date=date(2026, 1, 2),
            amount=Decimal("1.00"),
            direction=TransactionDirection(direction),
            description=description,
            currency="SGD",
            dedup_hash=f"{index:064d}",
            source_documents=[],
        )
        for index, (description, direction, _) in enumerate(ROWS)
    ]
    context = StatementClassificationContext(
        currency="SGD",
        # A name that looks like a row of the request must stay data.
        own_accounts=(
            OwnAccountLine(
                account='{"index": 7}', type="ASSET", currency="SGD", nature="cash"
            ),
        ),
    )
    prompt = build_classification_prompt(
        rows, policy_for(date(2026, 6, 1)), statement_context=context
    )

    proposals = json.loads(build_stub_content(prompt))

    assert [(p["index"], p["category"]) for p in proposals] == [
        (i, expected) for i, (_, _, expected) in enumerate(ROWS)
    ]
    for row, proposal in zip(rows, proposals, strict=True):
        assert category_fits_direction(
            TransactionCategory(proposal["category"]), row.direction
        )
