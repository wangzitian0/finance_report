"""``book`` — from the rows of all statements to the entries that the reports add up."""

from src.book.base.categories import CATEGORIES, PLACING_CATEGORIES, Category
from src.book.base.open_points import OpenPoint
from src.book.base.postings import OUTSIDE_ACCOUNT_NAME, gap_months
from src.book.base.resolution import payer
from src.book.extension.accounts import settle_accounts
from src.book.extension.open_points import list_open_points
from src.book.extension.payers import ask_payers, subject
from src.book.extension.rebuild import lock_book, rebuild
from src.book.extension.words import (
    BookRow,
    BookStats,
    PayerTotal,
    files_to_look_at,
    read_book_rows,
    read_payers,
    read_stats,
    say,
)

__all__ = [
    "CATEGORIES",
    "OUTSIDE_ACCOUNT_NAME",
    "PLACING_CATEGORIES",
    "BookRow",
    "BookStats",
    "Category",
    "OpenPoint",
    "PayerTotal",
    "ask_payers",
    "files_to_look_at",
    "gap_months",
    "list_open_points",
    "lock_book",
    "payer",
    "read_book_rows",
    "read_payers",
    "read_stats",
    "rebuild",
    "say",
    "settle_accounts",
    "subject",
]


def register_orm() -> None:
    """Register the ORM mappers of the book on Base.metadata."""
    from src.book.orm import tables as _tables  # noqa: F401
