"""Account management API router."""

from uuid import UUID

from fastapi import APIRouter, Query, status

from src.book import rebuild
from src.composition import post_guided_opening_balances, prefetch_guided_opening_balance_fx
from src.database import get_session_maker
from src.deps import Ctx, CurrentUserId, ReadCtx
from src.extraction import classification_enabled, extraction_account_deletion_blocker, read_account_institutions
from src.ledger import (
    AccountType,
    account_service,
    calculate_account_balance,
    calculate_account_balances,
    get_opening_balance_readiness,
    suggest_natures_with_model,
)
from src.observability import get_logger
from src.platform import ConflictError
from src.schemas import (
    AccountCreate,
    AccountListResponse,
    AccountResponse,
    AccountUpdate,
)
from src.schemas.account import (
    AccountNatureSuggestionResponse,
    OpeningBalanceReadinessResponse,
    OpeningBalanceRequest,
)
from src.schemas.journal import JournalEntryResponse

router = APIRouter(prefix="/accounts", tags=["accounts"])
logger = get_logger(__name__)


@router.post("/opening-balances", response_model=JournalEntryResponse, status_code=status.HTTP_201_CREATED)
async def post_opening_balances(
    payload: OpeningBalanceRequest,
    user_id: CurrentUserId,
) -> JournalEntryResponse:
    """Guided opening-balance flow (#949): establish year-start account balances.

    Posts one balanced journal entry that increases each supplied account to its
    opening balance and offsets the net into the system Opening Balance Equity
    account, so a cross-year balance sheet is complete from the start.
    """
    maker = get_session_maker()
    base_currency, prefetched_fx = await prefetch_guided_opening_balance_fx(
        maker,
        user_id,
        entry_date=payload.entry_date,
        balances=payload.balances,
        currency=payload.currency,
    )

    async with maker() as db, db.begin():
        entry = await post_guided_opening_balances(
            db,
            user_id,
            entry_date=payload.entry_date,
            balances=payload.balances,
            currency=payload.currency,
            memo=payload.memo,
            fx_rates=prefetched_fx,
            base_currency=base_currency,
        )
        await rebuild(db, user_id)
        await db.flush()
        await db.refresh(entry, ["lines"])
        return JournalEntryResponse.model_validate(entry)


@router.get("/opening-balance-readiness", response_model=OpeningBalanceReadinessResponse)
async def get_opening_balance_readiness_status(
    ctx: ReadCtx,
) -> OpeningBalanceReadinessResponse:
    """Readiness nudge (#949): is the balance sheet at risk of being incomplete?

    Returns ``needs_opening_balance=True`` when the user has posted activity but no
    opening-balance entry on or before its earliest date, so the UI can warn before
    they ship a silently-incomplete balance sheet.
    """
    readiness = await get_opening_balance_readiness(ctx.db, ctx.user_id)
    return OpeningBalanceReadinessResponse.model_validate(readiness)


@router.post("/nature-suggestions", response_model=AccountNatureSuggestionResponse)
async def suggest_account_natures(user_id: CurrentUserId) -> AccountNatureSuggestionResponse:
    """Ask the model what each unclassified account holds. The answers wait for the user to confirm them (#3508)."""
    maker = get_session_maker()
    async with maker() as db:
        if not await classification_enabled(db, user_id):
            raise ConflictError("AI suggestions are off. Turn on AI classification in the AI settings.")
        institutions = await read_account_institutions(db, user_id)
    outcome = await suggest_natures_with_model(maker, user_id, institutions=institutions)
    return AccountNatureSuggestionResponse(asked=outcome.asked, suggested=outcome.suggested)


@router.post("", response_model=AccountResponse, status_code=status.HTTP_201_CREATED)
async def create_account(
    account_data: AccountCreate,
    ctx: Ctx,
) -> AccountResponse:
    """Create a new account."""
    db, user_id = ctx.db, ctx.user_id
    account = await account_service.create_account(db, user_id, account_data, nature=account_data.nature)

    balance = await calculate_account_balance(db, account.id, user_id)

    response = AccountResponse.model_validate(account)
    response.balance = balance
    return response


@router.get("", response_model=AccountListResponse)
async def list_accounts(
    ctx: ReadCtx,
    account_type: AccountType | None = None,
    is_active: bool | None = None,
    include_balance: bool = Query(False, description="Include balance (slower)"),
    limit: int = Query(100, ge=1, le=500, description="Maximum items to return"),
    offset: int = Query(0, ge=0, description="Number of items to skip"),
) -> AccountListResponse:
    """List all accounts with optional filters and pagination.

    Set include_balance=true to calculate balances (may be slower with many accounts).
    """
    db, user_id = ctx.db, ctx.user_id
    accounts, total = await account_service.list_accounts(
        db, user_id, account_type=account_type, is_active=is_active, limit=limit, offset=offset
    )

    balances = {}
    if include_balance:
        balances = await calculate_account_balances(db, accounts, user_id)

    items = []
    for account in accounts:
        response = AccountResponse.model_validate(account)
        if include_balance:
            response.balance = balances.get(account.id)
        items.append(response)

    return AccountListResponse(items=items, total=total)


@router.put("/{account_id}", response_model=AccountResponse)
async def update_account(
    account_id: UUID,
    account_data: AccountUpdate,
    ctx: Ctx,
) -> AccountResponse:
    """Update an account's mutable fields."""
    db, user_id = ctx.db, ctx.user_id
    account = await account_service.update_account(db, user_id, account_id, account_data)

    balance = await calculate_account_balance(db, account.id, user_id)

    response = AccountResponse.model_validate(account)
    response.balance = balance
    return response


@router.delete("/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_account(
    account_id: UUID,
    ctx: Ctx,
) -> None:
    """Delete an account by id."""
    db, user_id = ctx.db, ctx.user_id
    external_blocker = await extraction_account_deletion_blocker(db, account_id)
    await account_service.delete_account(db, user_id, account_id, external_blocker=external_blocker)
