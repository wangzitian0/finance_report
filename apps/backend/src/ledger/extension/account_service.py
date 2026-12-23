"""Account management service."""

from collections.abc import Awaitable, Callable, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Select, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit.money import Currency
from src.database import create_session_maker_from_db
from src.ledger.base.nature import (
    ACCOUNT_TYPE_BY_NATURE,
    SYSTEM_ONLY_NATURES,
    AccountNature,
    compatible_natures,
    suggest_account_nature,
)
from src.ledger.base.validators import ValidationError
from src.ledger.base.vocabulary import (
    DEFAULT_BALANCE_SHEET_PREFIX_CODES,
    REALIZED_FX_GAIN_CODE,
    REALIZED_FX_GAIN_NAME,
    REALIZED_FX_LOSS_CODE,
    AccountType,
    general_account_name,
)
from src.ledger.base.types.account import AccountCreate, AccountUpdate
from src.ledger.orm.account import Account
from src.observability import get_logger
from src.platform.base.errors import ConflictError, DomainError, ResourceNotFoundError, ValidationFailedError

logger = get_logger(__name__)

#: Returns the account that a lookup names, or ``None``. It runs on the session that it gets.
AccountFinder = Callable[[AsyncSession], Awaitable[Account | None]]

_ACCOUNT_CREATION_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")

#: How long the own transaction waits for any lock. The lock of another creator lasts milliseconds.
ACCOUNT_CREATION_LOCK_TIMEOUT = "5s"

#: System equity account code for guided/statement opening balance entries (#949).
OPENING_BALANCE_EQUITY_CODE = "3199"

#: System equity account code for cross-period statement gap calibration (#2832).
UNEXPLAINED_GAP_EQUITY_CODE = "3198"

#: Materiality threshold and event type for cross-period statement balance gap calibration (#2832).
CROSS_PERIOD_GAP_PLUG_TOLERANCE = Decimal("0.10")
CROSS_PERIOD_GAP_PLUG_EVENT_TYPE = "cross_period_gap_plug"


class AccountServiceError(DomainError):
    """Base exception for account service errors."""


class AccountNotFoundError(ResourceNotFoundError, AccountServiceError):
    """Account not found error."""


async def opening_balance_currencies(
    db: AsyncSession, user_id: UUID, account_ids: list[UUID], currency: str | None
) -> set[str]:
    """Validate the owned opening targets before requesting historical FX inputs."""
    rows = (
        (await db.execute(select(Account.currency).where(Account.id.in_(account_ids), Account.user_id == user_id)))
        .scalars()
        .all()
    )
    if len(rows) != len(account_ids):
        raise ValidationError("Unknown or non-owned account(s)")
    currencies = {Currency.of(code).code for code in rows}
    if currency and currencies - {Currency.of(currency).code}:
        raise ValidationError("Opening balance currency does not match the currency of account")
    return currencies


def _with_suggestion(account: Account) -> Account:
    """Give a new account that nobody has classified the suggestion of code. It stays unclassified."""
    if account.nature is None and account.suggested_nature is None:
        account.suggested_nature = suggest_account_nature(
            account_type=account.type, name=account.name, code=account.code
        )
    return account


async def suggest_nature_of_bound_account(db: AsyncSession, account_id: UUID) -> None:
    """A statement was bound to this account. Suggest what that proves, unless the nature is confirmed."""
    account = await db.get(Account, account_id)
    if account is None or account.nature is not None:
        return
    suggestion = suggest_account_nature(
        account_type=account.type, name=account.name, code=account.code, custody_bound=True
    )
    if suggestion is not None:
        account.suggested_nature = suggestion
        await db.flush()


def _require_settable_nature(nature: AccountNature | None, account_type: AccountType) -> None:
    """Reject a nature that the caller of ``create_account`` or ``update_account`` cannot set."""
    if nature in SYSTEM_ONLY_NATURES:
        raise ValidationError(f"Nature {nature.value} is set by the system only")
    if nature is not None and ACCOUNT_TYPE_BY_NATURE[nature] is not account_type:
        raise ValidationError(
            f"Nature {nature.value} belongs to a {ACCOUNT_TYPE_BY_NATURE[nature].value} account; "
            f"this account is {account_type.value}"
        )


