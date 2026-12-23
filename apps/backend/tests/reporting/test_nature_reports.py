"""Reports read the account nature and the one reporting standard of the user (#3508, upper layer).

Every expected number in this module is worked out by hand from the ledger that the test posts.
"""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.extraction.orm.layer2 import AssetType, AtomicPosition
from src.extraction import BankStatementStatus
from src.extraction.orm.bank_custody_binding import BankCustodyBinding
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import (
    AccountNature,
    AccountType,
    Direction,
    post_journal_entry,
    submit_manual_journal_entry,
    submit_system_journal_entry,
)
from src.portfolio.orm.portfolio import CostBasisMethod, ManagedPosition, PositionStatus
from src.pricing import ManualValuationComponentType, ManualValuationLiquidityClass
from src.pricing.orm.market_data import StockPrice
from src.reconciliation import CATEGORY_TABLE, TransactionCategory
from src.reporting import PersonalReportingFrameworkId, generate_cash_flow
from src.reporting.base import package_decision
from src.reporting.extension import package_document
from tests.reporting._report_fixtures import post_lines, seed_accounts, seed_valuations

US = "personal_us_gaap_like"
HK = "personal_hkfrs_like"
#: Restricted holdings are in scope, so the property valuations are on the balance sheet.
PERIOD = {
    "start_date": "2026-03-01",
    "end_date": "2026-03-31",
    "as_of_date": "2026-03-31",
    "currency": "SGD",
    "include_restricted": "true",
}
CASH_PERIOD = {"start_date": "2026-03-01", "end_date": "2026-03-31", "currency": "SGD"}
STANDARD_URL = "/users/me/settings/reporting-standard"


def _nature(nature: AccountNature) -> dict[str, Any]:
    return {"nature": nature}


async def _pay(db: AsyncSession, user_id, day: int, memo: str, debit, credit, amount: str) -> None:
    await post_lines(
        db,
        user_id,
        date(2026, 3, day),
        memo,
        [(debit, Direction.DEBIT, amount), (credit, Direction.CREDIT, amount)],
    )


async def _seed_classified_ledger(db: AsyncSession, user_id) -> None:
    """One month in SGD. Every account has a confirmed nature.

    Cash: +100000 capital +50000 mortgage -60000 flat -10000 shares +5000 salary +70 interest +300 dividend
    -450 interest paid +200 FX gain -80 FX loss -120 dining -25 broker fee -1000 principal = 83895.
    """
    (
        bank,
        shares,
        flat,
        mortgage,
        capital,
        salary,
        interest,
        dividends,
        fx_gain,
        interest_paid,
        fx_loss,
        dining,
        fee,
    ) = await seed_accounts(
        db,
        user_id,
        ("DBS", AccountType.ASSET, "SGD", _nature(AccountNature.CASH)),
        ("Shares", AccountType.ASSET, "SGD", _nature(AccountNature.LISTED_SECURITY)),
        ("Rented flat", AccountType.ASSET, "SGD", _nature(AccountNature.INVESTMENT_PROPERTY)),
        ("Home loan", AccountType.LIABILITY, "SGD", _nature(AccountNature.MORTGAGE)),
        ("Capital", AccountType.EQUITY, "SGD", _nature(AccountNature.OWNER_EQUITY)),
        ("Salary", AccountType.INCOME, "SGD", _nature(AccountNature.OPERATING_INCOME)),
        ("Deposit interest", AccountType.INCOME, "SGD", _nature(AccountNature.INTEREST_INCOME)),
        ("Dividends", AccountType.INCOME, "SGD", _nature(AccountNature.DIVIDEND_INCOME)),
        ("Exchange gain", AccountType.INCOME, "SGD", _nature(AccountNature.FX_GAIN)),
        ("Loan interest", AccountType.EXPENSE, "SGD", _nature(AccountNature.INTEREST_EXPENSE)),
        ("Exchange loss", AccountType.EXPENSE, "SGD", _nature(AccountNature.FX_LOSS)),
        ("Dining", AccountType.EXPENSE, "SGD", _nature(AccountNature.OPERATING_EXPENSE)),
        ("Broker fee", AccountType.EXPENSE, "SGD", _nature(AccountNature.INVESTMENT_FEE)),
    )
    await _pay(db, user_id, 1, "Capital in", bank, capital, "100000.00")
    await _pay(db, user_id, 2, "Mortgage drawdown", bank, mortgage, "50000.00")
    await _pay(db, user_id, 3, "Flat bought", flat, bank, "60000.00")
    await _pay(db, user_id, 4, "Shares bought", shares, bank, "10000.00")
    await _pay(db, user_id, 5, "Salary", bank, salary, "5000.00")
    await _pay(db, user_id, 6, "Interest received", bank, interest, "70.00")
    await _pay(db, user_id, 7, "Dividend received", bank, dividends, "300.00")
    await _pay(db, user_id, 8, "Interest paid", interest_paid, bank, "450.00")
    await _pay(db, user_id, 9, "Realized FX gain", bank, fx_gain, "200.00")
    await _pay(db, user_id, 10, "Realized FX loss", fx_loss, bank, "80.00")
    await _pay(db, user_id, 11, "Dinner", dining, bank, "120.00")
    await _pay(db, user_id, 12, "Broker fee", fee, bank, "25.00")
    await _pay(db, user_id, 13, "Principal", mortgage, bank, "1000.00")
    await seed_valuations(
        db,
        user_id,
        (
            ManualValuationComponentType.PROPERTY_VALUE,
            ManualValuationLiquidityClass.ILLIQUID,
            "500000.00",
            "SGD",
            date(2026, 3, 31),
            "Second flat",
            {"notes": "holding_intent: investment"},
        ),
        (
            ManualValuationComponentType.PROPERTY_VALUE,
            ManualValuationLiquidityClass.ILLIQUID,
            "800000.00",
            "SGD",
            date(2026, 3, 31),
            "Home",
        ),
    )
    await db.commit()


