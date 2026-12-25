"""``book`` — from the rows of all statements to the entries that the reports add up."""

from src.book.base.categories import CATEGORIES, Category
from src.book.base.resolution import payer
from src.book.extension.accounts import settle_accounts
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
    "BookRow",
    "BookStats",
    "Category",
    "PayerTotal",
    "ask_payers",
    "files_to_look_at",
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
