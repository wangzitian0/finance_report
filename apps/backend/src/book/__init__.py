"""``book`` — from the rows of all statements to the entries that the reports add up."""

from src.book.base.categories import CATEGORIES, Category
from src.book.extension.payers import ask_payers
from src.book.extension.rebuild import rebuild

__all__ = ["CATEGORIES", "Category", "ask_payers", "rebuild"]


def register_orm() -> None:
    """Register the ORM mappers of the book on Base.metadata."""
    from src.book.orm import tables as _tables  # noqa: F401