def _amounts(section: dict[str, Any], key: str) -> dict[str, str]:
    return {line["line_id"]: line["amount"] for line in section[key] if Decimal(line["amount"])}


async def _package(client, **params: str) -> dict[str, Any]:
    response = await client.get("/reports/package", params={**PERIOD, **params})
    assert response.status_code == 200, response.text
    return response.json()


async def _choose(client, standard: str) -> None:
    response = await client.put(STANDARD_URL, json={"reporting_standard": standard})
    assert response.status_code == 200, response.text
    assert response.json() == {"reporting_standard": standard}


async def test_reporting_standard_is_one_user_setting(client) -> None:
    assert (await client.get(STANDARD_URL)).json() == {"reporting_standard": US}
    await _choose(client, HK)
    assert (await client.get(STANDARD_URL)).json() == {"reporting_standard": HK}
    refused = await client.put(STANDARD_URL, json={"reporting_standard": "ifrs"})
    assert refused.status_code == 422
    assert (await client.get(STANDARD_URL)).json() == {"reporting_standard": HK}


@pytest.mark.parametrize(
    ("standard", "activities", "assets", "cash_items"),
    [
        (
            US,
            {
                "operating_activities": "4920.00",
                "investing_activities": "-70025.00",
                "financing_activities": "149000.00",
            },
            {
                "assets.cash_and_cash_equivalents": "83895.00",
                "assets.marketable_securities": "10000.00",
                "assets.manual_private_assets": "1360000.00",
            },
            {"Deposit interest": "Operating", "Dividends": "Operating", "Loan interest": "Operating"},
        ),
        (
            HK,
            {
                "operating_activities": "5000.00",
                "investing_activities": "-69655.00",
                "financing_activities": "148550.00",
            },
            {
                "assets.cash_and_cash_equivalents": "83895.00",
                "assets.financial_assets_at_fair_value": "10000.00",
                "assets.manual_private_assets": "800000.00",
                "assets.investment_property": "560000.00",
            },
            {"Deposit interest": "Investing", "Dividends": "Investing", "Loan interest": "Financing"},
        ),
    ],
)
async def test_one_ledger_renders_under_both_standards(
    client,
    db: AsyncSession,
    test_user,
    standard: str,
    activities: dict[str, str],
    assets: dict[str, str],
    cash_items: dict[str, str],
) -> None:
    await _seed_classified_ledger(db, test_user.id)
    await _choose(client, standard)

    package = await _package(client)
    sections = package["sections"]

    assert package["context"]["framework_id"] == standard
    cash_flow = sections["cash_flow"]
    assert {key: cash_flow["summary"][key] for key in activities} == activities
    assert (cash_flow["summary"]["net_cash_flow"], cash_flow["summary"]["ending_cash"]) == ("83895.00", "83895.00")
    by_name = {
        line["subcategory"]: line["category"]
        for activity in ("operating", "investing", "financing")
        for line in cash_flow[activity]
    }
    assert {name: by_name[name] for name in cash_items} == cash_items

    balance_sheet = sections["balance_sheet"]
    assert _amounts(balance_sheet, "assets") == assets
    assert _amounts(balance_sheet, "liabilities") == {"liabilities.financial_liabilities": "49000.00"}
    assert _amounts(balance_sheet, "equity") == {"equity.owner_equity": "100000.00"}
    assert (balance_sheet["total_assets"], balance_sheet["equation_delta"]) == ("1453895.00", "0.00")

    income = sections["income_statement"]
    assert _amounts(income, "income") == {
        "income.other": "5000.00",
        "income.dividends_and_interest": "370.00",
        "income.fx_gain_loss": "120.00",  # 200 gain - 80 loss
    }
    assert _amounts(income, "expenses") == {
        "expenses.other": "570.00",  # 450 interest + 120 dinner
        "expenses.investment_fees": "25.00",
    }
    assert (income["total_income"], income["total_expenses"], income["net_income"]) == (
        "5490.00",
        "595.00",
        "4895.00",
    )
    codes = {blocker["code"] for blocker in package["readiness"]["blockers"]}
    assert "account_nature_unclassified" not in codes
    assert "holding-asset-type-unknown" not in {note["note_id"] for note in sections["notes"]["notes"]}

    preview = (await client.get("/reports/cash-flow", params=CASH_PERIOD)).json()
    assert {key: preview["summary"][key] for key in activities} == activities
    dividend_line = next(
        line
        for activity in ("operating", "investing", "financing")
        for line in preview[activity]
        if line["subcategory"] == "Dividends"
    )
    assert dividend_line["category"] == cash_items["Dividends"]
    events = await client.get(
        "/reports/cash-flow/line-events", params={**CASH_PERIOD, "line_id": dividend_line["line_id"]}
    )
    assert (events.status_code, [e["activity"] for e in events.json()["events"]]) == (200, [cash_items["Dividends"]])


