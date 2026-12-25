"""The accounts that a statement posts to: a default account, and the one of a second currency."""

from typing import Literal, overload
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction.extension.custody_binding import (
    custody_account_nature,
    find_bound_bank_custody_account,
    resolve_bank_custody_account,
)
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import (
    AccountLike,
    AccountNature,
    AccountType,
    account_service,
)
from src.observability import get_logger

logger = get_logger(__name__)


async def get_or_create_account(
    db: AsyncSession,
    *,
    name: str,
    account_type: AccountType,
    currency: str,
    user_id: UUID,
    nature: AccountNature | None,
    guessed: bool = False,
) -> AccountLike:
    """Fetch or create an active default account, reusing the oldest on legacy duplicates."""
    return await account_service.get_or_create_default_account(
        db,
        user_id=user_id,
        account_type=account_type,
        currency=currency,
        name=name,
        nature=nature,
        guessed=guessed,
        duplicate_logger=logger,
    )


@overload
async def resolve_secondary_currency_custody_account(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    user_id: UUID,
    currency: str,
    account_type: AccountType = AccountType.ASSET,
    create_if_missing: Literal[True] = True,
) -> AccountLike: ...


@overload
async def resolve_secondary_currency_custody_account(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    user_id: UUID,
    currency: str,
    account_type: AccountType = AccountType.ASSET,
    create_if_missing: Literal[False],
) -> AccountLike | None: ...


async def resolve_secondary_currency_custody_account(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    user_id: UUID,
    currency: str,
    account_type: AccountType = AccountType.ASSET,
    create_if_missing: bool = True,
) -> AccountLike | None:
    """Resolve or create a custody account for a secondary statement currency."""
    if statement.institution and statement.account_last4:
        if create_if_missing:
            return await resolve_bank_custody_account(
                db,
                user_id=user_id,
                institution=statement.institution,
                account_last4=statement.account_last4,
                currency=currency,
                create_if_missing=True,
                account_type=account_type,
            )
        return await find_bound_bank_custody_account(
            db,
            user_id=user_id,
            institution=statement.institution,
            account_last4=statement.account_last4,
            currency=currency,
        )
    name = f"{statement.institution or 'Statement Account'} ({currency})"
    if not create_if_missing:
        return await account_service.find_default_account(
            db,
            user_id=user_id,
            account_type=account_type,
            currency=currency,
            name=name,
            nature=custody_account_nature(account_type),
        )
    return await get_or_create_account(
        db,
        name=name,
        account_type=account_type,
        currency=currency,
        user_id=user_id,
        nature=custody_account_nature(account_type),
        guessed=True,
    )
