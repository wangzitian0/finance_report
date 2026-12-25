"""Current-user settings endpoints."""

from fastapi import APIRouter

from src.book import rebuild
from src.config import settings
from src.deps import Ctx, ReadCtx
from src.extraction import (
    auto_accept_preference,
    effective_auto_accept,
    effective_classification,
    effective_reconciliation,
)
from src.identity import (
    BaseCurrencyResponse,
    BaseCurrencyUpdate,
    UserAiSettingsResponse,
    UserAiSettingsUpdate,
    get_user_ai_settings,
    set_base_currency,
    set_user_reporting_standard,
    update_user_ai_settings,
)
from src.schemas.reporting import ReportingStandardResponse, ReportingStandardUpdate

router = APIRouter(prefix="/users/me/settings", tags=["user-settings"])


def _effective_settings(ai_settings: dict[str, bool] | None) -> UserAiSettingsResponse:
    overrides = ai_settings or {}
    return UserAiSettingsResponse(
        enable_ai_reconciliation=effective_reconciliation(overrides),
        enable_ai_classification=effective_classification(overrides),
        # The panel edits the preference. It must not read back the effective value, or a save would store
        # "off" for a user who never chose it (AI classification off, or the operator flag off).
        auto_accept_ai_suggestions=auto_accept_preference(overrides),
        auto_accept_ai_suggestions_active=effective_auto_accept(overrides),
    )


@router.get("", response_model=UserAiSettingsResponse)
async def get_current_user_settings(
    ctx: ReadCtx,
) -> UserAiSettingsResponse:
    """Return effective current-user AI settings."""
    overrides = await get_user_ai_settings(ctx.db, user_id=ctx.user_id)
    return _effective_settings(overrides)


@router.patch("", response_model=UserAiSettingsResponse)
async def patch_current_user_settings(
    payload: UserAiSettingsUpdate,
    ctx: Ctx,
) -> UserAiSettingsResponse:
    """Persist current-user AI setting overrides."""
    updates = payload.model_dump(exclude_unset=True, exclude_none=True)
    overrides = await update_user_ai_settings(ctx.db, updates, user_id=ctx.user_id)
    return _effective_settings(overrides)


@router.get("/base-currency", response_model=BaseCurrencyResponse)
async def get_base_currency(
    ctx: ReadCtx,
) -> BaseCurrencyResponse:
    """Return the caller's effective base currency (own value, operator default, env default)."""
    return BaseCurrencyResponse(base_currency=await ctx.get_base_currency())


@router.put("/base-currency", response_model=BaseCurrencyResponse)
async def update_base_currency(
    payload: BaseCurrencyUpdate,
    ctx: Ctx,
) -> BaseCurrencyResponse:
    """Persist the caller's own base currency. Invalid ISO 4217 code -> HTTP 422."""
    stored = await set_base_currency(ctx.db, payload.base_currency, user_id=ctx.user_id)
    if settings.book_from_rows:
        # The entries of the book hold the rates to the base currency.
        await rebuild(ctx.db, ctx.user_id)
    return BaseCurrencyResponse(base_currency=stored)


@router.get("/reporting-standard", response_model=ReportingStandardResponse)
async def get_reporting_standard(
    ctx: ReadCtx,
) -> ReportingStandardResponse:
    """Return the standard that the caller's reports follow."""
    return ReportingStandardResponse(reporting_standard=await ctx.get_reporting_standard())


@router.put("/reporting-standard", response_model=ReportingStandardResponse)
async def update_reporting_standard(
    payload: ReportingStandardUpdate,
    ctx: Ctx,
) -> ReportingStandardResponse:
    """Persist the caller's reporting standard. An unknown standard -> HTTP 422."""
    await set_user_reporting_standard(ctx.db, payload.reporting_standard.value, user_id=ctx.user_id)
    return ReportingStandardResponse(reporting_standard=payload.reporting_standard)
