"""Which own account a statement is of: the one that its number names, else the one whose history it goes on with."""

from __future__ import annotations

async def create_statement_account_from_confirmation(
    db: AsyncSession, statement: StatementSummary, user_id: UUID
) -> AccountLike:
    """Resolve or auto-create the statement custody/asset account upon user confirmation."""
    document = await resolve_uploaded_document(db, statement, user_id)
    source_filename = document.original_filename if document else statement.file_hash
    custody_account_type = await custody_account_type_of(db, statement, filename=source_filename)
    existing_account = (
        await get_owned_account_or_none(db, user_id=user_id, account_id=statement.account_id)
        if statement.account_id
        else None
    )
    if statement.account_id and existing_account is None:
        raise ValidationFailedError("Statement account mapping is invalid. Confirm the target account before posting.")
    is_securities_account = _is_non_cash_securities_account(existing_account)
    non_securities_account_id = None if is_securities_account else statement.account_id

    if statement.institution and statement.account_last4 and statement.currency:
        if is_securities_account:
            bound_cash = await find_bound_bank_custody_account(
                db,
                user_id=user_id,
                institution=statement.institution,
                account_last4=statement.account_last4,
                currency=statement.currency,
            )
            if bound_cash is not None and not _is_non_cash_securities_account(bound_cash):
                statement.account_id = bound_cash.id
                await db.flush()
                return bound_cash
        else:
            source = await get_current_statement_extraction_result(
                db, user_id=user_id, statement_id=statement.id, statement=statement
            )
            if is_bank_custody_source(source, document):
                resolved = await resolve_bank_custody_account(
                    db,
                    user_id=user_id,
                    institution=statement.institution,
                    account_last4=statement.account_last4,
                    currency=statement.currency,
                    account_id=non_securities_account_id,
                    account_type=custody_account_type,
                )
                statement.account_id = resolved.id
                await db.flush()
                return resolved
    if existing_account is not None and not is_securities_account:
        return existing_account

    currency = (statement.currency or "").strip().upper()
    if not currency:
        raise ValidationFailedError(
            "Statement currency required before creating an account. Confirm the source currency first.",
            error_id="missing_statement_currency",
        )
    institution = (statement.institution or "").strip()
    if not institution:
        # The creation of an account commits at once. No account gets an invented name (#3167).
        raise ValidationFailedError(
            "Statement institution required before creating an account. Confirm the institution of the statement first.",
            error_id="custody_account_required",
        )
    if is_securities_account and not statement.account_last4:
        institution = f"{institution} Cash"
    elif not statement.account_last4:
        found, institution = await _account_without_a_number(db, statement, user_id, institution, custody_account_type)
        if found is not None:
            statement.account_id = found.id
            await db.flush()
            return found

    created = await get_or_create_custody_account(
        db,
        user_id=user_id,
        institution=institution,
        account_last4=statement.account_last4,
        currency=currency,
        account_type=custody_account_type,
        description=f"Created from confirmed statement import {source_filename}",
    )
    statement.account_id = created.id
    await db.flush()
    return created


async def _account_without_a_number(
    db: AsyncSession, statement: StatementSummary, user_id: UUID, institution: str, account_type: AccountType
) -> tuple[AccountLike | None, str]:
    """The account that the statement is of, or the name for a new account of the institution.

    Its history says which one it is. Without one, it is the account that a person made for this institution and that
    has no statement yet.
    """
    accounts = {
        account.id: account
        for account in await list_user_accounts(db, user_id, account_types=(account_type,))
        if account.is_active and not _is_non_cash_securities_account(account)
    }
    of_history = await account_it_goes_on_with(db, statement, accounts.keys())
    with_statements = await account_ids_with_statements(db, user_id, accounts)
    names_the_institution = re.compile(rf"(?<![A-Za-z0-9]){re.escape(institution)}(?![A-Za-z0-9])", re.IGNORECASE)
    ready = [
        account
        for account_id, account in accounts.items()
        if account_id not in with_statements
        and account.currency.upper() == (statement.currency or "").strip().upper()
        and names_the_institution.search(account.name)
    ]
    if of_history in (None, AnotherAccount.NEW) and len(ready) == 1:
        return ready[0], institution
    if of_history is AnotherAccount.NOT_KNOWN or (of_history in (None, AnotherAccount.NEW) and ready):
        raise ValidationFailedError(
            f"The file does not state its account number, and it may be of more than one of your {institution} "
            "accounts. Choose the account before posting.",
            error_id="custody_account_required",
        )
    if of_history is AnotherAccount.NEW:
        taken = {accounts[account_id].name for account_id in with_statements}
        names = (institution if number == 1 else f"{institution} {number}" for number in count(1))
        return None, next(name for name in names if name not in taken)
    return (accounts[of_history] if of_history is not None else None), institution
