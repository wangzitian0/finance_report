from datetime import date
from decimal import Decimal
import json
import zipfile
from io import BytesIO
from types import SimpleNamespace

import pytest
from sqlalchemy import delete

from src.config import settings
from src.audit import JournalEntrySourceType
from src.ledger import AccountType, Direction, get_or_create_processing_account
from src.reporting import (
    PackageAssembler,
    generate_balance_sheet,
    package_snapshot_zip,
)
from src.reporting.base.balance_sheet_calculator import absorb_translation_rounding
from src.reporting.extension import balance_sheet as balance_sheet_module
from src.pricing import get_exchange_rate
from src.pricing.extension import market_data as md_pkg
from src.pricing.orm.market_data import FxRate
from src.schemas import (
    PersonalReportingFrameworkId,
    PersonalReportPackageDocumentLifecycle,
    PersonalReportPackageReadinessState,
    PersonalReportPackageSnapshotStatus,
)
from tests.reporting._report_fixtures import make_entry, make_pair_entry, seed_accounts, seed_fx_rates

USD_MID = "1.319330"
HKD_MID = "0.171500"


async def _seed_case_4_shape(db, user_id) -> None:
    cash_sgd, cash_usd, cash_hkd, capital, inc_sgd, inc_usd, inc_hkd = await seed_accounts(
        db,
        user_id,
        ("DBS SGD", AccountType.ASSET, "SGD"),
        ("SVB USD", AccountType.ASSET, "USD"),
        ("HSBC HKD", AccountType.ASSET, "HKD"),
        ("Opening Balance Equity", AccountType.EQUITY, "SGD"),
        ("Income SGD", AccountType.INCOME, "SGD"),
        ("Income USD", AccountType.INCOME, "USD"),
        ("Income HKD", AccountType.INCOME, "HKD"),
    )
    await seed_fx_rates(
        db,
        ("USD", "SGD", "1.343920", date(2025, 4, 1)),
        ("USD", "SGD", USD_MID, date(2025, 4, 15)),
        ("USD", "SGD", "1.305640", date(2025, 4, 30)),
        ("HKD", "SGD", "0.172706", date(2025, 4, 1)),
        ("HKD", "SGD", HKD_MID, date(2025, 4, 15)),
        ("HKD", "SGD", "0.169139", date(2025, 4, 30)),
        commit=False,
    )
    db.add_all(
        [
            make_pair_entry(user_id, date(2025, 4, 1), "Opening SGD", cash_sgd, capital, "10000.00"),
            make_entry(
                user_id,
                date(2025, 4, 1),
                "Opening USD",
                [
                    (cash_usd, Direction.DEBIT, "5000.00", "USD", Decimal("1.343920")),
                    (capital, Direction.CREDIT, "6719.60", "SGD", Decimal("1.343920")),
                ],
            ),
            make_entry(
                user_id,
                date(2025, 4, 1),
                "Opening HKD",
                [
                    (cash_hkd, Direction.DEBIT, "20000.00", "HKD", Decimal("0.172706")),
                    (capital, Direction.CREDIT, "3454.12", "SGD", Decimal("0.172706")),
                ],
            ),
            make_pair_entry(user_id, date(2025, 4, 10), "SGD income", cash_sgd, inc_sgd, "2800.00"),
            make_pair_entry(
                user_id,
                date(2025, 4, 10),
                "USD income",
                cash_usd,
                inc_usd,
                "1800.00",
                currency="USD",
                fx_rate=Decimal(USD_MID),
            ),
            make_pair_entry(
                user_id,
                date(2025, 4, 10),
                "HKD income",
                cash_hkd,
                inc_hkd,
                "4000.00",
                currency="HKD",
                fx_rate=Decimal(HKD_MID),
            ),
        ]
    )
    await db.commit()


