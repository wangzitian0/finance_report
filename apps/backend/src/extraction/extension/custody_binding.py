"""Resolve exact bank custody independently of a mutable account display name."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import Date, and_, cast, func, literal, or_, select, text, union
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit.money.currency import normalize_currency_code
from src.extraction.base.account_of_history import only_owes
from src.extraction.base.read_models import StatementSummaryView
from src.extraction.base.result import StatementEvidenceType, StatementExtractionResult, StatementSourceType
from src.extraction.base.source_vocabulary import BankStatementStatus, DocumentType
from src.extraction.base.shared_days import Listing
from src.extraction.extension._base import ExtractionError
from src.extraction.extension.shared_days import listings_of
from src.extraction.orm.bank_custody_binding import BankCustodyBinding
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.reviewed_statement_envelope import ReviewedStatementEnvelope, StatementExtractionResultRecord
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import (
    NON_CASH_ASSET_CODES,
    PROCESSING_ACCOUNT_CODE,
    AccountCreate,
    AccountLike,
    AccountNature,
    AccountType,
    account_service,
    cash_custody_account_ids_subquery,
    get_account_by_id,
)
from src.platform import ValidationFailedError


class CustodyBindingNotEstablishedError(ExtractionError):
    """Raised when create_if_missing=False and no established custody account exists."""


@dataclass(frozen=True, slots=True)
class BankCustodyAllocation:
    account: AccountLike
    binding: BankCustodyBinding
    account_created: bool
    binding_created: bool


_CREDIT_CARD_MARKERS = (
    "credit card",
    "credit_card",
    "card statement",
    "mastercard",
    "visa",
    "amex",
    "american express",
    "discover card",
)


def is_credit_card_statement(
    *,
    institution: str | None = None,
    filename: str | None = None,
    opening_balance: Decimal | None = None,
    closing_balance: Decimal | None = None,
    is_credit_card: bool = False,
    listing: Listing | None = None,
) -> bool:
    """Whether billing markers, metadata or balances below zero say that it is of a card. ``listing``: also a new one."""
    if is_credit_card:
        return True
    text_sample = f"{institution or ''} {filename or ''}".lower()
    if any(marker in text_sample for marker in _CREDIT_CARD_MARKERS):
        return True
    if listing is not None and only_owes(listing):
        return True
    return (
        opening_balance is not None
        and closing_balance is not None
        and opening_balance < Decimal("0")
        and closing_balance <= Decimal("0")
    )


def custody_account_type_for_statement(
    *,
    institution: str | None = None,
    filename: str | None = None,
    opening_balance: Decimal | None = None,
    closing_balance: Decimal | None = None,
    is_credit_card: bool = False,
    listing: Listing | None = None,
) -> AccountType:
    """Classify credit card statements as LIABILITY custody and depository statements as ASSET."""
    if is_credit_card_statement(
        institution=institution,
        filename=filename,
        opening_balance=opening_balance,
        closing_balance=closing_balance,
        is_credit_card=is_credit_card,
        listing=listing,
    ):
        return AccountType.LIABILITY
    return AccountType.ASSET


async def custody_account_type_of(
    db: AsyncSession, statement: StatementSummaryView, *, filename: str | None = None
) -> AccountType:
    """The type of the account that a stored statement is of. Its rows are read only where the balances leave it open."""
    opening, closing, listing = statement.opening_balance, statement.closing_balance, None
    if opening == 0 and closing is not None and closing < 0 and statement.currency:
        listings = (await listings_of(db, statement.user_id, [statement.id])).get(statement.id, {})
        listing = listings.get(normalize_currency_code(statement.currency))
    return custody_account_type_for_statement(
        institution=statement.institution,
        filename=filename,
        opening_balance=opening,
        closing_balance=closing,
        listing=listing,
    )


def statement_balance_to_ledger_amount(account_type: AccountType, statement_amount: Decimal) -> Decimal:
    """Map statement-signed balances to ledger-normal magnitude (+debt for LIABILITY, +cash for ASSET)."""
    if account_type is AccountType.LIABILITY:
        return -statement_amount
    return statement_amount


def is_bank_custody_source(source: StatementExtractionResult | None, document: UploadedDocument | None) -> bool:
    """Prefer typed source evidence; retain legacy bank routing without absorbing brokerage."""
    if source is not None:
        if source.evidence_type is not StatementEvidenceType.TRANSACTION_LEDGER:
            return False
        if source.source_type is StatementSourceType.BANK:
            return True
        positions = getattr(source, "positions", None)
        return (
            source.source_type is StatementSourceType.BROKERAGE
            and isinstance(positions, tuple | list)
            and len(positions) == 0
        )
    return document is None or document.document_type is not DocumentType.BROKERAGE_STATEMENT


async def coverage_bank_custody_account_ids(
    db: AsyncSession,
    *,
    user_id: UUID,
    as_of: date,
    out_latest_approved_end: list[date | None] | None = None,
) -> frozenset[UUID]:
    """The custody accounts of the user's bank statements that start on or before ``as_of`` (#2646, #2726).

    One query. It is a deliberate superset of the cash accounts of the report package. The package
    keeps a bank statement by the trace decision of its current source result, not by its status:
    a statement can stay ``parsed`` with an authoritative decision (a confirmed envelope before
    approval, an auto-approval that falls back to review). So no status filter applies. The
    package also reads a statement that closes after ``as_of`` when it has movement in the period,
    so the period end is not a filter. A wider set can only move the coverage start later; it can
    never cause ``opening_coverage_starts_after_period``. The period start of a statement is the
    first value that is not empty in this order: the newest reviewed envelope (by ``created_at``)
    on the current source result, the current source result, the summary. The package reads only
    the first two. The summary start is a fallback that can only make the set wider. A bank
    statement is a statement whose current source result has the source type ``bank_statement``.
    The composite foreign key of the source result holds the user of the statement, so one user
    filter covers both rows. When ``out_latest_approved_end`` is provided, the same query also reads
    the latest approved statement ``period_end`` on or before ``as_of`` (#2726).
    """
    # The package reads the period start of the newest envelope (by created_at) on the current
    # source result, else of the current source result. A re-parse can clear the summary period
    # while the envelope stays current (#2646 review of #2717). The summary start is only a
    # fallback that makes the set wider. An empty payload start reads as no start, as in
    # StatementExtractionResult.from_payload. A NULL start fails "<= as_of", so no IS NOT NULL.
    envelope_start = (
        select(ReviewedStatementEnvelope.period_start)
        .where(
            ReviewedStatementEnvelope.user_id == StatementSummary.user_id,
            ReviewedStatementEnvelope.statement_id == StatementSummary.id,
            ReviewedStatementEnvelope.source_result_id == StatementSummary.current_extraction_result_id,
        )
        .order_by(ReviewedStatementEnvelope.created_at.desc())
        .limit(1)
        .correlate(StatementSummary)
        .scalar_subquery()
    )
    result_start = cast(func.nullif(StatementExtractionResultRecord.payload["period_start"].astext, ""), Date)
    period_start = func.coalesce(envelope_start, result_start, StatementSummary.period_start)
    has_brokerage_cash_balances = and_(
        func.jsonb_typeof(StatementExtractionResultRecord.payload["balances"]) == "array",
        func.jsonb_array_length(StatementExtractionResultRecord.payload["balances"]) > 0,
    )
    has_brokerage_cash_txns = and_(
        func.jsonb_typeof(StatementExtractionResultRecord.payload["transactions"]) == "array",
        func.jsonb_array_length(StatementExtractionResultRecord.payload["transactions"]) > 0,
    )
    is_bank_source = or_(
        StatementExtractionResultRecord.payload["source_type"].astext == StatementSourceType.BANK.value,
        StatementExtractionResultRecord.payload["evidence_type"].astext
        == StatementEvidenceType.TRANSACTION_LEDGER.value,
        and_(
            StatementExtractionResultRecord.payload["source_type"].astext == StatementSourceType.BROKERAGE.value,
            or_(
                has_brokerage_cash_balances,
                has_brokerage_cash_txns,
            ),
        ),
        and_(
            StatementExtractionResultRecord.id.is_(None),
            StatementSummary.status == BankStatementStatus.APPROVED,
        ),
    )
    cash_custody_ids = cash_custody_account_ids_subquery(user_id)
    primary_accounts = (
        select(StatementSummary.account_id.label("account_id"))
        .outerjoin(
            StatementExtractionResultRecord,
            StatementExtractionResultRecord.id == StatementSummary.current_extraction_result_id,
        )
        .where(
            StatementSummary.user_id == user_id,
            StatementSummary.account_id.is_not(None),
            StatementSummary.account_id.in_(cash_custody_ids),
            period_start <= as_of,
            is_bank_source,
        )
    )
    secondary_accounts = (
        select(BankCustodyBinding.account_id.label("account_id"))
        .join(
            StatementSummary,
            and_(
                StatementSummary.user_id == BankCustodyBinding.user_id,
                StatementSummary.institution == BankCustodyBinding.institution,
                StatementSummary.account_last4 == BankCustodyBinding.account_last4,
            ),
        )
        .outerjoin(
            StatementExtractionResultRecord,
            StatementExtractionResultRecord.id == StatementSummary.current_extraction_result_id,
        )
        .where(
            StatementSummary.user_id == user_id,
            StatementSummary.account_last4.is_not(None),
            BankCustodyBinding.account_id.in_(cash_custody_ids),
            period_start <= as_of,
            is_bank_source,
        )
    )
    custody_cte = union(primary_accounts, secondary_accounts).cte("custody_accounts")
    latest_cte = (
        select(func.max(StatementSummary.period_end).label("latest_end"))
        .where(
            StatementSummary.user_id == user_id,
            StatementSummary.status == BankStatementStatus.APPROVED,
            StatementSummary.period_end.is_not(None),
            StatementSummary.period_end <= as_of,
        )
        .cte("latest_approved_statement")
    )
    rows = (
        await db.execute(
            select(custody_cte.c.account_id, latest_cte.c.latest_end).select_from(
                latest_cte.outerjoin(custody_cte, literal(True))
            )
        )
    ).all()
    if out_latest_approved_end is not None:
        out_latest_approved_end.clear()
        out_latest_approved_end.append(rows[0][1] if rows else None)
    return frozenset(account_id for account_id, _ in rows if account_id is not None)


async def resolve_cash_flow_custody_ids(
    db: AsyncSession,
    *,
    user_id: UUID,
    as_of: date,
) -> frozenset[UUID] | None:
    """Return cash custody account IDs, empty set for non-cash statements, or None when none exist."""
    latest_approved_end: list[date | None] = []
    custody_ids = await coverage_bank_custody_account_ids(
        db,
        user_id=user_id,
        as_of=as_of,
        out_latest_approved_end=latest_approved_end,
    )
    if custody_ids:
        return custody_ids
    if latest_approved_end and latest_approved_end[0] is not None:
        return frozenset()
    has_any_statement = (
        await db.execute(
            select(StatementSummary.id)
            .where(
                StatementSummary.user_id == user_id,
                or_(
                    StatementSummary.status == BankStatementStatus.APPROVED,
                    StatementSummary.current_extraction_result_id.is_not(None),
                ),
                or_(StatementSummary.period_start.is_(None), StatementSummary.period_start <= as_of),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if has_any_statement is not None:
        return frozenset()
    return None


async def read_account_institutions(db: AsyncSession, user_id: UUID) -> dict[UUID, str]:
    """The institution whose statements each account of ``user_id`` holds, for the accounts that hold one."""
    rows = await db.execute(
        select(BankCustodyBinding.account_id, BankCustodyBinding.institution)
        .where(BankCustodyBinding.user_id == user_id)
        .order_by(BankCustodyBinding.account_id, BankCustodyBinding.id)
    )
    return {account_id: institution for account_id, institution in rows}


_CUSTODY_ACCOUNT_CODES = ("AUTO-BANK", "AUTO-CARD")


def _custody_account_code(account_type: AccountType) -> str:
    return "AUTO-CARD" if account_type is AccountType.LIABILITY else "AUTO-BANK"


def custody_account_nature(account_type: AccountType) -> AccountNature:
    """What a statement's own account holds: debt on a credit card, or money.

    Which of the two a statement gets is a heuristic (``is_credit_card_statement``). Callers therefore pass it as
    ``guessed``: it keeps them off an account that a person classified otherwise, and a new account only takes it
    as a suggestion until a person confirms it (#3508).
    """
    return AccountNature.CREDIT_CARD if account_type is AccountType.LIABILITY else AccountNature.CASH


def custody_account_names(institution: str, account_last4: str | None) -> tuple[str, ...]:
    """Every name of the custody account of one source identity. The first one is the name of a new account.

    The other formats belong to accounts that older statement paths created. Every lookup accepts them.
    """
    institution = institution.strip()
    last4 = (account_last4 or "").strip()
    if not last4:
        return (institution,)
    return (f"{institution} ••{last4}", f"{institution} *{last4}")


async def _lock_custody_identity(
    db: AsyncSession, *, user_id: UUID, institution: str, account_last4: str, currency: str
) -> None:
    """Serialize every path that resolves or creates the custody account of one identity, until commit."""
    identity = [str(user_id), institution.strip(), account_last4.strip(), currency]
    lock_key = json.dumps(identity, separators=(",", ":"))
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"bank-custody:{lock_key}"}
    )


async def get_or_create_custody_account(
    db: AsyncSession,
    *,
    user_id: UUID,
    institution: str,
    account_last4: str | None,
    currency: str,
    account_type: AccountType,
    description: str,
) -> AccountLike:
    """Resolve or create the cash account of a statement that has no custody binding of its own.

    The bound account of the identity wins. Otherwise the account is found by any of its names. An investment
    account is never taken, even when a broker has the same name as the institution.
    """
    currency = normalize_currency_code(currency)
    if institution and account_last4:
        await _lock_custody_identity(
            db, user_id=user_id, institution=institution, account_last4=account_last4, currency=currency
        )
        bound = await find_bound_bank_custody_account(
            db, user_id=user_id, institution=institution, account_last4=account_last4, currency=currency
        )
        if bound is not None and (bound.code or "").strip().upper() not in NON_CASH_ASSET_CODES:
            return bound
    name, *alias_names = custody_account_names(institution, account_last4)
    return await account_service.get_or_create_named_account(
        db,
        user_id=user_id,
        name=name,
        alias_names=alias_names,
        account_type=account_type,
        currency=currency,
        code=_custody_account_code(account_type),
        nature=custody_account_nature(account_type),
        guessed=True,
        description=description,
        exclude_codes=(*sorted(NON_CASH_ASSET_CODES), PROCESSING_ACCOUNT_CODE),
    )


async def validate_custody_account(
    db: AsyncSession, *, user_id: UUID, account_id: UUID, currency: str | None
) -> AccountLike:
    account = await get_account_by_id(db, account_id)
    if account is None or account.user_id != user_id:
        raise ExtractionError("Custody account must be owned by the importing user")
    if account.type not in (AccountType.ASSET, AccountType.LIABILITY) or account.is_system:
        raise ExtractionError("Custody account must be a non-system asset or liability account")
    if not account.is_active:
        raise ExtractionError("Custody account is archived; an active account is required")
    if currency is not None and account.currency != normalize_currency_code(currency):
        raise ExtractionError("Custody account currency does not match the source")
    return account


async def _historical_account_ids(
    db: AsyncSession,
    *,
    user_id: UUID,
    institution: str,
    account_last4: str,
    currency: str,
    allow_unproven: bool = False,
) -> set[UUID]:
    """Adopt retained sources only after the immutable source and custody agree."""
    statements = (
        (
            await db.execute(
                select(StatementSummary)
                .outerjoin(
                    StatementExtractionResultRecord,
                    StatementExtractionResultRecord.id == StatementSummary.current_extraction_result_id,
                )
                .where(
                    StatementSummary.user_id == user_id,
                    or_(
                        and_(
                            StatementSummary.institution == institution,
                            StatementSummary.account_last4 == account_last4,
                            StatementSummary.currency == currency,
                        ),
                        and_(
                            StatementExtractionResultRecord.payload["institution"].astext == institution,
                            StatementExtractionResultRecord.payload["account_last4"].astext == account_last4,
                            StatementExtractionResultRecord.payload["statement_currency"].astext == currency,
                        ),
                    ),
                    StatementSummary.account_id.is_not(None),
                    StatementSummary.status != BankStatementStatus.REJECTED,
                )
            )
        )
        .scalars()
        .all()
    )
    accounts: set[UUID] = set()
    for statement in statements:
        if (statement.institution, statement.account_last4, statement.currency) != (
            institution,
            account_last4,
            currency,
        ):
            raise ExtractionError("Historical custody projection contradicts its immutable source")
        document = (
            await db.get(UploadedDocument, statement.uploaded_document_id) if statement.uploaded_document_id else None
        )
        source = (
            await db.get(StatementExtractionResultRecord, statement.current_extraction_result_id)
            if statement.current_extraction_result_id
            else None
        )
        if document is None or document.user_id != user_id or document.file_hash != statement.file_hash:
            raise ExtractionError("Historical custody source needs review before account adoption")
        if source is None:
            if document.document_type is DocumentType.BROKERAGE_STATEMENT:
                raise ExtractionError("Historical custody is a brokerage source, not a bank account")
            if statement.current_extraction_result_id is not None or not allow_unproven:
                raise ExtractionError(
                    "Historical custody lacks immutable evidence; explicitly select its owned account to resolve"
                )
        else:
            if (
                source.user_id != user_id
                or source.statement_id != statement.id
                or source.source_content_digest != document.file_hash
            ):
                raise ExtractionError("Historical custody source ownership or digest is inconsistent")
            try:
                result = StatementExtractionResult.from_payload(source.payload)
            except (ValueError, TypeError, KeyError) as exc:
                raise ExtractionError("Historical custody source is not valid typed evidence") from exc
            if document.document_type is DocumentType.BROKERAGE_STATEMENT:
                if (
                    result.source_type is not StatementSourceType.BROKERAGE
                    or result.evidence_type is not StatementEvidenceType.TRANSACTION_LEDGER
                    or bool(result.positions)
                ):
                    raise ExtractionError("Historical custody is a brokerage source, not a bank account")
            elif (
                result.source_type is not StatementSourceType.BANK
                or result.evidence_type is not StatementEvidenceType.TRANSACTION_LEDGER
            ):
                raise ExtractionError("Historical custody identity contradicts its immutable source")
            if (
                result.content_digest != source.content_digest
                or result.source_content_digest != document.file_hash
                or (result.institution, result.account_last4, result.statement_currency)
                != (institution, account_last4, currency)
            ):
                raise ExtractionError("Historical custody identity contradicts its immutable source")
        if statement.account_id is None:
            continue
        try:
            account = await validate_custody_account(
                db, user_id=user_id, account_id=statement.account_id, currency=currency
            )
        except ExtractionError as exc:
            raise ExtractionError(f"Historical custody account needs review: {exc}") from exc
        accounts.add(account.id)
    return accounts


async def resolve_bank_custody(
    db: AsyncSession,
    *,
    user_id: UUID,
    institution: str,
    account_last4: str,
    currency: str,
    account_id: UUID | None = None,
    create_if_missing: bool = True,
    account_type: AccountType = AccountType.ASSET,
    account_that_goes_on: Callable[[], Awaitable[UUID | None]] | None = None,
) -> BankCustodyAllocation:
    """The account that the number names, bound to it.

    ``account_that_goes_on`` finds the account of earlier files without a number that this statement goes on with. A
    second account would show the balance twice.
    """
    currency = normalize_currency_code(currency)
    if not institution or not account_last4 or not currency:
        raise ExtractionError("Bank custody requires exact institution, account suffix, and currency")
    await _lock_custody_identity(
        db, user_id=user_id, institution=institution, account_last4=account_last4, currency=currency
    )
    explicit = (
        await validate_custody_account(db, user_id=user_id, account_id=account_id, currency=currency)
        if account_id
        else None
    )
    binding = await db.scalar(
        select(BankCustodyBinding).where(
            BankCustodyBinding.user_id == user_id,
            BankCustodyBinding.institution == institution,
            BankCustodyBinding.account_last4 == account_last4,
            BankCustodyBinding.currency == currency,
        )
    )
    if binding is not None:
        bound_account = await validate_custody_account(
            db, user_id=user_id, account_id=binding.account_id, currency=currency
        )
        if explicit is not None and explicit.id != bound_account.id:
            raise ExtractionError("Explicit custody account contradicts the existing source binding")
        return BankCustodyAllocation(bound_account, binding, False, False)
    history = await _historical_account_ids(
        db,
        user_id=user_id,
        institution=institution,
        account_last4=account_last4,
        currency=currency,
        allow_unproven=explicit is not None,
    )
    if len(history) > 1:
        raise ExtractionError("Ambiguous historical custody accounts require explicit correction review")
    if explicit is not None and history and explicit.id not in history:
        raise ExtractionError("Explicit custody account contradicts historical source custody")
    account = explicit
    if account is None and history:
        account = await validate_custody_account(db, user_id=user_id, account_id=next(iter(history)), currency=currency)
    created = False
    if account is None:
        if not create_if_missing:
            raise CustodyBindingNotEstablishedError(
                "Account mapping required before posting. No established custody matches the source identity."
            )
        names = custody_account_names(institution, account_last4)
        # An account that a statement path created for this identity and no binding claims yet. An account that
        # a user typed is taken only when the user selects it.
        account = await account_service.find_named_account(
            db,
            user_id=user_id,
            names=names,
            account_type=account_type,
            currency=currency,
            nature=custody_account_nature(account_type),
            only_codes=_CUSTODY_ACCOUNT_CODES,
            exclude_account_ids=select(BankCustodyBinding.account_id).where(BankCustodyBinding.user_id == user_id),
        )
        if account is None and account_that_goes_on is not None and (unnumbered := await account_that_goes_on()):
            account = await validate_custody_account(db, user_id=user_id, account_id=unnumbered, currency=currency)
        if account is None:
            created = True
            # In the caller's transaction: a rolled back source leaves no account behind.
            account = await account_service.create_account(
                db,
                user_id,
                AccountCreate(
                    name=names[0],
                    type=account_type,
                    currency=currency,
                    code=_custody_account_code(account_type),
                ),
                nature=custody_account_nature(account_type),
                guessed=True,
            )
    binding = BankCustodyBinding(
        user_id=user_id, institution=institution, account_last4=account_last4, currency=currency, account_id=account.id
    )
    db.add(binding)
    await db.flush()
    await account_service.suggest_nature_of_bound_account(db, account.id)
    return BankCustodyAllocation(account, binding, created, True)


async def release_rejected_custody(db: AsyncSession, allocation: BankCustodyAllocation) -> None:
    """Release only this parse's unused allocation, under its transaction key lock."""
    if not allocation.binding_created:
        return
    used_source = await db.scalar(
        select(StatementSummary.id)
        .where(
            StatementSummary.account_id == allocation.account.id,
            StatementSummary.status != BankStatementStatus.REJECTED,
        )
        .limit(1)
    )
    used_journal = await account_service.account_has_journal_lines(db, allocation.account.id)
    if used_source is not None or used_journal:
        return
    await db.delete(allocation.binding)
    await db.flush()
    if allocation.account_created:
        await account_service.delete_account_by_id(db, allocation.account.id)


async def find_bound_bank_custody_account(
    db: AsyncSession,
    *,
    user_id: UUID,
    institution: str,
    account_last4: str,
    currency: str,
) -> AccountLike | None:
    """Return an existing bound custody account without mutating bindings or creating accounts."""
    binding = await db.scalar(
        select(BankCustodyBinding).where(
            BankCustodyBinding.user_id == user_id,
            BankCustodyBinding.institution == institution,
            BankCustodyBinding.account_last4 == account_last4,
            BankCustodyBinding.currency == currency,
        )
    )
    if binding is None:
        return None
    try:
        return await validate_custody_account(db, user_id=user_id, account_id=binding.account_id, currency=currency)
    except ExtractionError:
        return None


async def resolve_bank_custody_account(
    db: AsyncSession,
    *,
    user_id: UUID,
    institution: str,
    account_last4: str,
    currency: str,
    account_id: UUID | None = None,
    create_if_missing: bool = True,
    account_type: AccountType = AccountType.ASSET,
) -> AccountLike:
    """Public custody boundary for explicit creation, selection, and mapped posting."""
    try:
        allocation = await resolve_bank_custody(
            db,
            user_id=user_id,
            institution=institution,
            account_last4=account_last4,
            currency=currency,
            account_id=account_id,
            create_if_missing=create_if_missing,
            account_type=account_type,
        )
    except ExtractionError as exc:
        raise ValidationFailedError(str(exc)) from exc
    return allocation.account


async def extraction_account_deletion_blocker(db: AsyncSession, account_id: UUID) -> str | None:
    """Return a conflict reason when custody bindings or reviewed statement envelopes reference account_id."""
    binding_exists = (
        await db.execute(select(BankCustodyBinding.id).where(BankCustodyBinding.account_id == account_id).limit(1))
    ).scalar_one_or_none()
    if binding_exists is not None:
        return "Cannot delete account bound to bank custody records. Archive it instead."
    envelope_exists = (
        await db.execute(
            select(ReviewedStatementEnvelope.id).where(ReviewedStatementEnvelope.account_id == account_id).limit(1)
        )
    ).scalar_one_or_none()
    if envelope_exists is not None:
        return "Cannot delete account referenced by reviewed statement envelopes. Archive it instead."
    return None