@pytest.mark.parametrize(("standard", "operating", "financing"), [(US, "-750.00", "0.00"), (HK, "-300.00", "-450.00")])
async def test_interest_paid_and_income_tax_of_the_category_table_are_placed_by_their_nature(
    client, db: AsyncSession, test_user, standard: str, operating: str, financing: str
) -> None:
    """Both categories are other expenses. The cash of interest paid follows the standard, income tax does not."""
    definitions = {definition.category: definition for definition in CATEGORY_TABLE}
    interest, tax = (
        definitions[category] for category in (TransactionCategory.INTEREST_EXPENSE, TransactionCategory.INCOME_TAX)
    )
    bank, interest_account, tax_account = await seed_accounts(
        db,
        test_user.id,
        ("DBS", AccountType.ASSET, "SGD", _nature(AccountNature.CASH)),
        (interest.account_name, AccountType.EXPENSE, "SGD", _nature(interest.counterpart_nature)),
        (tax.account_name, AccountType.EXPENSE, "SGD", _nature(tax.counterpart_nature)),
    )
    await _pay(db, test_user.id, 5, "Loan interest", interest_account, bank, "450.00")
    await _pay(db, test_user.id, 6, "Income tax", tax_account, bank, "300.00")
    await db.commit()
    await _choose(client, standard)

    sections = (await _package(client))["sections"]

    assert _amounts(sections["income_statement"], "expenses") == {"expenses.other": "750.00"}
    summary = sections["cash_flow"]["summary"]
    assert (summary["operating_activities"], summary["financing_activities"]) == (operating, financing)


async def test_an_explicit_framework_id_wins_over_the_setting(client, db: AsyncSession, test_user) -> None:
    await _seed_classified_ledger(db, test_user.id)
    await _choose(client, HK)

    package = await _package(client, framework_id=US)

    assert package["context"]["framework_id"] == US
    assert package["sections"]["cash_flow"]["summary"]["operating_activities"] == "4920.00"