async def create_account(
    db: AsyncSession, user_id: UUID, account_data: AccountCreate, *, nature: AccountNature | None, guessed: bool = False
) -> Account:
    """Create an account. The caller states the nature: what a person confirmed, what code knows, or ``None``.

    ``guessed`` says that code only guessed ``nature``: the account takes it as a suggestion that waits for a
    person, and stays unclassified.
    """
    _require_settable_nature(nature, account_data.type)
    if account_data.parent_id is not None:
        await get_account(db, user_id, account_data.parent_id)
    account = Account(
        user_id=user_id,
        name=account_data.name,
        code=account_data.code,
        type=account_data.type,
        currency=account_data.currency,
        parent_id=account_data.parent_id,
        description=account_data.description,
        nature=None if guessed else nature,
        suggested_nature=nature if guessed else None,
    )
    db.add(_with_suggestion(account))
    await db.flush()
    await db.refresh(account)
    return account


async def find_or_create_account(
    db: AsyncSession,
    *,
    user_id: UUID,
    find: AccountFinder,
    build: Callable[[], Account],
) -> Account:
    """Return the account that ``find`` names. When none exists, create it so that the creation commits at once.

    No unique index protects a default account or the Processing account. Several requests of one user can
    create the same account together, for example when a user uploads several statements at once. A second row
    breaks the balances of the account and the netting of the Processing account.

    The creation therefore runs in its own short transaction, under a lock that lasts a few milliseconds. The
    new row is visible to every request at once. No request waits for the long transaction of another request.
    A lock that lasted to the end of the caller's transaction would let two requests wait for each other (#2415).
    The account stays when the caller rolls back. An account without entries changes no balance.

    The own transaction cannot see a user row that the caller has not committed (the registration flow). Then
    the caller's session creates the account under the same lock, because nobody else knows that user yet.
    """
    account = await find(db)
    if account is not None:
        return account
    if await _ensure_in_own_transaction(db, user_id=user_id, find=find, build=build):
        account = await find(db)
        if account is not None:
            return account
    await db.execute(_ACCOUNT_CREATION_LOCK, {"key": f"account-creation:{user_id}"})
    account = await find(db)
    if account is None:
        account = _with_suggestion(build())
        db.add(account)
        await db.flush()
        await db.refresh(account)
    return account


async def _ensure_in_own_transaction(
    db: AsyncSession, *, user_id: UUID, find: AccountFinder, build: Callable[[], Account]
) -> bool:
    """Create the account in a transaction of its own. ``False`` means that the caller has to create it."""
    try:
        session_maker = create_session_maker_from_db(db)
    except RuntimeError:
        return False
    async with session_maker() as own, own.begin():
        # The caller waits for this transaction. A lock that the caller holds would block it for good, and the
        # database cannot see that cycle. The timeout turns that case into an error.
        await own.execute(
            text("SELECT set_config('lock_timeout', :timeout, true)"), {"timeout": ACCOUNT_CREATION_LOCK_TIMEOUT}
        )
        user_is_visible = (
            await own.execute(text("SELECT 1 FROM users WHERE id = :user_id"), {"user_id": user_id})
        ).first() is not None
        if not user_is_visible:
            return False
        await own.execute(_ACCOUNT_CREATION_LOCK, {"key": f"account-creation:{user_id}"})
        if await find(own) is None:
            own.add(_with_suggestion(build()))
            await own.flush()
        return True


async def _get_or_create_system_equity_account(
    db: AsyncSession,
    user_id: UUID,
    currency: str,
    *,
    name: str,
    code: str,
    description: str,
    nature: AccountNature | None,
    match_currency: bool = True,
) -> Account:
    normalized_currency = Currency.of(currency).code

    async def find(session: AsyncSession) -> Account | None:
        stmt = select(Account).where(
            Account.user_id == user_id,
            Account.is_system == True,  # noqa: E712
            Account.code == code,
        )
        if match_currency:
            stmt = stmt.where(Account.currency == normalized_currency)
        result = await session.execute(stmt.order_by(Account.created_at, Account.id).limit(1))
        return result.scalars().first()

    return await find_or_create_account(
        db,
        user_id=user_id,
        find=find,
        build=lambda: Account(
            user_id=user_id,
            name=name,
            code=code,
            type=AccountType.EQUITY,
            currency=normalized_currency,
            is_system=True,
            description=description,
            nature=nature,
        ),
    )


