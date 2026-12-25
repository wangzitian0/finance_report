"""The income statement places the categories of interest and income tax (#3508)."""

import pytest

from src.ledger import AccountNature
from src.reporting.base.l1_registry import economic_category_line
from src.reporting.base.nature_policy import NATURE_PLACEMENTS
from src.reporting.base.types import PersonalReportingFrameworkId

pytestmark = pytest.mark.no_db


@pytest.mark.parametrize("name", ["INTEREST_EXPENSE", "INCOME_TAX"])
def test_the_income_statement_places_the_new_categories_where_the_nature_policy_places_interest(name: str) -> None:
    line = economic_category_line(name, "EXPENSE")
    placement = NATURE_PLACEMENTS[(AccountNature.INTEREST_EXPENSE, PersonalReportingFrameworkId.HKFRS_LIKE)]
    assert line is placement.income_statement_line
