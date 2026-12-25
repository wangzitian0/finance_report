from datetime import date as date_type
from uuid import UUID

from fastapi import APIRouter, Query, status

from src.composition import rebuild_book, settle_transfers
from src.deps import Ctx, ReadCtx
from src.ledger import (
    JournalEntryStatus,
    delete_draft_journal_entry,
    get_owned_journal_entry,
    list_journal_entries_page,
    list_reversal_entry_ids,
    post_journal_entry,
    submit_manual_journal_entry,
)
from src.observability import get_logger, log_financial_mutation
from src.reconciliation import void_entry_releasing_dispositions
from src.schemas import (
    JournalEntryCreate,
    JournalEntryListResponse,
    JournalEntryResponse,
    VoidJournalEntryRequest,
)

router = APIRouter(prefix="/journal-entries", tags=["journal-entries"])
logger = get_logger(__name__)


def _response(entry: object, *, is_reversal: bool) -> JournalEntryResponse:
    return JournalEntryResponse.model_validate(entry).model_copy(update={"is_reversal": is_reversal})


@router.post("", response_model=JournalEntryResponse, status_code=status.HTTP_201_CREATED)
async def create_entry(
    entry_data: JournalEntryCreate,
    ctx: Ctx,
) -> JournalEntryResponse:
    """Create and post a balanced double-entry journal entry."""
    lines_data = [line.model_dump() for line in entry_data.lines]
    base_currency = await ctx.get_base_currency()
    entry = await submit_manual_journal_entry(
        db=ctx.db,
        user_id=ctx.user_id,
        entry_date=entry_data.entry_date,
        memo=entry_data.memo,
        lines_data=lines_data,
        rationale=entry_data.rationale,
        base_currency=base_currency,
    )
    await ctx.db.flush()
    await ctx.db.refresh(entry, ["lines"])
    return JournalEntryResponse.model_validate(entry)


@router.get("", response_model=JournalEntryListResponse)
async def list_journal_entries(
    status_filter: JournalEntryStatus | None = None,
    start_date: date_type | None = None,
    end_date: date_type | None = None,
    limit: int = Query(50, ge=1, le=100, description="Maximum items to return"),
    offset: int = Query(0, ge=0, description="Number of items to skip"),
    *,
    ctx: ReadCtx,
) -> JournalEntryListResponse:
    """List journal entries with pagination and filters."""
    entries, total = await list_journal_entries_page(
        ctx.db,
        user_id=ctx.user_id,
        status_filter=status_filter,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
        offset=offset,
    )

    reversals = await list_reversal_entry_ids(ctx.db, user_id=ctx.user_id, entry_ids=[e.id for e in entries])
    items = [_response(e, is_reversal=e.id in reversals) for e in entries]
    return JournalEntryListResponse(items=items, total=total)


@router.get("/{entry_id}", response_model=JournalEntryResponse)
async def get_journal_entry(
    entry_id: UUID,
    *,
    ctx: ReadCtx,
) -> JournalEntryResponse:
    """Return one journal entry by id with its lines."""
    entry = await get_owned_journal_entry(ctx.db, entry_id, ctx.user_id, include_lines=True)
    reversals = await list_reversal_entry_ids(ctx.db, user_id=ctx.user_id, entry_ids=[entry.id])
    return _response(entry, is_reversal=entry.id in reversals)


@router.post("/{entry_id}/postings", response_model=JournalEntryResponse)
async def post_entry(
    entry_id: UUID,
    *,
    ctx: Ctx,
) -> JournalEntryResponse:
    """Post a draft journal entry, making it immutable."""
    # `post_journal_entry` validates the draft under the base currency stored at its creation. The
    # effective value applies only to a draft written before revision 0067 (#2539).
    base_currency = await ctx.get_base_currency()
    await get_owned_journal_entry(ctx.db, entry_id, ctx.user_id)
    entry = await post_journal_entry(
        ctx.db,
        entry_id,
        ctx.user_id,
        base_currency=base_currency,
    )
    await rebuild_book(ctx.db, ctx.user_id)
    await ctx.db.flush()
    await ctx.db.refresh(entry, ["lines"])
    log_financial_mutation(
        logger,
        "journal.entry.posted",
        user_id=ctx.user_id,
        action="post",
        resource_type="journal_entry",
        resource_id=entry.id,
        status=entry.status.value,
    )
    return JournalEntryResponse.model_validate(entry)


@router.post("/{entry_id}/voidings", response_model=JournalEntryResponse)
async def void_entry(
    entry_id: UUID,
    void_request: VoidJournalEntryRequest,
    *,
    ctx: Ctx,
) -> JournalEntryResponse:
    """Void a posted or reconciled journal entry and release its reconciliation matches."""
    base_currency = await ctx.get_base_currency()
    reversal_entry, released_matches = await void_entry_releasing_dispositions(
        ctx.db,
        user_id=ctx.user_id,
        entry_id=entry_id,
        reason=void_request.reason,
        base_currency=base_currency,
    )
    await settle_transfers(ctx.db, ctx.user_id, base_currency=base_currency)
    await ctx.db.flush()
    await ctx.db.refresh(reversal_entry, ["lines"])
    log_financial_mutation(
        logger,
        "journal.entry.voided",
        user_id=ctx.user_id,
        action="void",
        resource_type="journal_entry",
        resource_id=entry_id,
        reversal_entry_id=str(reversal_entry.id),
        released_matches=released_matches,
        reason_length=len(void_request.reason or ""),
    )
    return _response(reversal_entry, is_reversal=True)


@router.delete("/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_journal_entry(
    entry_id: UUID,
    *,
    ctx: Ctx,
) -> None:
    """Delete a draft journal entry."""
    await delete_draft_journal_entry(ctx.db, entry_id, ctx.user_id)