async def get_or_create_opening_balance_equity_account(
    db: AsyncSession,
    user_id: UUID,
    currency: str,
    *,
    match_currency: bool = False,
) -> Account:
    """Get or create the Opening Balance Equity account for a user (#949, #2851)."""
    normalized_currency = Currency.of(currency).code
    account = await _get_or_create_system_equity_account(
        db,
        user_id,
        normalized_currency,
        name="Opening Balance Equity",
        code=OPENING_BALANCE_EQUITY_CODE,
        description="System-managed equity account for year-start opening balance entries",
        nature=AccountNature.OPENING_BALANCE,
        match_currency=match_currency,
    )
    if Currency.of(account.currency).code != normalized_currency:
        raise ValidationError(
            f"Opening Balance Equity account currency is {account.currency}; got base currency {normalized_currency}"
        )
    return account


async def get_or_create_unexplained_gap_equity_account(
    db: AsyncSession,
    user_id: UUID,
    currency: str,
) -> Account:
    """Get or create the Unexplained Statement Gap Equity account for a user (#2832)."""
    return await _get_or_create_system_equity_account(
        db,
        user_id,
        currency,
        name="Unexplained Statement Gap Equity",
        code=UNEXPLAINED_GAP_EQUITY_CODE,
        description="System-managed equity account for cross-period statement balance gap calibration",
        nature=AccountNature.UNEXPLAINED_GAP,
        match_currency=True,
    )


def _may_receive(nature: AccountNature | None, also_compatible: Sequence[AccountNature] = ()) -> list:
    """Filters that keep a lookup off an account whose confirmed nature conflicts with what it is about to post.

    An unclassified account stays usable, and a lookup without a nature takes any account.
    """
    if nature is None:
        return []
    accepted = compatible_natures(nature).union(also_compatible)
    return [or_(Account.nature.is_(None), Account.nature.in_(accepted))]


async def _find_default_account(
    session: AsyncSession,
    *,
    user_id: UUID,
    account_type: AccountType,
    resolved_currency: str,
    resolved_name: str,
    resolved_code: str | None,
    nature: AccountNature | None,
    duplicate_logger: Any = None,
) -> Account | None:
    if resolved_code is not None:
        return (
            await session.execute(
                select(Account)
                .where(
                    Account.type == account_type,
                    Account.currency == resolved_currency,
                    Account.user_id == user_id,
                    Account.is_active.is_(True),
                    *_may_receive(nature),
                    or_(Account.code == resolved_code, Account.name == resolved_name),
                    # A code match never takes a realized FX gain account. Older rows of it carry the dividend code.
                    or_(
                        Account.name == resolved_name,
                        ~func.lower(Account.name).contains(REALIZED_FX_GAIN_NAME.lower()),
                    ),
                )
                .order_by((Account.code == resolved_code).desc(), Account.created_at, Account.id)
                .limit(1)
            )
        ).scalar_one_or_none()
    accounts = list(
        (
            await session.execute(
                select(Account)
                .where(
                    Account.name == resolved_name,
                    Account.type == account_type,
                    Account.currency == resolved_currency,
                    Account.user_id == user_id,
                    Account.is_active.is_(True),
                    *_may_receive(nature),
                )
                .order_by(Account.created_at, Account.id)
                .limit(2)
            )
        )
        .scalars()
        .all()
    )
    if len(accounts) > 1:
        (duplicate_logger or logger).error(
            "A user holds more than one default account with one name; the oldest is used",
            user_id=str(user_id),
            account_name=resolved_name,
            account_ids=[str(account.id) for account in accounts],
        )
    return accounts[0] if accounts else None


