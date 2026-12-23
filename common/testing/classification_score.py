"""Score classification answers against labels. Counts only, standard library only.

Used by ``classification_report``. A row is a pair ``(labelled category, answered category)``; the
answer is ``None`` when the row got no readable one. An answer outside the catalog is wrong and is
counted apart.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

#: The categories that move the user's own money or debt. They touch no income or expense line.
NON_PNL = ("TRANSFER", "CARD_REPAYMENT", "LOAN_PRINCIPAL", "INVESTMENT_TRADE")
#: The two catch-all categories.
OTHER_BUCKETS = ("OTHER_INCOME", "OTHER_EXPENSE")
#: Every income or expense category counts as one row and column of the confusion table.
PNL = "P&L"
NONE = "none"
CONFUSION_ROWS = (*NON_PNL, PNL)
CONFUSION_COLUMNS = (*NON_PNL, PNL, NONE)


def percent(part: int, whole: int) -> str:
    """``part`` of ``whole`` as a percentage with one decimal."""
    return str(
        (Decimal(part) * 100 / Decimal(whole)).quantize(
            Decimal("0.1"), rounding=ROUND_HALF_UP
        )
    )


def score(
    pairs: Sequence[tuple[str, str | None]], catalog: Sequence[str]
) -> dict[str, Any]:
    """Return the counts of one measurement.

    ``non_pnl_confusion[label][answer]`` counts rows. Its last row holds the income and expense rows,
    so an expense that was read as a transfer or as loan principal shows there.
    """
    if not pairs:
        raise ValueError("no rows to score")
    known = frozenset(catalog)
    per_category = {
        category: {"labelled": 0, "correct": 0, "answered": 0} for category in catalog
    }
    confusion = {row: dict.fromkeys(CONFUSION_COLUMNS, 0) for row in CONFUSION_ROWS}
    correct = no_answer = off_catalog = other_answered = other_wrong = 0
    for label, answer in pairs:
        per_category[label]["labelled"] += 1
        if answer is None:
            no_answer += 1
        elif answer not in known:
            off_catalog += 1
        else:
            per_category[answer]["answered"] += 1
        if answer == label:
            correct += 1
            per_category[label]["correct"] += 1
        if answer in OTHER_BUCKETS:
            other_answered += 1
            other_wrong += answer != label
        row = label if label in NON_PNL else PNL
        column = answer if answer in NON_PNL else PNL if answer in known else NONE
        confusion[row][column] += 1
    return {
        "total": len(pairs),
        "correct": correct,
        "accuracy_percent": percent(correct, len(pairs)),
        "no_answer": no_answer,
        "off_catalog": off_catalog,
        "per_category": per_category,
        "non_pnl_confusion": confusion,
        "other_bucket": {
            "answered": other_answered,
            "wrong": other_wrong,
            "share_percent": percent(other_answered, len(pairs)),
        },
    }