async def test_unclassified_accounts_block_readiness_and_never_fail(client, db: AsyncSession, test_user) -> None:
    bank, gift, box, odds = await seed_accounts(
        db,
        test_user.id,
        ("Old bank", AccountType.ASSET),
        ("Family gift", AccountType.EQUITY),
        ("Mystery box", AccountType.ASSET),
        ("Odds and ends", AccountType.EXPENSE),
    )
    await _pay(db, test_user.id, 1, "Gift", bank, gift, "1000.00")
    await _pay(db, test_user.id, 2, "Box", box, bank, "300.00")
    await _pay(db, test_user.id, 3, "Odds", odds, bank, "40.00")
    await db.commit()

    package = await _package(client)

    blocker = next(b for b in package["readiness"]["blockers"] if b["code"] == "account_nature_unclassified")
    assert (blocker["count"], blocker["action_href"]) == (3, "/settings?tab=accounts")
    assert all(name in blocker["reason"] for name in ("Mystery box", "Odds and ends", "Old bank"))
    # Owner capital is all a person can make of an equity account, so its missing nature moves nothing.
    assert "Family gift" not in blocker["reason"]
    assert package["readiness"]["state"] == "blocked"
    # Equity without a nature is owner equity, not the FX translation adjustment.
    assert _amounts(package["sections"]["balance_sheet"], "equity") == {"equity.owner_equity": "1000.00"}

    cash_flow = package["sections"]["cash_flow"]
    # The package takes no account for cash by its name. It says which accounts are open.
    assert cash_flow["summary"]["ending_cash"] == "0.00"
    assert cash_flow["proof_state"] == "unproven"
    assert cash_flow["unconfirmed_cash_accounts"] == ["Mystery box", "Old bank"]

    # The cash-flow statement of a user without any statement keeps the name rule, unproven: "Old bank" is cash.
    # The gift is financing (owner capital is all a person can make of equity), the expense is operating, and the
    # box states nothing.
    preview = (await client.get("/reports/cash-flow", params=CASH_PERIOD)).json()
    assert preview["summary"]["ending_cash"] == "660.00"
    assert preview["summary"]["financing_activities"] == "1000.00"
    assert preview["summary"]["operating_activities"] == "-40.00"
    assert preview["cash_bridge"]["unclassified_cash"] == "-300.00"
    assert preview["proof_state"] == "unproven"
    assert preview["unconfirmed_cash_accounts"] == ["Mystery box", "Old bank"]

    bank.nature = AccountNature.CASH
    await db.commit()
    confirmed = (await _package(client))["sections"]["cash_flow"]
    assert (confirmed["summary"]["ending_cash"], confirmed["unconfirmed_cash_accounts"]) == ("660.00", ["Mystery box"])


async def test_a_confirmed_nature_decides_which_accounts_are_cash(db: AsyncSession, test_user) -> None:
    wallet, owed, old_bank, salary = await seed_accounts(
        db,
        test_user.id,
        ("Wallet", AccountType.ASSET, "SGD", _nature(AccountNature.CASH)),
        ("Cash back receivable", AccountType.ASSET, "SGD", _nature(AccountNature.RECEIVABLE)),
        ("Old bank", AccountType.ASSET),
        ("Salary", AccountType.INCOME, "SGD", _nature(AccountNature.OPERATING_INCOME)),
    )
    await _pay(db, test_user.id, 1, "Salary to wallet", wallet, salary, "100.00")
    await _pay(db, test_user.id, 2, "Salary to old bank", old_bank, salary, "10.00")
    await _pay(db, test_user.id, 3, "Cash back earned", owed, salary, "7.00")
    await db.commit()
    period = {"start_date": date(2026, 3, 1), "end_date": date(2026, 3, 31), "currency": "SGD"}

    report = await generate_cash_flow(db, test_user.id, **period)

    assert report["summary"]["ending_cash"] == Decimal("110.00")  # the receivable is not cash despite its name
    assert report["unconfirmed_cash_accounts"] == ["Old bank"]
    assert "cash_identity_compatibility_fallback" in report["proof_reasons"]

    old_bank.nature = AccountNature.CASH
    await db.commit()
    confirmed = await generate_cash_flow(db, test_user.id, **period)

    assert confirmed["summary"]["ending_cash"] == Decimal("110.00")
    assert confirmed.get("unconfirmed_cash_accounts", []) == []
    assert "cash_identity_compatibility_fallback" not in confirmed["proof_reasons"]