async def find_default_account(
    db: AsyncSession,
    *,
    user_id: UUID,
    account_type: AccountType,
    currency: str,
    nature: AccountNature | None,
    name: str | None = None,
    code: str | None = None,
) -> Account | None:
    """Find the account that ``get_or_create_default_account`` would reuse, without creating one."""
    resolved_currency = Currency.of(currency).code
    resolved_name = name or general_account_name(account_type, resolved_currency)
    resolved_code = code
    if resolved_code is None and (prefix_and_code := DEFAULT_BALANCE_SHEET_PREFIX_CODES.get(account_type)):
        if resolved_name.startswith(prefix_and_code[0]):
            resolved_code = prefix_and_code[1]
    return await _find_default_account(
        db,
        user_id=user_id,
        account_type=account_type,
        resolved_currency=resolved_currency,
        resolved_name=resolved_name,
        resolved_code=resolved_code,
        nature=nature,
    )


async def get_or_create_default_account(
    db: AsyncSession,
    *,
    user_id: UUID,
    account_type: AccountType,
    currency: str,
    nature: AccountNature | None,
    name: str | None = None,
    code: str | None = None,
    duplicate_logger: Any = None,
    guessed: bool = False,
) -> Account:
    """Resolve or create an active default account scoped by user, type, currency, and name/code.

    ``nature`` is what the caller is about to post. The lookup skips an account whose confirmed nature conflicts
    with it, and a new account takes it: as its nature, or only as a suggestion when the caller ``guessed`` it.
    An account that the lookup finds keeps its own.
    """
    resolved_currency = Currency.of(currency).code
    resolved_name = name or general_account_name(account_type, resolved_currency)
    resolved_code = code
    if resolved_code is None and (prefix_and_code := DEFAULT_BALANCE_SHEET_PREFIX_CODES.get(account_type)):
        if resolved_name.startswith(prefix_and_code[0]):
            resolved_code = prefix_and_code[1]

    cache = db.info.setdefault("_default_account_cache", {})
    cache_key = (user_id, resolved_name, account_type, resolved_currency, resolved_code, nature, guessed)
    if cache_key in cache:
        return cache[cache_key]

    async def find(session: AsyncSession) -> Account | None:
        return await _find_default_account(
            session,
            user_id=user_id,
            account_type=account_type,
            resolved_currency=resolved_currency,
            resolved_name=resolved_name,
            resolved_code=resolved_code,
            nature=nature,
            duplicate_logger=duplicate_logger,
        )

    account = await find_or_create_account(
        db,
        user_id=user_id,
        find=find,
        build=lambda: Account(
            user_id=user_id,
            name=resolved_name,
            code=resolved_code,
            type=account_type,
            currency=resolved_currency,
            nature=None if guessed else nature,
            suggested_nature=nature if guessed else None,
        ),
    )
    cache[cache_key] = account
    return account


async def get_or_create_fx_gain_loss_account(
    db: AsyncSession,
    *,
    user_id: UUID,
    base_currency: str,
    is_gain: bool,
) -> Account:
    """Resolve or create the user's Realized FX Gain (4320) or Realized FX Loss (5310) account.

    The gain account is found by its name only: another account that carries the code never receives a gain.
    """
    if is_gain:
        return await get_or_create_named_account(
            db,
            user_id=user_id,
            name=REALIZED_FX_GAIN_NAME,
            account_type=AccountType.INCOME,
            currency=base_currency,
            code=REALIZED_FX_GAIN_CODE,
            nature=AccountNature.FX_GAIN,
        )
    return await get_or_create_default_account(
        db,
        user_id=user_id,
        account_type=AccountType.EXPENSE,
        currency=base_currency,
        name="Realized FX Loss",
        code=REALIZED_FX_LOSS_CODE,
        nature=AccountNature.FX_LOSS,
    )


async def list_accounts(
    db: AsyncSession,
    user_id: UUID,
    account_type: AccountType | None = None,
    is_active: bool | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[Account], int]:
    base_query = select(Account).where(Account.user_id == user_id)
    base_query = base_query.where(Account.is_system == False)  # noqa: E712
    # Hide system accounts from user-facing lists

    if account_type:
        base_query = base_query.where(Account.type == account_type)
    if is_active is not None:
        base_query = base_query.where(Account.is_active == is_active)

    count_query = select(func.count()).select_from(base_query.subquery())
    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    query = base_query.order_by(Account.type, Account.name).limit(limit).offset(offset)
    result = await db.execute(query)
    accounts = list(result.scalars().all())

    return accounts, total


