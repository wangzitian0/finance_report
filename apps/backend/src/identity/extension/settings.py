"""Identity-owned user settings and base reporting currency accessors."""

from __future__ import annotations

from collections.abc import Mapping
from inspect import isawaitable
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from src.audit.money import Currency
from src.config import settings
from src.identity.base.types.user import UserContext
from src.identity.extension.sql import User
from src.platform import BASE_CURRENCY_KEY, AppConfig, ResourceNotFoundError


async def _scalar_str(db: AsyncSession, stmt: Any) -> str | None:
    scalar = getattr(db, "scalar", None)
    if scalar is None:
        return None
    res = scalar(stmt)
    val = await res if isawaitable(res) else res
    return val if isinstance(val, str) else None


async def get_operator_base_currency(db: AsyncSession) -> str:
    """Return the operator default base currency, else the env default."""
    operator_default = await _scalar_str(db, select(AppConfig.value).where(AppConfig.key == BASE_CURRENCY_KEY))
    if operator_default is not None:
        return Currency(operator_default).code
    return Currency(settings.base_currency).code


async def get_effective_base_currency(db: AsyncSession, *, user_id: UUID) -> str:
    """Return the user's own value, else the operator default, else the env default."""
    if user_id is None:
        raise TypeError("user_id is required")
    sync_session = getattr(db, "sync_session", None)
    own: str | None = None
    operator_default: str | None = None
    if isinstance(sync_session, Session):
        row = (
            await db.execute(
                select(
                    select(User.base_currency).where(User.id == user_id).scalar_subquery(),
                    select(AppConfig.value).where(AppConfig.key == BASE_CURRENCY_KEY).scalar_subquery(),
                )
            )
        ).first()
        if row is not None:
            own = row[0] if isinstance(row[0], str) else None
            operator_default = row[1] if isinstance(row[1], str) else None
    else:
        own = await _scalar_str(db, select(User.base_currency).where(User.id == user_id))
        if own is None:
            operator_default = await _scalar_str(db, select(AppConfig.value).where(AppConfig.key == BASE_CURRENCY_KEY))

    if own is not None:
        return Currency(own).code
    if operator_default is not None:
        return Currency(operator_default).code
    return Currency(settings.base_currency).code


async def set_base_currency(db: AsyncSession, code: str, *, user_id: UUID) -> str:
    """Persist the user's own base currency and return the stored value."""
    normalized = Currency(code).code
    user = await db.get(User, user_id)
    if user is None:
        raise ResourceNotFoundError("User not found")
    user.base_currency = normalized
    await db.flush()
    return normalized


async def get_user_ai_settings(db: AsyncSession, *, user_id: UUID) -> dict[str, bool]:
    """Return raw AI setting overrides for ``user_id`` or raise ResourceNotFoundError."""
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None:
        raise ResourceNotFoundError("User not found")
    return dict(user.ai_settings) if isinstance(user.ai_settings, Mapping) else {}


async def update_user_ai_settings(
    db: AsyncSession,
    updates: Mapping[str, bool],
    *,
    user_id: UUID,
) -> dict[str, bool]:
    """Merge and flush AI setting overrides for ``user_id``; caller owns commit."""
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None:
        raise ResourceNotFoundError("User not found")
    existing = dict(user.ai_settings) if isinstance(user.ai_settings, Mapping) else {}
    user.ai_settings = {**existing, **updates}
    await db.flush()
    await db.refresh(user)
    return dict(user.ai_settings) if isinstance(user.ai_settings, Mapping) else {}


async def get_user_context(db: AsyncSession, *, user_id: UUID) -> UserContext:
    """Return read-only UserContext with effective base currency and AI overrides."""
    base_currency = await get_effective_base_currency(db, user_id=user_id)
    ai_settings = await get_user_ai_settings(db, user_id=user_id)
    return UserContext(user_id=user_id, base_currency=base_currency, ai_settings=ai_settings)