@pytest.mark.parametrize(
    ("standard", "securities"),
    [
        (PersonalReportingFrameworkId.US_GAAP_LIKE, "assets.marketable_securities"),
        (PersonalReportingFrameworkId.HKFRS_LIKE, "assets.financial_assets_at_fair_value"),
    ],
)
async def test_holdings_go_to_the_line_of_their_asset_type(
    client, db: AsyncSession, test_user, standard: PersonalReportingFrameworkId, securities: str
) -> None:
    """A fund, a share and a trade-only holding in one brokerage account of 1000 SGD."""
    (broker, capital) = await seed_accounts(
        db,
        test_user.id,
        ("Broker", AccountType.ASSET, "SGD", _nature(AccountNature.CASH)),
        ("Capital", AccountType.EQUITY, "SGD", _nature(AccountNature.OWNER_EQUITY)),
    )
    await _pay(db, test_user.id, 1, "Capital in", broker, capital, "1000.00")
    holdings = (("FUND1", AssetType.MUTUAL_FUND, "300", "33"), ("SHARE1", AssetType.STOCK, "400", "44"),
                ("TRADE1", None, "100", "11"))  # fmt: skip
    for identifier, asset_type, cost, price in holdings:
        db.add(
            ManagedPosition(
                user_id=test_user.id,
                account_id=broker.id,
                asset_identifier=identifier,
                quantity=Decimal("10"),
                cost_basis=Decimal(cost),
                currency="SGD",
                acquisition_date=date(2026, 3, 1),
                status=PositionStatus.ACTIVE,
                cost_basis_method=CostBasisMethod.FIFO,
            )
        )
        db.add(
            StockPrice(
                symbol=identifier, price=Decimal(price), currency="SGD", price_date=date(2026, 3, 31), source="test"
            )
        )
        if asset_type is not None:
            db.add(
                AtomicPosition(
                    user_id=test_user.id,
                    snapshot_date=date(2026, 3, 31),
                    asset_identifier=identifier,
                    broker=broker.name,
                    quantity=Decimal("10"),
                    market_value=Decimal(price) * 10,
                    currency="SGD",
                    asset_type=asset_type,
                    dedup_hash=f"nature-{uuid4().hex}",
                    source_documents={},
                )
            )
    await db.commit()

    package = await _package(client, framework_id=standard.value)

    # Market values 330 + 440 + 110; cash left after the recorded cost 1000 - 800.
    assert _amounts(package["sections"]["balance_sheet"], "assets") == {
        "assets.cash_and_cash_equivalents": "200.00",
        "assets.investments.funds": "330.00",
        securities: "550.00",
    }
    # A holding of unknown type keeps the package from being trusted, and the note says where it sits.
    [blocker] = [b for b in package["readiness"]["blockers"] if b["code"] == "position_asset_type_missing"]
    assert blocker["count"] == 1 and "TRADE1" in blocker["reason"] and "FUND1" not in blocker["reason"]
    note = next(n for n in package["sections"]["notes"]["notes"] if n["note_id"] == "holding-asset-type-unknown")
    assert "TRADE1" in note["disclosure"] and "FUND1" not in note["disclosure"]


async def test_a_package_frozen_under_the_earlier_decision_policy_still_reads(
    client, db: AsyncSession, test_user, monkeypatch
) -> None:
    """The decision policy version moved with the line rules. A document frozen before stays as it was recorded."""
    (bank, capital) = await seed_accounts(
        db,
        test_user.id,
        ("DBS", AccountType.ASSET, "SGD", _nature(AccountNature.CASH)),
        ("Capital", AccountType.EQUITY, "SGD", _nature(AccountNature.OWNER_EQUITY)),
    )
    await _pay(db, test_user.id, 1, "capital", bank, capital, "1000.00")
    await db.commit()

    body = {key: value for key, value in PERIOD.items() if key != "include_restricted"}
    with monkeypatch.context() as earlier:
        for module in (package_decision, package_document):
            earlier.setattr(module, "PACKAGE_DECISION_POLICY_VERSION", "2026-07-18")
        created = await client.post("/reports/package/snapshots", json=body)
        assert created.status_code == 200, created.text
    assert package_decision.PACKAGE_DECISION_POLICY_VERSION != "2026-07-18"

    read = await client.get(f"/reports/package/snapshots/{created.json()['id']}")
    assert read.status_code == 200, read.text
    assert read.json()["document"] == created.json()["document"]
    exported = await client.get(f"/reports/package/snapshots/{created.json()['id']}/exports?format=csv")
    assert exported.status_code == 200, exported.text


