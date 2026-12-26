"""What the book says of the rows of the files, and what a person says back."""

from datetime import date
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field

from src.book import Category, OpenPoint


class CategoryResponse(BaseModel):
    code: Category
    label: str
    side: str = Field(description="IN: income. OUT: spending. EITHER: neither earned nor spent.")
    meaning: str


class CategoryListResponse(BaseModel):
    items: list[CategoryResponse]


class PayerResponse(BaseModel):
    """All movements of one payer in one direction and currency."""

    payer: str = Field(description="The subject of a judgement about this payer.")
    text: str = Field(description="Whom a picture in the file names, else the latest row as the file prints it.")
    money_in: bool
    currency: str
    amount: Decimal
    times: int
    last: date
    category: Category
    reason: str
    by_person: bool


class PayerListResponse(BaseModel):
    items: list[PayerResponse] = Field(description="Most money first.")
    total: int


class OtherSideResponse(BaseModel):
    statement_id: UUID
    account: str
    on: date


class BookRowResponse(BaseModel):
    """One line of one file, with what the book knows of it."""

    id: UUID
    on: date
    text: str
    picture: str = Field(description="What a picture in the file says of the row. Empty without one.")
    money_in: bool
    amount: Decimal
    currency: str
    balance_after: Decimal | None
    event_id: UUID | None = Field(description="Rows of two files with one event are one movement of money.")
    transfer_with: OtherSideResponse | None = Field(description="The other side of a transfer between own accounts.")
    payer: str
    category: Category
    reason: str
    by_person: bool
    single: bool = Field(description="The word of the person is on this movement only, and not on its payer.")
    to_confirm: bool


class BookRowListResponse(BaseModel):
    items: list[BookRowResponse]


class JudgementRequest(BaseModel):
    about: str = Field(min_length=1, description='A payer of the list, or "event <event_id>" for one movement only.')
    category: Category | None = Field(description="null takes the word of the person back.")


class BookStatsResponse(BaseModel):
    movements: int
    to_confirm: int


class OpenPointListResponse(BaseModel):
    items: list[OpenPoint] = Field(description="Files first, then payers, accounts and holdings.")
    total: int
