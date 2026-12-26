"""One open point: a thing that a person can still do for the books."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field


class OpenPoint(BaseModel):
    """What is open, in one sentence, and where the person acts on it."""

    kind: Literal["file", "payer", "account", "holding"]
    says: str = Field(description="One plain sentence.")
    href: str = Field(description="The page where the person acts.")
    amount: Decimal | None = Field(default=None, description="The money that the point is about, where there is money.")
    currency: str | None = None
