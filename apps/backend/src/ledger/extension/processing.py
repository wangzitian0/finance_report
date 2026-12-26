"""The one Processing account of a user."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.ledger.base.nature import AccountNature
from src.ledger.base.processing import (
    PROCESSING_ACCOUNT_CODE,
    PROCESSING_ACCOUNT_DESCRIPTION,
    PROCESSING_ACCOUNT_NAME,
    PROCESSING_ACCOUNT_TYPE,
)
from src.ledger.extension import account_service
from src.ledger.orm.account import Account
from src.observability import get_logger

logger = get_logger(__name__)


async def get_or_create_processing_account(
    db: AsyncSession,
    user_id: UUID,
    *,
    currency: str,
) -> Account:
    """Get or create the per-user Processing virtual account."""
    return await account_service.find_or_create_account(
        db,
        user_id=user_id,
        find=lambda session: find_processing_account(session, user_id),
        build=lambda: Account(
            user_id=user_id,
            name=PROCESSING_ACCOUNT_NAME,
            code=PROCESSING_ACCOUNT_CODE,
            type=PROCESSING_ACCOUNT_TYPE,
            currency=currency,
            is_system=True,
            description=PROCESSING_ACCOUNT_DESCRIPTION,
            nature=AccountNature.CASH_IN_TRANSIT,
        ),
    )


async def find_processing_account(db: AsyncSession, user_id: UUID) -> Account | None:
    """Look up the Processing account of a user without creating one."""
    accounts = list(
        (
            await db.execute(
                select(Account)
                .where(Account.user_id == user_id, Account.is_system == True, Account.code == PROCESSING_ACCOUNT_CODE)  # noqa: E712
                .order_by(Account.created_at, Account.id)
                .limit(2)
            )
        )
        .scalars()
        .all()
    )
    if len(accounts) > 1:
        logger.error(
            "A user holds more than one Processing account; the oldest is used",
            user_id=str(user_id),
            account_ids=[str(a.id) for a in accounts],
        )
    return accounts[0] if accounts else None
