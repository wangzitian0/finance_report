"""Text that a user or a statement wrote, made safe to put in a prompt as data."""

from __future__ import annotations

import re
import unicodedata

#: The longest user text of one field.
USER_TEXT_LIMIT = 80

_EMAIL = re.compile(r"\S+@\S+\.\S+")


def clean_user_text(value: object) -> str:
    """Text that a user or a statement wrote, as data: one line, no control character, no email, capped."""
    printable = "".join(" " if unicodedata.category(char).startswith("C") else char for char in str(value))
    return _EMAIL.sub("<EMAIL>", " ".join(printable.split()))[:USER_TEXT_LIMIT]