async def test_the_cash_flow_export_names_the_accounts_without_a_nature(client, db: AsyncSession, test_user) -> None:
    (old_bank, capital) = await seed_accounts(
        db,
        test_user.id,
        ("Old bank", AccountType.ASSET),
        ("Capital", AccountType.EQUITY, "SGD", _nature(AccountNature.OWNER_EQUITY)),
    )
    await _pay(db, test_user.id, 1, "capital", old_bank, capital, "1000.00")
    await db.commit()

    exported = await client.get("/reports/exports", params={"report_type": "cash-flow", **CASH_PERIOD})

    assert exported.status_code == 200, exported.text
    verification = next(line for line in exported.text.splitlines() if line.startswith("Verification,"))
    assert "accounts without a nature: Old bank" in verification


async def _post(db: AsyncSession, user_id, day: int, memo: str, debit, credit, amount: str, **stated: Any) -> UUID:
    """Post one anchored entry. ``category`` goes on the ``on`` line, ``source_type`` says who stated it."""
    lines = [
        {
            "account_id": account.id,
            "direction": direction,
            "amount": Decimal(amount),
            "currency": "SGD",
            "tags": {"economic_category": stated["category"]} if account is stated.get("on") else None,
        }
        for account, direction in ((debit, Direction.DEBIT), (credit, Direction.CREDIT))
    ]
    source_type = stated.get("source_type", JournalEntrySourceType.MANUAL)
    entry_date = date(2026, 3, 1) + timedelta(days=day - 1)
    # A typed entry goes through the draft that the journal form creates, then is posted.
    if source_type is JournalEntrySourceType.MANUAL:
        draft = await submit_manual_journal_entry(
            db,
            user_id=user_id,
            entry_date=entry_date,
            memo=memo,
            rationale=memo,
            lines_data=lines,
            base_currency="SGD",
        )
        return (await post_journal_entry(db, draft.id, user_id)).id
    return (
        await submit_system_journal_entry(
            db,
            user_id=user_id,
            entry_date=entry_date,
            memo=memo,
            lines_data=lines,
            base_currency="SGD",
            operation=f"nature-{memo}",
            source_type=source_type,
        )
    ).id


async def test_a_choice_a_person_made_on_a_line_wins_over_the_nature(db: AsyncSession, test_user) -> None:
    """The order is: what a person stated on the line, then the confirmed nature, then what a machine stated."""
    bank, owed_to_me, bill, tax = await seed_accounts(
        db,
        test_user.id,
        ("DBS", AccountType.ASSET, "SGD", _nature(AccountNature.CASH)),
        ("Owed to me", AccountType.ASSET, "SGD", _nature(AccountNature.RECEIVABLE)),
        ("Bills", AccountType.LIABILITY, "SGD", _nature(AccountNature.OTHER_LIABILITY)),
        ("Tax due", AccountType.LIABILITY, "SGD", _nature(AccountNature.TAX_PAYABLE)),
    )
    uid = test_user.id
    confirmed, parsed = JournalEntrySourceType.USER_CONFIRMED, JournalEntrySourceType.AUTO_PARSED
    principal: dict[str, Any] = {"category": "LOAN_PRINCIPAL", "on": tax}
    settled: dict[str, Any] = {"category": "SETTLEMENT"}
    entries = {
        "collected, type chosen": await _post(db, uid, 1, "a", bank, owed_to_me, "500.00", on=owed_to_me, **settled),
        "lent, no type": await _post(db, uid, 2, "b", owed_to_me, bank, "200.00"),
        "bill paid, type chosen": await _post(db, uid, 3, "c", bill, bank, "45.00", on=bill, **settled),
        "bill paid, no type": await _post(db, uid, 4, "d", bill, bank, "70.00"),
        "principal a person confirmed": await _post(
            db, uid, 5, "e", tax, bank, "30.00", source_type=confirmed, **principal
        ),
        "principal a machine read": await _post(db, uid, 6, "f", tax, bank, "20.00", source_type=parsed, **principal),
    }
    await db.commit()

    report = await generate_cash_flow(
        db, uid, start_date=date(2026, 3, 1), end_date=date(2026, 3, 31), currency="SGD", cash_account_ids={bank.id}
    )

    activities = {item["journal_entry_id"]: item["activity"] for item in report["event_lineage"]}
    assert {name: activities[entry_id] for name, entry_id in entries.items()} == {
        "collected, type chosen": "Operating",  # nature: Investing
        "lent, no type": "Investing",
        "bill paid, type chosen": "Operating",  # nature: Financing
        "bill paid, no type": "Financing",
        "principal a person confirmed": "Financing",  # nature: Operating
        "principal a machine read": "Operating",  # the nature wins over what a machine stated
    }


