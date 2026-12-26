"""The rows of the files with their categories, and the word of a person on them."""

from __future__ import annotations

from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, status

from src.book import CATEGORIES, Category, list_open_points, read_book_rows, read_payers, read_stats, say
from src.composition import rebuild_books
from src.deps import Ctx, ReadCtx
from src.ledger import AccountType
from src.platform import ResourceNotFoundError
from src.schemas.book import (
    BookRowListResponse,
    BookRowResponse,
    BookStatsResponse,
    CategoryListResponse,
    CategoryResponse,
    JudgementRequest,
    OpenPointListResponse,
    OtherSideResponse,
    PayerListResponse,
    PayerResponse,
)

router = APIRouter(prefix="/book", tags=["book"])

_SIDES = {AccountType.INCOME: "IN", AccountType.EXPENSE: "OUT"}


@router.get("/categories", response_model=CategoryListResponse)
async def list_categories() -> CategoryListResponse:
    """The categories that a person can choose."""
    return CategoryListResponse(
        items=[
            CategoryResponse(
                code=code,
                label=code.value.replace("_", " ").capitalize(),
                side=_SIDES.get(of.type, "EITHER"),
                meaning=of.meaning,
            )
            for code, of in CATEGORIES.items()
            if code is not Category.TO_CONFIRM
        ]
    )


@router.get("/stats", response_model=BookStatsResponse)
async def stats(ctx: ReadCtx) -> BookStatsResponse:
    """How many movements are in the books, and how many of them wait for a category."""
    return BookStatsResponse.model_validate(await read_stats(ctx.db, ctx.user_id), from_attributes=True)


@router.get("/open", response_model=OpenPointListResponse)
async def open_points(ctx: ReadCtx) -> OpenPointListResponse:
    """What is open in the books, of everything until today."""
    items = await list_open_points(ctx.db, ctx.user_id, date.today(), await ctx.get_base_currency())
    return OpenPointListResponse(items=items, total=len(items))


@router.get("/payers", response_model=PayerListResponse)
async def list_payers(
    ctx: ReadCtx,
    to_confirm: Annotated[bool, Query(description="Only the money that nobody knows the purpose of")] = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PayerListResponse:
    """Who the money came from and went to, most money first."""
    found = await read_payers(ctx.db, ctx.user_id, await ctx.get_base_currency(), to_confirm=to_confirm)
    items = [PayerResponse.model_validate(of, from_attributes=True) for of in found[offset : offset + limit]]
    return PayerListResponse(items=items, total=len(found))


@router.get("/rows", response_model=BookRowListResponse)
async def list_rows(ctx: ReadCtx, statement_id: UUID) -> BookRowListResponse:
    """The rows of one file, in its order."""
    return BookRowListResponse(
        items=[
            BookRowResponse(
                id=of.row.id,
                on=of.row.on,
                text=of.row.text,
                picture=of.row.picture,
                money_in=of.row.money_in,
                amount=of.row.amount,
                currency=of.row.currency,
                balance_after=of.row.balance_after,
                event_id=of.event_id,
                transfer_with=of.other and OtherSideResponse.model_validate(of.other, from_attributes=True),
                payer=of.payer,
                category=of.category,
                reason=of.reason,
                by_person=of.by_person,
                single=of.single,
                to_confirm=of.to_confirm,
            )
            for of in sorted(await read_book_rows(ctx.db, ctx.user_id), key=lambda of: of.row.position)
            if of.row.statement_id == statement_id
        ]
    )


@router.put("/judgements", status_code=status.HTTP_204_NO_CONTENT)
async def put_judgement(body: JudgementRequest, ctx: Ctx) -> None:
    """Say what a payer is, or what one movement was. It wins over the model, and the reports follow."""
    if not await say(ctx.db, ctx.user_id, body.about, body.category):
        raise ResourceNotFoundError("No such payer or movement")
    await rebuild_books(ctx.db, ctx.user_id)
