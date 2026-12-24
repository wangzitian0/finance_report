"""The transaction categories and what each one means (#3508).

This table is the one statement of the catalog. The classification prompt renders its list from it, and the account
that takes the other side of a categorized row gets its nature from it.

A definition states the accounting meaning of a category. Change one only for that meaning, never to change the
answer of a model to a particular row, and raise ``CLASSIFICATION_PROMPT_TEMPLATE_VERSION`` with it.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from src.ledger import AccountNature


class TransactionCategory(str, Enum):
    """The fixed, closed category catalog. The model may only propose these."""

    SALARY = "SALARY"
    INTEREST = "INTEREST"
    INVESTMENT_INCOME = "INVESTMENT_INCOME"
    REFUND = "REFUND"
    OTHER_INCOME = "OTHER_INCOME"
    DINING = "DINING"
    GROCERIES = "GROCERIES"
    TRANSPORT = "TRANSPORT"
    HOUSING = "HOUSING"
    UTILITIES = "UTILITIES"
    SHOPPING = "SHOPPING"
    HEALTHCARE = "HEALTHCARE"
    ENTERTAINMENT = "ENTERTAINMENT"
    TRAVEL = "TRAVEL"
    EDUCATION = "EDUCATION"
    INSURANCE = "INSURANCE"
    FEES = "FEES"
    INTEREST_EXPENSE = "INTEREST_EXPENSE"
    INCOME_TAX = "INCOME_TAX"
    OTHER_EXPENSE = "OTHER_EXPENSE"
    TRANSFER = "TRANSFER"
    CARD_REPAYMENT = "CARD_REPAYMENT"
    LOAN_PRINCIPAL = "LOAN_PRINCIPAL"
    INVESTMENT_TRADE = "INVESTMENT_TRADE"


@dataclass(frozen=True, slots=True)
class CategoryDefinition:
    """One category: its meaning and the account on the other side of the row."""

    category: TransactionCategory
    definition: str
    counterpart_nature: AccountNature | None
    """The nature of the account on the other side. Its account type says whether the category is income or expense.

    ``None`` when the other side can be any account of the user.
    """
    account_name: str | None = None
    """The account that code books the other side on, and creates when it is missing.

    ``{currency}`` stands for the currency of the row. ``None`` when the category names no account.
    """


CATEGORY_TABLE: tuple[CategoryDefinition, ...] = (
    CategoryDefinition(
        TransactionCategory.SALARY,
        "Pay from an employer for work: wages, bonuses, commissions and allowances.",
        AccountNature.OPERATING_INCOME,
        "Income - Salary",
    ),
    CategoryDefinition(
        TransactionCategory.INTEREST,
        "Interest that the user earns on deposits or on money lent.",
        AccountNature.INTEREST_INCOME,
        "Income - Interest",
    ),
    CategoryDefinition(
        TransactionCategory.INVESTMENT_INCOME,
        "Return on an investment that the user holds: dividends, fund distributions and coupons.",
        AccountNature.INVESTMENT_GAIN,
        "Income - Investment",
    ),
    CategoryDefinition(
        TransactionCategory.REFUND,
        "Money given back that reverses an earlier expense of the user: a refunded price, a reimbursement or "
        "tax paid in excess.",
        AccountNature.OPERATING_INCOME,
        "Income - Refunds",
    ),
    CategoryDefinition(
        TransactionCategory.OTHER_INCOME,
        "Income that no other income category describes.",
        AccountNature.OPERATING_INCOME,
        "Income - Other",
    ),
    CategoryDefinition(
        TransactionCategory.DINING,
        "Prepared food and drink: restaurants, cafes, food stalls and food delivery.",
        AccountNature.OPERATING_EXPENSE,
        "Expense - Dining",
    ),
    CategoryDefinition(
        TransactionCategory.GROCERIES,
        "Food and household supplies bought to use at home.",
        AccountNature.OPERATING_EXPENSE,
        "Expense - Groceries",
    ),
    CategoryDefinition(
        TransactionCategory.TRANSPORT,
        "Getting around from day to day: public transport, taxi and ride hailing, fuel, parking and tolls.",
        AccountNature.OPERATING_EXPENSE,
        "Expense - Transport",
    ),
    CategoryDefinition(
        TransactionCategory.HOUSING,
        "The running cost of the home: rent, management or maintenance charges and repairs.",
        AccountNature.OPERATING_EXPENSE,
        "Expense - Housing",
    ),
    CategoryDefinition(
        TransactionCategory.UTILITIES,
        "Electricity, water, gas, internet and telephone service.",
        AccountNature.OPERATING_EXPENSE,
        "Expense - Utilities",
    ),
    CategoryDefinition(
        TransactionCategory.SHOPPING,
        "Goods for personal use that are not groceries, such as clothing, electronics and furniture.",
        AccountNature.OPERATING_EXPENSE,
        "Expense - Shopping",
    ),
    CategoryDefinition(
        TransactionCategory.HEALTHCARE,
        "Medical, dental and pharmacy costs.",
        AccountNature.OPERATING_EXPENSE,
        "Expense - Healthcare",
    ),
    CategoryDefinition(
        TransactionCategory.ENTERTAINMENT,
        "Leisure: cinema, events, games and media subscriptions.",
        AccountNature.OPERATING_EXPENSE,
        "Expense - Entertainment",
    ),
    CategoryDefinition(
        TransactionCategory.TRAVEL,
        "Trips away from home: flights, hotels and holiday bookings.",
        AccountNature.OPERATING_EXPENSE,
        "Expense - Travel",
    ),
    CategoryDefinition(
        TransactionCategory.EDUCATION,
        "Tuition, courses, training and study materials.",
        AccountNature.OPERATING_EXPENSE,
        "Expense - Education",
    ),
    CategoryDefinition(
        TransactionCategory.INSURANCE,
        "A premium paid for insurance cover.",
        AccountNature.OPERATING_EXPENSE,
        "Expense - Insurance",
    ),
    CategoryDefinition(
        TransactionCategory.FEES,
        "A charge for a financial service, such as a bank, card, account, transfer or currency conversion fee. "
        "Interest is not a fee.",
        AccountNature.OPERATING_EXPENSE,
        "Expense - Fees",
    ),
    CategoryDefinition(
        TransactionCategory.INTEREST_EXPENSE,
        "Interest that the user pays on borrowed money, such as on a loan, mortgage, overdraft or card balance. "
        "It is the cost of borrowing, not a repayment of the amount borrowed.",
        AccountNature.INTEREST_EXPENSE,
        "Expense - Interest",
    ),
    CategoryDefinition(
        TransactionCategory.INCOME_TAX,
        "Tax on the user's income that the user pays to a tax authority.",
        # Income taxes paid are an operating cash flow (IAS 7, ASC 230). No nature is specific to them.
        AccountNature.OPERATING_EXPENSE,
        "Expense - Income Tax",
    ),
    CategoryDefinition(
        TransactionCategory.OTHER_EXPENSE,
        "An expense that no other expense category describes.",
        AccountNature.OPERATING_EXPENSE,
        "Expense - Other",
    ),
    CategoryDefinition(
        TransactionCategory.TRANSFER,
        "Money moved between the user's own accounts, such as bank, brokerage and wallet accounts or cash in hand. "
        "Only when the row shows that the other side is the user's own.",
        None,
    ),
    CategoryDefinition(
        TransactionCategory.CARD_REPAYMENT,
        "A payment that settles the balance of the user's own credit card. The purchases on the card were the expense.",
        AccountNature.CREDIT_CARD,
    ),
    CategoryDefinition(
        TransactionCategory.LOAN_PRINCIPAL,
        "The amount of a loan or mortgage itself: money borrowed when it is paid out, or paid back to the lender. "
        "Its interest is not principal.",
        AccountNature.LOAN,
        "Loans Payable ({currency})",
    ),
    CategoryDefinition(
        TransactionCategory.INVESTMENT_TRADE,
        "Buying or selling an investment, such as shares, fund units, bonds or wealth products. The money changes "
        "form and is not earned or spent.",
        AccountNature.LISTED_SECURITY,
        "Investments ({currency})",
    ),
)

__all__ = ["CATEGORY_TABLE", "CategoryDefinition", "TransactionCategory"]