async def test_a_line_with_a_category_needs_no_nature_on_its_account(client, db: AsyncSession, test_user) -> None:
    """The category places the line and its cash, so only an account with a line without a category is named."""
    bank, borrowing, pay = await seed_accounts(
        db,
        test_user.id,
        ("DBS", AccountType.ASSET, "SGD", _nature(AccountNature.CASH)),
        ("Cost of borrowing", AccountType.EXPENSE),
        ("Day job", AccountType.INCOME),
    )
    uid = test_user.id
    # A line without a category before the period changes no amount of the period.
    await _post(db, uid, -20, "old borrowing", borrowing, bank, "10.00")
    await _post(db, uid, 5, "loan interest", borrowing, bank, "450.00", category="INTEREST_EXPENSE", on=borrowing)
    await _post(db, uid, 6, "salary", bank, pay, "5000.00", category="SALARY", on=pay)
    await db.commit()
    await _choose(client, HK)

    package = await _package(client)

    codes = [blocker["code"] for blocker in package["readiness"]["blockers"]]
    assert "account_nature_unclassified" not in codes
    assert _amounts(package["sections"]["income_statement"], "expenses") == {"expenses.other": "450.00"}
    summary = package["sections"]["cash_flow"]["summary"]
    # Interest paid is financing under the HK standard, although nobody classified its account.
    assert (summary["operating_activities"], summary["financing_activities"]) == ("5000.00", "-450.00")

    await _post(db, uid, 7, "a bonus nobody categorized", bank, pay, "100.00")
    await db.commit()
    blocker = next(
        b for b in (await _package(client))["readiness"]["blockers"] if b["code"] == "account_nature_unclassified"
    )
    assert blocker["count"] == 1
    assert "Day job" in blocker["reason"] and "Cost of borrowing" not in blocker["reason"]