async def test_case_4_shape_translation_rounding_absorption(db, test_user_id, monkeypatch: pytest.MonkeyPatch) -> None:
    await _seed_case_4_shape(db, test_user_id)
    bs = await generate_balance_sheet(db, test_user_id, as_of_date=date(2025, 4, 30), currency="SGD")
    assert (bs["total_assets"], bs["equation_delta"], bs["is_balanced"]) == (Decimal("25737.69"), Decimal("0.00"), True)
    monkeypatch.setattr(balance_sheet_module, "absorb_translation_rounding", lambda **kw: kw["cta_adjustment"])
    raw = await generate_balance_sheet(db, test_user_id, as_of_date=date(2025, 4, 30), currency="SGD")
    assert raw["equation_delta"] == Decimal("0.01")
    assert bs["cta_adjustment"] == raw["cta_adjustment"] + Decimal("0.01")


@pytest.mark.parametrize(
    ("cta", "residual", "count", "expected"),
    [
        (Decimal("9.77"), Decimal("0.01"), 7, Decimal("9.78")),
        (Decimal("9.77"), Decimal("-0.01"), 7, Decimal("9.76")),
        (Decimal("9.77"), Decimal("0.00"), 7, Decimal("9.77")),
        (Decimal("9.77"), Decimal("0.04"), 7, Decimal("9.77")),
        (Decimal("9.77"), Decimal("-0.04"), 7, Decimal("9.77")),
        (Decimal("9.77"), Decimal("0.50"), 7, Decimal("9.77")),
        (Decimal("9.77"), Decimal("100.00"), 7, Decimal("9.77")),
        (Decimal("1.00"), Decimal("0.03"), 4, Decimal("1.00")),
        (Decimal("1.00"), Decimal("0.03"), 8, Decimal("1.03")),
    ],
)
def test_absorb_translation_rounding_bounds(cta: Decimal, residual: Decimal, count: int, expected: Decimal) -> None:
    assert absorb_translation_rounding(cta_adjustment=cta, residual=residual, rounded_figure_count=count) == expected


def test_absorb_translation_rounding_refuses_real_imbalance_with_unrounded_delta() -> None:
    assert absorb_translation_rounding(
        cta_adjustment=Decimal("9.77"),
        residual=Decimal("0.01"),
        rounded_figure_count=20,
        unrounded_delta=Decimal("0.01"),
    ) == Decimal("9.77")
    assert absorb_translation_rounding(
        cta_adjustment=Decimal("9.77"),
        residual=Decimal("0.01"),
        rounded_figure_count=20,
        unrounded_delta=Decimal("0.00003"),
    ) == Decimal("9.78")


async def test_one_cent_imbalance_fails_in_base_and_presentation_currency_with_equity_lines(db, test_user_id) -> None:
    cash_sgd, cash_eur, eq_eur = await seed_accounts(
        db,
        test_user_id,
        ("Cash SGD", AccountType.ASSET, "SGD"),
        ("Cash EUR", AccountType.ASSET, "EUR"),
        ("Equity EUR", AccountType.EQUITY, "EUR"),
    )
    await seed_fx_rates(
        db,
        ("EUR", "SGD", "1.500000", date(2025, 4, 1)),
        ("EUR", "SGD", "1.560000", date(2025, 4, 30)),
        ("USD", "SGD", "1.350000", date(2025, 4, 1)),
        ("USD", "SGD", "1.300000", date(2025, 4, 30)),
        ("EUR", "USD", "1.111111", date(2025, 4, 1)),
        ("EUR", "USD", "1.200000", date(2025, 4, 30)),
        commit=False,
    )
    # Deliberate 0.01 SGD real imbalance while foreign EUR equity + USD/SGD translation produce non-zero CTA.
    db.add(
        make_entry(
            test_user_id,
            date(2025, 4, 1),
            "Faulty equity opening",
            [
                (cash_eur, Direction.DEBIT, "100.00", "EUR", Decimal("1.50")),
                (eq_eur, Direction.CREDIT, "100.00", "EUR", Decimal("1.50")),
                (cash_sgd, Direction.DEBIT, "0.01", "SGD", None),
            ],
        )
    )
    await db.commit()

    bs_base = await generate_balance_sheet(
        db, test_user_id, as_of_date=date(2025, 4, 30), currency="SGD", base_currency="SGD"
    )
    assert bs_base["is_balanced"] is False
    assert abs(bs_base["equation_delta"]) >= Decimal("0.01")

    bs_usd = await generate_balance_sheet(
        db, test_user_id, as_of_date=date(2025, 4, 30), currency="USD", base_currency="SGD"
    )
    assert bs_usd["is_balanced"] is False
    assert abs(bs_usd["equation_delta"]) >= Decimal("0.01")


