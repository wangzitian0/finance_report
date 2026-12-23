"""The baseline of the test board must send the statement context that production builds (#3508)."""

from pathlib import Path

import pytest

from common.testing import classification_report as report_tool
from src.extraction.base.source_vocabulary import BankStatementStatus
from src.extraction.extension.statement_classification_run import _build_statement_context
from src.extraction.orm.bank_custody_binding import BankCustodyBinding
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import AccountType
from src.ledger.orm.account import Account

ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize("key", ["sg", "hk", "cn"])
async def test_the_baseline_context_is_the_context_of_a_classify_run(db, test_user, key: str) -> None:
    """Seed the synthetic accounts, then let the code of production read them."""
    labelled = report_tool.load_labelled_set(ROOT / report_tool.LABELLED_SET)
    [wanted] = [statement for statement in labelled.statements if statement.key == key]
    accounts = {}
    for own in labelled.own_accounts:
        account = Account(user_id=test_user.id, name=own.name, type=AccountType(own.type), currency=own.currency)
        db.add(account)
        await db.flush()
        accounts[own.name] = account
        if own.institution:
            db.add(
                BankCustodyBinding(
                    user_id=test_user.id,
                    institution=own.institution,
                    account_last4=own.last4,
                    currency=own.currency,
                    account_id=account.id,
                )
            )
    statement = StatementSummary(
        user_id=test_user.id,
        file_hash=f"{key:0>64}",
        institution=wanted.institution,
        currency=wanted.currency,
        account_last4=wanted.account_last4,
        period_start=wanted.period_start,
        period_end=wanted.period_end,
        account_id=accounts[wanted.custody_account].id,
        status=BankStatementStatus.PARSED,
    )
    db.add(statement)
    await db.flush()

    built = await _build_statement_context(db, statement, test_user.id)

    assert built == report_tool.statement_context(labelled, key)