@pytest.mark.parametrize("standard", [US, HK])
async def test_confirming_the_category_nature_of_an_account_moves_no_amount(
    client, db: AsyncSession, test_user, standard: str
) -> None:
    """The blocker leaves out categorized accounts, so their nature must change no amount, for every category."""
    profit_and_loss = {
        AccountNature.OPERATING_INCOME: AccountType.INCOME,
        AccountNature.INTEREST_INCOME: AccountType.INCOME,
        AccountNature.DIVIDEND_INCOME: AccountType.INCOME,
        AccountNature.INVESTMENT_GAIN: AccountType.INCOME,
        AccountNature.FX_GAIN: AccountType.INCOME,
        AccountNature.OPERATING_EXPENSE: AccountType.EXPENSE,
        AccountNature.INTEREST_EXPENSE: AccountType.EXPENSE,
        AccountNature.INVESTMENT_FEE: AccountType.EXPENSE,
        AccountNature.WITHHOLDING_TAX: AccountType.EXPENSE,
        AccountNature.INVESTMENT_LOSS: AccountType.EXPENSE,
        AccountNature.FX_LOSS: AccountType.EXPENSE,
    }
    categories = [row for row in CATEGORY_TABLE if row.counterpart_nature in profit_and_loss]
    assert len(categories) >= 6
    bank, *others = await seed_accounts(
        db,
        test_user.id,
        ("DBS", AccountType.ASSET, "SGD", _nature(AccountNature.CASH)),
        *((row.category.value, profit_and_loss[row.counterpart_nature]) for row in categories),
    )
    for index, (row, account) in enumerate(zip(categories, others, strict=True)):
        income = account.type == AccountType.INCOME
        debit, credit = (bank, account) if income else (account, bank)
        # Distinct powers of two, so two misplaced amounts cannot cancel.
        await _post(
            db, test_user.id, 2, row.category.value, debit, credit, f"{2**index}.00", category=row.category, on=account
        )
    await db.commit()
    await _choose(client, standard)

    async def amounts() -> tuple[dict[str, str], dict[str, str], dict[str, Any]]:
        sections = (await _package(client))["sections"]
        statement = sections["income_statement"]
        return _amounts(statement, "income"), _amounts(statement, "expenses"), sections["cash_flow"]["summary"]

    unclassified = await amounts()
    for row, account in zip(categories, others, strict=True):
        account.nature = row.counterpart_nature
    await db.commit()

    assert await amounts() == unclassified


@pytest.mark.parametrize("standard", [US, HK])
async def test_an_account_confirmed_as_cash_is_cash_next_to_the_statement_accounts(
    client, db: AsyncSession, test_user, standard: str
) -> None:
    """DBS has a statement. Nobody uploaded one for OCBC, and its owner confirmed that it is a bank account."""
    bank, savings, capital, pay = await seed_accounts(
        db,
        test_user.id,
        ("DBS", AccountType.ASSET, "SGD", _nature(AccountNature.CASH)),
        ("OCBC savings", AccountType.ASSET, "SGD", _nature(AccountNature.CASH)),
        ("Capital", AccountType.EQUITY, "SGD", _nature(AccountNature.OWNER_EQUITY)),
        ("Salary", AccountType.INCOME, "SGD", _nature(AccountNature.OPERATING_INCOME)),
    )
    uid = test_user.id
    db.add(BankCustodyBinding(user_id=uid, institution="DBS", account_last4="1234", currency="SGD", account_id=bank.id))
    db.add(
        StatementSummary(
            user_id=uid,
            account_id=bank.id,
            institution="DBS",
            account_last4="1234",
            currency="SGD",
            file_hash=uuid4().hex * 2,
            status=BankStatementStatus.APPROVED,
            period_start=date(2026, 3, 1),
            period_end=date(2026, 3, 31),
            opening_balance=Decimal("0.00"),
            closing_balance=Decimal("700.00"),
        )
    )
    await _post(db, uid, -20, "saved earlier", savings, capital, "200.00")
    await _post(db, uid, 2, "capital in", bank, capital, "1000.00")
    await _post(db, uid, 5, "to savings", savings, bank, "300.00")
    await _post(db, uid, 9, "side job", savings, pay, "50.00")
    await db.commit()
    await _choose(client, standard)

    statement = (await client.get("/reports/cash-flow", params=CASH_PERIOD)).json()
    package = await _package(client)

    # Opening 200; financing 1000 and operating 50; the 300 moves between two cash accounts.
    expected = {
        "beginning_cash": "200.00",
        "operating_activities": "50.00",
        "investing_activities": "0.00",
        "financing_activities": "1000.00",
        "net_cash_flow": "1050.00",
        "ending_cash": "1250.00",
    }
    for flow in (statement, package["sections"]["cash_flow"]):
        assert {key: flow["summary"][key] for key in expected} == expected
        assert Decimal(flow["cash_bridge"]["unclassified_cash"]) == 0
    assert statement["proof_state"] == "proven", statement["proof_reasons"]
    assert not statement.get("unconfirmed_cash_accounts")
    assets = _amounts(package["sections"]["balance_sheet"], "assets")
    assert assets == {"assets.cash_and_cash_equivalents": "1250.00"}
    codes = {blocker["code"] for blocker in package["readiness"]["blockers"]}
    assert not codes & {"cash_flow_balance_sheet_mismatch", "cash_flow_bridge_failed", "cash_flow_rollforward_failed"}