async def test_foreign_equity_cta_balances_across_base_and_presentation_currencies(db, test_user_id) -> None:
    cash_usd, cash_eur, eq_eur, inc_usd = await seed_accounts(
        db,
        test_user_id,
        ("Cash USD", AccountType.ASSET, "USD"),
        ("Cash EUR", AccountType.ASSET, "EUR"),
        ("Equity EUR", AccountType.EQUITY, "EUR"),
        ("Income USD", AccountType.INCOME, "USD"),
    )
    await seed_fx_rates(
        db,
        ("EUR", "SGD", "1.500000", date(2025, 4, 1)),
        ("EUR", "SGD", "1.560000", date(2025, 4, 30)),
        ("USD", "SGD", "1.350000", date(2025, 4, 1)),
        ("USD", "SGD", "1.320000", date(2025, 4, 15)),
        ("USD", "SGD", "1.300000", date(2025, 4, 30)),
        ("EUR", "USD", "1.111111", date(2025, 4, 1)),
        ("EUR", "USD", "1.200000", date(2025, 4, 30)),
        commit=False,
    )
    db.add_all(
        [
            make_entry(
                test_user_id,
                date(2025, 4, 1),
                "Foreign equity open",
                [
                    (cash_eur, Direction.DEBIT, "100.00", "EUR", Decimal("1.50")),
                    (eq_eur, Direction.CREDIT, "100.00", "EUR", Decimal("1.50")),
                ],
            ),
            make_pair_entry(
                test_user_id,
                date(2025, 4, 15),
                "USD revenue",
                cash_usd,
                inc_usd,
                "200.00",
                currency="USD",
                fx_rate=Decimal("1.32"),
            ),
        ]
    )
    await db.commit()

    for target in ("SGD", "USD", "EUR"):
        bs = await generate_balance_sheet(
            db, test_user_id, as_of_date=date(2025, 4, 30), currency=target, base_currency="SGD"
        )
        assert bs["is_balanced"] is True, (target, bs["equation_delta"])
        assert bs["equation_delta"] == Decimal("0.00"), (target, bs["equation_delta"])