async def get_account(db: AsyncSession, user_id: UUID, account_id: UUID) -> Account:
    result = await db.execute(select(Account).where(Account.id == account_id).where(Account.user_id == user_id))
    account = result.scalar_one_or_none()

    if not account:
        raise AccountNotFoundError(f"Account {account_id} not found")

    return account


_MAX_PARENT_HOPS = 64


async def _validate_parent_hierarchy(
    db: AsyncSession,
    user_id: UUID,
    account_id: UUID | None,
    parent_id: UUID,
) -> Account:
    """Validate that parent_id belongs to user_id and introduces no hierarchy cycle."""
    if account_id is not None and parent_id == account_id:
        raise ValidationError("Account cannot be its own parent")
    parent = await get_account(db, user_id, parent_id)
    if account_id is None:
        return parent
    visited: set[UUID] = {account_id, parent.id}
    cursor_parent_id = parent.parent_id
    hops = 0
    while cursor_parent_id is not None:
        hops += 1
        if hops > _MAX_PARENT_HOPS:
            raise ValidationError("Account hierarchy exceeds maximum depth")
        if cursor_parent_id in visited:
            raise ValidationError("Account hierarchy cannot contain cycles")
        visited.add(cursor_parent_id)
        cursor_parent_id = (
            await db.execute(
                select(Account.parent_id).where(Account.id == cursor_parent_id, Account.user_id == user_id)
            )
        ).scalar_one_or_none()
    return parent


async def update_account(db: AsyncSession, user_id: UUID, account_id: UUID, account_data: AccountUpdate) -> Account:
    account = await get_account(db, user_id, account_id)
    if account.is_system:
        raise ValidationError("System accounts cannot be modified or deleted")
    update_data = account_data.model_dump(exclude_unset=True)
    if "parent_id" in update_data and update_data["parent_id"] is not None:
        await _validate_parent_hierarchy(db, user_id, account_id, update_data["parent_id"])
    _require_settable_nature(update_data.get("nature"), account.type)

    for field, value in update_data.items():
        if hasattr(account, field):
            setattr(account, field, value)

    await db.flush()
    await db.refresh(account)

    return account


async def ledger_account_deletion_blocker(db: AsyncSession, user_id: UUID, account_id: UUID) -> str | None:
    """Return a conflict reason when ledger hierarchy or opening-position records still reference account_id."""
    from src.ledger.orm.opening_position import OpeningPositionRecord

    child_exists = (
        await db.execute(select(Account.id).where(Account.user_id == user_id, Account.parent_id == account_id).limit(1))
    ).scalar_one_or_none()
    if child_exists is not None:
        return "Cannot delete account with child accounts. Reassign or delete child accounts first."
    opening_exists = (
        await db.execute(
            select(OpeningPositionRecord.id).where(OpeningPositionRecord.account_id == account_id).limit(1)
        )
    ).scalar_one_or_none()
    if opening_exists is not None:
        return "Cannot delete account referenced by opening balance records. Archive it instead."
    return None


async def account_has_journal_lines(db: AsyncSession, account_id: UUID) -> bool:
    """Return True when at least one journal line references ``account_id``."""
    from src.ledger.orm.journal import JournalLine

    result = await db.execute(select(JournalLine.id).where(JournalLine.account_id == account_id).limit(1))
    return result.scalar_one_or_none() is not None


