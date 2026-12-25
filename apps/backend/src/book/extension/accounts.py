"""Give every file its own account, as ``base/accounts`` works it out from all of them."""

from __future__ import annotations

import re
from collections import Counter
from itertools import count
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.book.base.accounts import File, OwnAccount, own_accounts
from src.extraction import (
    BankStatementStatus,
    StatementFile,
    assign_statement_account,
    get_or_create_custody_account,
    read_statement_files,
)
from src.ledger import NON_CASH_ASSET_CODES, AccountType, AccountView, list_user_accounts


def _names(account: AccountView, bank: str) -> bool:
    return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(bank)}(?![A-Za-z0-9])", account.name, re.IGNORECASE))


async def settle_accounts(db: AsyncSession, user_id: UUID, asking: UUID | None = None) -> None:
    """Say which own account each file is of, for the files in the books and the one that is ``asking`` to get in.

    A file that prints its number, or whose account a person chose, keeps it. A file that may be of more than one
    account keeps the one that it has, if any. An account that a person made for the bank and that has no file yet is
    taken before a new one is made.
    """
    files = {of.statement.id: of for of in await read_statement_files(db, user_id)}
    # An account that holds securities never takes a file: its cash would be valued as a holding.
    accounts = {
        account.id: account
        for account in await list_user_accounts(db, user_id)
        if account.is_active and (account.code or "").strip().upper() not in NON_CASH_ASSET_CODES
    }

    def known(of: StatementFile) -> UUID | None:
        stated = of.statement.account_last4 or of.statement.account_by_person
        return of.statement.account_id if stated and of.statement.account_id in accounts else None

    def file_of(of: StatementFile) -> File:
        account = known(of)
        kind = accounts[account].type if account else of.account_type
        bank = (of.statement.institution or "").strip()
        return File(of.statement.id, (bank.casefold(), of.statement.currency, kind), account, of.listing)

    allotment = own_accounts(map(file_of, files.values()))
    taken = {of.account for of in allotment.accounts if of.account}

    async def account_for(group: OwnAccount) -> UUID | None:
        """The account that most files of the group are in, else one that waits for its first file, else a new one."""
        of = files[group.files[0].id].statement
        kind: AccountType = group.files[0].kind[2]
        held = Counter(files[file.id].statement.account_id for file in group.files)
        for account_id, _ in sorted(held.items(), key=lambda item: (-item[1], str(item[0]))):
            if account_id in accounts and account_id not in taken:
                return account_id
        with_files = {of.statement.account_id for of in files.values()}
        waiting = [
            account.id
            for account in accounts.values()
            if account.id not in with_files | taken
            and account.type is kind
            and account.currency == of.currency
            and _names(account, of.institution)
        ]
        if waiting:
            return waiting[0] if len(waiting) == 1 else None
        used = {account.name for account in accounts.values() if account.id in with_files | taken}
        names = (of.institution if number == 1 else f"{of.institution} {number}" for number in count(1))
        made = await get_or_create_custody_account(
            db,
            user_id=user_id,
            institution=next(name for name in names if name not in used),
            account_last4=None,
            currency=of.currency,
            account_type=kind,
            description="The account of files that print no account number",
        )
        return made.id

    for group in allotment.accounts:
        members = [files[file.id].statement for file in group.files]
        members = [of for of in members if of.status is BankStatementStatus.APPROVED or of.id == asking]
        if not members:
            continue
        if group.account is None:
            group.account = await account_for(group)
        if group.account is None:
            continue
        taken.add(group.account)
        for statement in members:
            if statement.account_id != group.account:
                await assign_statement_account(db, statement, group.account, by_person=False)