async def test_offline_fx_allows_db_inverse_and_blocks_missing_fx_end_to_end(
    db, test_user_id, monkeypatch: pytest.MonkeyPatch
) -> None:
    cash_usd, eq_sgd = await seed_accounts(
        db,
        test_user_id,
        ("Cash USD", AccountType.ASSET, "USD"),
        ("Equity SGD", AccountType.EQUITY, "SGD"),
    )
    await seed_fx_rates(
        db,
        ("USD", "SGD", "1.350000", date(2025, 4, 1)),
        ("USD", "SGD", "1.300000", date(2025, 4, 30)),
        commit=False,
    )
    db.add(
        make_entry(
            test_user_id,
            date(2025, 4, 1),
            "USD opening",
            [
                (cash_usd, Direction.DEBIT, "100.00", "USD", Decimal("1.35")),
                (eq_sgd, Direction.CREDIT, "135.00", "SGD", None),
            ],
        )
    )
    await db.commit()

    def _forbid_network(*_args, **_kwargs):
        raise AssertionError("External FX crawler must not run during offline reporting")

    monkeypatch.setattr(settings, "market_data_lazy_fetch_enabled", False)
    monkeypatch.setattr(md_pkg._providers, "_fetch_yahoo_or_derived_fx_rate", _forbid_network)

    # DB stores USD/SGD only; inverse SGD/USD must still resolve offline with lazy_load=False, derive_stored=True.
    inv_rate = await get_exchange_rate(db, "SGD", "USD", date(2025, 4, 30), lazy_load=False, derive_stored=True)
    assert abs(inv_rate - (Decimal("1") / Decimal("1.300000"))) <= Decimal("0.000001")

    # Delete FX rates on 2025-04-30 and assert reporting + package readiness fail closed as BLOCKED.
    await db.execute(delete(FxRate).where(FxRate.rate_date >= date(2025, 4, 1)))
    await db.commit()

    bs = await generate_balance_sheet(
        db, test_user_id, as_of_date=date(2025, 4, 30), currency="SGD", base_currency="SGD"
    )
    assert bs["is_balanced"] is False
    assert any("missing_fx" in str(w.get("type", "")) for w in bs["fx_warnings"])

    readiness = (
        await PackageAssembler().assemble(
            db,
            user_id=test_user_id,
            framework_id=PersonalReportingFrameworkId.US_GAAP_LIKE,
            start_date=date(2025, 4, 1),
            end_date=date(2025, 4, 30),
            as_of_date=date(2025, 4, 30),
            currency="SGD",
            base_currency="SGD",
        )
    ).readiness
    assert readiness.state is PersonalReportPackageReadinessState.BLOCKED
    assert any(b.code == "missing_fx_rates" for b in readiness.blockers)

    empty_table = SimpleNamespace(lines=[], totals={})
    fake_snapshot = SimpleNamespace(
        id=test_user_id,
        currency="SGD",
        as_of_date=date(2025, 4, 30),
        status=PersonalReportPackageSnapshotStatus.DRAFT,
        document=SimpleNamespace(
            readiness=readiness,
            lifecycle=PersonalReportPackageDocumentLifecycle.PREVIEW,
            sections=SimpleNamespace(
                balance_sheet=SimpleNamespace(
                    as_of_date=date(2025, 4, 30),
                    currency="SGD",
                    assets=[],
                    liabilities=[],
                    equity=[],
                    total_assets=Decimal("0.00"),
                    total_liabilities=Decimal("0.00"),
                    total_equity=Decimal("0.00"),
                    net_income=Decimal("0.00"),
                    unrealized_fx_gain_loss=Decimal("0.00"),
                    cta_adjustment=Decimal("0.00"),
                    equation_delta=Decimal("0.00"),
                ),
                income_statement=SimpleNamespace(
                    start_date=date(2025, 4, 1),
                    end_date=date(2025, 4, 30),
                    currency="SGD",
                    income=[],
                    expenses=[],
                    total_income=Decimal("0.00"),
                    total_expenses=Decimal("0.00"),
                    net_income=Decimal("0.00"),
                    line_items=empty_table,
                ),
                cash_flow=SimpleNamespace(
                    start_date=date(2025, 4, 1),
                    end_date=date(2025, 4, 30),
                    currency="SGD",
                    operating=[],
                    investing=[],
                    financing=[],
                    summary=SimpleNamespace(
                        operating_activities=Decimal("0.00"),
                        investing_activities=Decimal("0.00"),
                        financing_activities=Decimal("0.00"),
                        net_cash_flow=Decimal("0.00"),
                        beginning_cash=Decimal("0.00"),
                        ending_cash=Decimal("0.00"),
                        fx_effect=Decimal("0.00"),
                        unclassified_cash=Decimal("0.00"),
                    ),
                ),
            ),
        ),
    )
    archive = package_snapshot_zip(fake_snapshot)  # type: ignore[arg-type]
    with zipfile.ZipFile(BytesIO(archive), "r") as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
    assert manifest["status"] == "draft"
    assert manifest["readiness"] == "blocked"
    assert any(b["code"] == "missing_fx_rates" for b in manifest["blockers"])