async def find_named_account(
    db: AsyncSession,
    *,
    user_id: UUID,
    names: Sequence[str],
    account_type: AccountType,
    currency: str,
    nature: AccountNature | None,
    also_compatible: Sequence[AccountNature] = (),
    match_currency: bool = True,
    active_only: bool = True,
    only_codes: Sequence[str] = (),
    exclude_codes: Sequence[str] = (),
    exclude_account_ids: Select[tuple[UUID]] | None = None,
    fallback_types: Sequence[AccountType] = (),
) -> Account | None:
    """Return the oldest account that carries one of ``names`` and passes the filters, or ``None``.

    ``only_codes`` and ``exclude_codes`` keep the cash side and the investment side apart: an account of one
    side is never returned to the other, even when both carry the same name. An account whose confirmed nature
    conflicts with ``nature`` (and is not in ``also_compatible``) is skipped.
    """
    resolved_currency = Currency.of(currency).code
    account_code = func.upper(func.trim(Account.code))
    filters = [Account.user_id == user_id, Account.name.in_(tuple(names)), *_may_receive(nature, also_compatible)]
    if match_currency:
        filters.append(Account.currency == resolved_currency)
    if active_only:
        filters.append(Account.is_active.is_(True))
    if only_codes:
        filters.append(account_code.in_(tuple(only_codes)))
    if exclude_codes:
        filters.append(or_(Account.code.is_(None), account_code.not_in(tuple(exclude_codes))))
    if exclude_account_ids is not None:
        filters.append(Account.id.not_in(exclude_account_ids))

    type_clauses = [Account.type == account_type]
    if fallback_types:
        type_clauses.append(Account.type.in_(tuple(fallback_types)))
    for clause in type_clauses:
        found = (
            await db.execute(select(Account).where(*filters, clause).order_by(Account.created_at, Account.id).limit(1))
        ).scalar_one_or_none()
        if found is not None:
            return found
    return None


async def get_or_create_named_account(
    db: AsyncSession,
    *,
    user_id: UUID,
    name: str,
    account_type: AccountType,
    currency: str,
    nature: AccountNature | None,
    also_compatible: Sequence[AccountNature] = (),
    code: str | None = None,
    description: str | None = None,
    match_currency: bool = True,
    active_only: bool = True,
    alias_names: Sequence[str] = (),
    only_codes: Sequence[str] = (),
    exclude_codes: Sequence[str] = (),
    fallback_types: Sequence[AccountType] = (),
    guessed: bool = False,
) -> Account:
    """Resolve an account by ``name`` or ``alias_names`` (see ``find_named_account``), or create it as ``name``.

    ``nature`` is what the caller is about to post. The lookup skips an account whose confirmed nature conflicts
    with it, and a new account takes it: as its nature, or only as a suggestion when the caller ``guessed`` it.
    An account that the lookup finds keeps its own.
    """
    resolved_currency = Currency.of(currency).code

    async def find(session: AsyncSession) -> Account | None:
        return await find_named_account(
            session,
            user_id=user_id,
            names=(name, *alias_names),
            account_type=account_type,
            currency=resolved_currency,
            nature=nature,
            also_compatible=also_compatible,
            match_currency=match_currency,
            active_only=active_only,
            only_codes=only_codes,
            exclude_codes=exclude_codes,
            fallback_types=fallback_types,
        )

    return await find_or_create_account(
        db,
        user_id=user_id,
        find=find,
        build=lambda: Account(
            user_id=user_id,
            name=name,
            type=account_type,
            currency=resolved_currency,
            code=code,
            description=description,
            is_active=True,
            nature=None if guessed else nature,
            suggested_nature=nature if guessed else None,
        ),
    )


async def delete_account_row(db: AsyncSession, account: Account) -> None:
    """Delete an unreferenced Account ORM row within the caller's transaction."""
    await db.delete(account)
    await db.flush()


async def delete_account_by_id(db: AsyncSession, account_id: UUID) -> None:
    """Delete an unreferenced Account ORM row by ID within the caller's transaction."""
    account = await db.get(Account, account_id)
    if account is not None:
        await delete_account_row(db, account)


async def delete_account(
    db: AsyncSession,
    user_id: UUID,
    account_id: UUID,
    *,
    external_blocker: str | None = None,
) -> None:
    """Validate ownership and dependency blockers, then delete ``account_id``."""
    account = await get_account(db, user_id, account_id)
    if account.is_system:
        raise ValidationFailedError("System accounts cannot be modified or deleted")
    if await account_has_journal_lines(db, account_id):
        raise ValidationFailedError("Cannot delete account with existing transactions. Archive it instead.")
    blocker = await ledger_account_deletion_blocker(db, user_id, account_id) or external_blocker
    if blocker:
        raise ConflictError(blocker)
    await db.delete(account)
    await db.flush()


async def ensure_owned_account(db: AsyncSession, user_id: UUID, account_id: UUID) -> None:
    """Verify that ``account_id`` exists and belongs to ``user_id``."""
    try:
        await get_account(db, user_id, account_id)
    except AccountNotFoundError as exc:
        raise ResourceNotFoundError("Account not found") from exc
