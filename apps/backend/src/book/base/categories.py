"""The categories: what each one means, and the account that takes the other side of a movement.

One table. The question to the model is written from it, and so is the account that an entry uses.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from src.ledger import AccountNature, AccountType


class Category(StrEnum):
    SALARY = "SALARY"
    SALES = "SALES"
    GRANTS = "GRANTS"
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
    MEMBERSHIP = "MEMBERSHIP"
    OFFICE = "OFFICE"
    CUSTOMER_RETURNS = "CUSTOMER_RETURNS"
    INTEREST_EXPENSE = "INTEREST_EXPENSE"
    INCOME_TAX = "INCOME_TAX"
    OTHER_EXPENSE = "OTHER_EXPENSE"
    TRANSFER = "TRANSFER"
    CARD_REPAYMENT = "CARD_REPAYMENT"
    LOAN_PRINCIPAL = "LOAN_PRINCIPAL"
    INVESTMENT_TRADE = "INVESTMENT_TRADE"
    # The row does not say what the money was. A person can.
    TO_CONFIRM = "TO_CONFIRM"


@dataclass(frozen=True, slots=True)
class Definition:
    meaning: str
    # None: the other side is an own account, or nobody knows it.
    type: AccountType | None = None
    nature: AccountNature | None = None
    # ``{currency}`` stands for the currency of the movement.
    account: str = ""


def _income(meaning: str, account: str, nature: AccountNature = AccountNature.OPERATING_INCOME) -> Definition:
    return Definition(meaning, AccountType.INCOME, nature, f"Income - {account}")


def _expense(meaning: str, account: str, nature: AccountNature = AccountNature.OPERATING_EXPENSE) -> Definition:
    return Definition(meaning, AccountType.EXPENSE, nature, f"Expense - {account}")


CATEGORIES: dict[Category, Definition] = {
    Category.SALARY: _income("pay from an employer: wages, bonuses, commissions, allowances", "Salary"),
    Category.SALES: _income(
        "money received from customers, members or participants: sales, payouts of card terminals and payment "
        "processors, registration and membership fees collected",
        "Sales",
    ),
    Category.GRANTS: _income("donations, grants and sponsorship received", "Grants and Donations"),
    Category.INTEREST: _income(
        "interest earned on deposits or on money lent", "Interest", AccountNature.INTEREST_INCOME
    ),
    Category.INVESTMENT_INCOME: _income(
        "dividends, fund distributions and coupons", "Investment", AccountNature.INVESTMENT_GAIN
    ),
    Category.REFUND: _income("money back for an earlier expense, a reimbursement, tax paid in excess", "Refunds"),
    Category.OTHER_INCOME: _income("income that is stated and that no other category describes", "Other"),
    Category.DINING: _expense("restaurants, cafes, food stalls, food delivery", "Dining"),
    Category.GROCERIES: _expense("food and household supplies to use at home", "Groceries"),
    Category.TRANSPORT: _expense("public transport, taxi, fuel, parking, tolls", "Transport"),
    Category.HOUSING: _expense("rent, management and maintenance charges, repairs", "Housing"),
    Category.UTILITIES: _expense("electricity, water, gas, internet, telephone", "Utilities"),
    Category.SHOPPING: _expense("goods that are not groceries: clothing, electronics, furniture", "Shopping"),
    Category.HEALTHCARE: _expense("medical, dental, pharmacy", "Healthcare"),
    Category.ENTERTAINMENT: _expense("cinema, events, games, media subscriptions", "Entertainment"),
    Category.TRAVEL: _expense("flights, hotels, holiday bookings", "Travel"),
    Category.EDUCATION: _expense("tuition, courses, study materials", "Education"),
    Category.INSURANCE: _expense("premiums, health plan payments", "Insurance"),
    Category.FEES: _expense("bank, card, account, conversion and payment-processing charges, not interest", "Fees"),
    Category.MEMBERSHIP: _expense("club, league, team, tournament and association fees paid", "Memberships"),
    Category.OFFICE: _expense(
        "postage, printing, software, websites, professional and business services", "Office and Services"
    ),
    Category.CUSTOMER_RETURNS: _expense(
        "money given back to customers: deposits returned, collections returned or reversed, chargebacks",
        "Customer Returns",
    ),
    Category.INTEREST_EXPENSE: _expense(
        "interest paid on a loan, mortgage, overdraft or card balance", "Interest", AccountNature.INTEREST_EXPENSE
    ),
    Category.INCOME_TAX: _expense("tax paid on income", "Income Tax"),
    Category.OTHER_EXPENSE: _expense("an expense that is stated and that no other category describes", "Other"),
    Category.TRANSFER: Definition(
        "money moved between the owner's own accounts, only when the text itself shows that the other side is the "
        "owner's own"
    ),
    Category.CARD_REPAYMENT: Definition(
        "payment of the bill of the owner's own credit card: money out of a bank account, and money into the card, "
        "where it reads like 'payment, thank you'"
    ),
    Category.LOAN_PRINCIPAL: Definition(
        "the amount of a loan or mortgage itself, borrowed or paid back; its interest is not principal",
        AccountType.LIABILITY,
        AccountNature.LOAN,
        "Loans Payable ({currency})",
    ),
    Category.INVESTMENT_TRADE: Definition(
        "buying or selling an investment: shares, fund units, bonds, wealth products",
        AccountType.ASSET,
        AccountNature.LISTED_SECURITY,
        "Investments ({currency})",
    ),
    Category.TO_CONFIRM: Definition(
        "the text names no party and no purpose: a cheque number, 'deposit', 'wire', 'miscellaneous'"
    ),
}

#: The categories that place a line on their own, for each account type that a category can place.
PLACING_CATEGORIES: Mapping[AccountType, frozenset[str]] = MappingProxyType(
    {
        side: frozenset(code.value for code, of in CATEGORIES.items() if of.type is side and of.nature is not None)
        for side in (AccountType.INCOME, AccountType.EXPENSE)
    }
)

#: The text itself says that both sides are the owner's.
OWN_MOVE = frozenset({Category.TRANSFER, Category.CARD_REPAYMENT})


def fits(category: Category, money_in: bool) -> bool:
    """Income needs money in, spending needs money out. Everything else goes either way."""
    side = CATEGORIES[category].type
    return side not in (AccountType.INCOME, AccountType.EXPENSE) or (side is AccountType.INCOME) == money_in