async def test_cross_currency_processing_transfer_balances_in_native_and_base_currency(db, test_user_id) -> None:
    """Pingan CNY->SGD 1199 Processing transfers must balance on BS in both CNY and SGD (#3192)."""
    cash_cny, eq_cny, inc_cny = await seed_accounts(
        db,
        test_user_id,
        ("Pingan CNY", AccountType.ASSET, "CNY"),
        ("Opening Balance Equity", AccountType.EQUITY, "CNY"),
        ("Salary CNY", AccountType.INCOME, "CNY"),
    )
    await seed_fx_rates(
        db,
        ("CNY", "SGD", "0.185000", date(2025, 2, 1)),
        ("CNY", "SGD", "0.185000", date(2025, 2, 2)),
        ("CNY", "SGD", "0.185000", date(2025, 2, 8)),
        ("CNY", "SGD", "0.185000", date(2025, 2, 9)),
        ("CNY", "SGD", "0.185000", date(2025, 2, 28)),
        commit=False,
    )
    db.add_all(
        [
            make_pair_entry(
                user_id=test_user_id,
                entry_date=date(2025, 2, 1),
                memo="Opening CNY",
                debit_account=cash_cny,
                credit_account=eq_cny,
                amount="8000.00",
                currency="CNY",
                fx_rate=Decimal("0.185000"),
            ),
            make_pair_entry(
                user_id=test_user_id,
                entry_date=date(2025, 2, 2),
                memo="Payroll CNY",
                debit_account=cash_cny,
                credit_account=inc_cny,
                amount="26815.00",
                currency="CNY",
                fx_rate=Decimal("0.185000"),
            ),
        ]
    )
    await db.flush()
    processing = await get_or_create_processing_account(db, test_user_id, currency="SGD")
    for txn_date, amt, desc in (
        (date(2025, 2, 2), Decimal("1397.00"), "Transfer 1"),
        (date(2025, 2, 8), Decimal("1967.00"), "Transfer 2"),
        (date(2025, 2, 9), Decimal("1781.00"), "Card repayment"),
    ):
        db.add(
            make_pair_entry(
                user_id=test_user_id,
                entry_date=txn_date,
                memo=desc,
                debit_account=processing,
                credit_account=cash_cny,
                amount=amt,
                currency="CNY",
                fx_rate=Decimal("0.185000"),
                source_type=JournalEntrySourceType.SYSTEM,
            )
        )
    await db.commit()

    for ccy in ("CNY", "SGD"):
        bs = await generate_balance_sheet(
            db, test_user_id, as_of_date=date(2025, 2, 28), currency=ccy, base_currency="SGD"
        )
        assert bs["is_balanced"] is True, bs
        assert bs["equation_delta"] == Decimal("0.00"), bs


async def test_single_rate_foreign_translation_absorbs_quantization_residual(db, test_user_id) -> None:
    """Single-rate EUR->SGD translation (cta_unrounded == 0, unrealized_fx == 0) absorbs 0.01 rounding residual."""
    cash_eur, eq_eur, inc_eur, exp_eur = await seed_accounts(
        db,
        test_user_id,
        ("Continental EUR", AccountType.ASSET, "EUR"),
        ("Opening Balance Equity", AccountType.EQUITY, "EUR"),
        ("Income EUR", AccountType.INCOME, "EUR"),
        ("Expense EUR", AccountType.EXPENSE, "EUR"),
    )
    spot = Decimal("1.500000")
    # Also create a domestic SGD line so report stays multicurrency and triggers EUR->SGD line quantization.
    # Choose EUR figures where sum of translated lines vs net_income differs by 0.01 under HALF_UP quantization.
    rate = Decimal("1.491000")
    await seed_fx_rates(
        db,
        ("EUR", "SGD", str(rate), date(2025, 4, 1)),
        ("EUR", "SGD", str(rate), date(2025, 4, 15)),
        ("EUR", "SGD", str(rate), date(2025, 4, 30)),
        commit=False,
    )
    _ = spot
    db.add_all(
        [
            make_pair_entry(
                user_id=test_user_id,
                entry_date=date(2025, 4, 1),
                memo="Opening EUR",
                debit_account=cash_eur,
                credit_account=eq_eur,
                amount="100.01",
                currency="EUR",
                fx_rate=rate,
            ),
            make_pair_entry(
                user_id=test_user_id,
                entry_date=date(2025, 4, 15),
                memo="Income EUR",
                debit_account=cash_eur,
                credit_account=inc_eur,
                amount="10.01",
                currency="EUR",
                fx_rate=rate,
            ),
            make_pair_entry(
                user_id=test_user_id,
                entry_date=date(2025, 4, 15),
                memo="Expense EUR",
                debit_account=exp_eur,
                credit_account=cash_eur,
                amount="5.01",
                currency="EUR",
                fx_rate=rate,
            ),
        ]
    )
    await db.commit()

    bs = await generate_balance_sheet(
        db, test_user_id, as_of_date=date(2025, 4, 30), currency="SGD", base_currency="SGD"
    )
    assert bs["is_balanced"] is True, bs
    assert bs["equation_delta"] == Decimal("0.00"), bs
