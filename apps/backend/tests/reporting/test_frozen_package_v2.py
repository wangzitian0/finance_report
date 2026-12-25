"""#3508: the policy matrix is gone, and a frozen version 2 package still opens and exports.

The two files in ``tests/fixtures/frozen_package_v2`` were produced by main at ``eace72c61``, the last
commit with the policy matrix: its package endpoints built the packages from a seeded ledger. Each file
holds the stored ``report_data`` of the snapshot row and what main answered and exported for it.

- ``trusted_us``: a trusted US-like package with its trace decision.
- ``blocked_hk``: a blocked HK-like package of a ledger that nobody classified (``_seed_unclassified_ledger``),
  with a policy gap and every kind of evidence anchor that the matrix made.
"""

import csv
import io
import json
import zipfile
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction.orm.layer2 import AssetType, AtomicPosition
from src.ledger import AccountNature, AccountType, Direction
from src.portfolio.orm.portfolio import CostBasisMethod, DividendIncome, ManagedPosition, PositionStatus
from src.pricing import ManualValuationComponentType, ManualValuationLiquidityClass
from src.pricing.orm.market_data import StockPrice
from src.reporting import ReportType, personal_report_package_decision_ref
from src.reporting.orm.snapshot import ReportSnapshot
from src.schemas.reporting import PersonalReportPackageSnapshotResponse
from tests.reporting._report_fixtures import (
    post_lines,
    seed_accounts,
    seed_ready_package_state,
    seed_valuations,
)

FROZEN = Path(__file__).parents[1] / "fixtures" / "frozen_package_v2"
NAMES = ("trusted_us", "blocked_hk")
HK_PERIOD = {
    "framework_id": "personal_hkfrs_like",
    "start_date": "2026-03-01",
    "end_date": "2026-03-31",
    "as_of_date": "2026-03-31",
    "currency": "SGD",
    "include_restricted": "true",
}
VERSION_3_COLUMNS = [
    "package_id",
    "section_id",
    "line_id",
    "label",
    "amount",
    "currency",
    "source_state",
    "selected_framework_id",
    "evidence_bundle_references",
    "input_decision_references",
]


def _frozen(name: str) -> dict[str, Any]:
    return json.loads((FROZEN / f"{name}.json").read_text(encoding="utf-8"))


async def _store(db: AsyncSession, user_id: UUID, frozen: dict[str, Any], report_data: dict | None = None) -> str:
    """Put the stored row back the way production holds it."""
    row = frozen["row"]
    db.add(
        ReportSnapshot(
            id=UUID(row["id"]),
            user_id=user_id,
            report_type=ReportType.PACKAGE,
            as_of_date=date.fromisoformat(row["as_of_date"]),
            start_date=date.fromisoformat(row["start_date"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            report_data=report_data or frozen["report_data"],
            is_latest=True,
        )
    )
    await db.commit()
    return row["id"]


@pytest.mark.parametrize("name", NAMES)
async def test_a_stored_version_2_package_still_opens_and_exports(client, db: AsyncSession, test_user, name) -> None:
    frozen = _frozen(name)
    snapshot_id = await _store(db, test_user.id, frozen)
    url = f"/reports/package/snapshots/{snapshot_id}"

    listed = await client.get("/reports/package/snapshots")
    opened = await client.get(url)
    assert (listed.status_code, opened.status_code) == (200, 200), opened.text
    summary = {key: value for key, value in frozen["json_export"].items() if key != "document"}
    assert listed.json() == [summary]
    assert opened.json() == frozen["json_export"]
    assert opened.json()["document"] == frozen["report_data"]

    exported = {fmt: await client.get(f"{url}/exports", params={"format": fmt}) for fmt in ("json", "csv", "zip")}
    assert {fmt: response.status_code for fmt, response in exported.items()} == {"json": 200, "csv": 200, "zip": 200}
    assert exported["json"].json() == frozen["json_export"]
    assert exported["csv"].content.decode("utf-8") == frozen["csv_export"]
    with zipfile.ZipFile(io.BytesIO(exported["zip"].content)) as archive:
        assert {item: archive.read(item).decode("utf-8") for item in archive.namelist()} == frozen["zip_export"]


async def test_a_trusted_version_2_package_still_matches_its_trace_decision() -> None:
    """The digest that the decision recorded is over the stored document, so the schema must keep every field."""
    frozen = _frozen("trusted_us")
    document = PersonalReportPackageSnapshotResponse.model_validate(frozen["json_export"]).document

    assert frozen["decision_target_version"]
    assert personal_report_package_decision_ref(document).target.version == frozen["decision_target_version"]


async def test_an_unreadable_snapshot_is_listed_with_its_own_context(client, db: AsyncSession, test_user) -> None:
    frozen = _frozen("blocked_hk")
    await _store(db, test_user.id, frozen, {**frozen["report_data"], "schema_version": "1"})

    [summary] = (await client.get("/reports/package/snapshots")).json()

    assert (summary["status"], summary["framework_id"], summary["currency"]) == (
        "legacy_unproven",
        "personal_hkfrs_like",
        "SGD",
    )
    assert (summary["start_date"], summary["end_date"], summary["as_of_date"]) == (
        "2026-03-01",
        "2026-03-31",
        "2026-03-31",
    )


async def _seed_unclassified_ledger(db: AsyncSession, user_id: UUID) -> None:
    """The ledger that main froze as ``blocked_hk``: every line that only the matrix could place."""
    cash, broker, loan, capital, salary, dining = await seed_accounts(
        db,
        user_id,
        ("Checking", AccountType.ASSET),
        ("Broker", AccountType.ASSET, "SGD", {"code": "1210"}),
        ("Car loan", AccountType.LIABILITY),
        ("Capital", AccountType.EQUITY),
        ("Pay", AccountType.INCOME, "SGD", {"nature": AccountNature.OPERATING_INCOME}),
        ("Meals", AccountType.EXPENSE),
    )
    end = date(2026, 3, 31)
    for day, memo, debit, credit, amount in (
        (1, "Capital in", cash, capital, "20000.00"),
        (2, "Loan drawn", cash, loan, "5000.00"),
        (3, "Shares bought", broker, cash, "3000.00"),
        (4, "Salary", cash, salary, "4000.00"),
        (5, "Dinner", dining, cash, "150.00"),
    ):
        await post_lines(
            db,
            user_id,
            date(2026, 3, day),
            memo,
            [(debit, Direction.DEBIT, amount), (credit, Direction.CREDIT, amount)],
        )
    holdings = (("TYPED", "10", "2000.00", "2400.00", AssetType.STOCK), ("UNTYPED", "5", "1000.00", "1100.00", None))
    positions = [
        ManagedPosition(
            user_id=user_id,
            account_id=broker.id,
            asset_identifier=identifier,
            quantity=Decimal(quantity),
            cost_basis=Decimal(cost),
            currency="SGD",
            acquisition_date=date(2026, 3, 3),
            status=PositionStatus.ACTIVE,
            cost_basis_method=CostBasisMethod.FIFO,
        )
        for identifier, quantity, cost, _value, _asset_type in holdings
    ]
    db.add_all(positions)
    await db.flush()
    db.add_all(
        [
            AtomicPosition(
                user_id=user_id,
                snapshot_date=end,
                asset_identifier=identifier,
                broker=broker.name,
                quantity=Decimal(quantity),
                market_value=Decimal(value),
                currency="SGD",
                asset_type=asset_type,
                dedup_hash=f"frozen-{uuid4().hex}",
                source_documents={},
            )
            for identifier, quantity, _cost, value, asset_type in holdings
        ]
        + [
            StockPrice(symbol="TYPED", price_date=end, price=Decimal("240.000000"), currency="SGD", source="test"),
            DividendIncome(
                user_id=user_id,
                position_id=positions[0].id,
                payment_date=date(2026, 3, 20),
                amount=Decimal("12.34"),
                currency="SGD",
            ),
        ]
    )
    await seed_valuations(
        db,
        user_id,
        *(
            (component, liquidity, value, "SGD", end, source, extra)
            for component, liquidity, value, source, extra in (
                (
                    ManualValuationComponentType.PROPERTY_VALUE,
                    ManualValuationLiquidityClass.ILLIQUID,
                    "300000.00",
                    "Rented flat",
                    {"notes": "holding_intent: investment"},
                ),
                (
                    ManualValuationComponentType.MORTGAGE_BALANCE,
                    ManualValuationLiquidityClass.LIABILITY,
                    "100000.00",
                    "Home loan",
                    {},
                ),
                (
                    ManualValuationComponentType.ESOP,
                    ManualValuationLiquidityClass.RESTRICTED,
                    "7000.00",
                    "Employer plan",
                    {},
                ),
            )
        ),
    )
    await db.commit()


async def test_the_same_ledger_is_written_as_version_3_with_the_same_statements(
    client, db: AsyncSession, test_user
) -> None:
    """Without the matrix every amount stays on the line main put it on, and every blocker stays."""
    await _seed_unclassified_ledger(db, test_user.id)
    before = _frozen("blocked_hk")["report_data"]

    created = await client.post("/reports/package/snapshots", json={**HK_PERIOD, "include_restricted": True})
    assert created.status_code == 200, created.text
    document = created.json()["document"]

    assert (document["schema_version"], "framework_policy" in document) == ("3", False)
    for section in ("balance_sheet", "income_statement", "cash_flow"):
        now, then = document["sections"][section], before["sections"][section]
        # The cash-flow events name the accounts and entries of this run, so only the totals compare.
        keys = ("summary",) if section == "cash_flow" else tuple(then)
        assert {key: now[key] for key in keys} == {key: then[key] for key in keys}, section
    blockers = {blocker["code"]: blocker["count"] for blocker in document["readiness"]["blockers"]}
    was = {blocker["code"]: blocker["count"] for blocker in before["readiness"]["blockers"]}
    # A holding without an asset type was a policy gap. It now has its own blocker, which names it.
    assert blockers.pop("position_asset_type_missing") == was.pop("unsupported_policy_domain") == 1
    assert blockers == was
    [named] = [b for b in document["readiness"]["blockers"] if b["code"] == "position_asset_type_missing"]
    assert "UNTYPED" in named["reason"] and named["reason"].count("TYPED") == 1, named["reason"]
    note = next(n for n in document["sections"]["notes"]["notes"] if n["note_id"] == "holding-asset-type-unknown")
    assert "UNTYPED" in note["disclosure"]

    url = f"/reports/package/snapshots/{created.json()['id']}/exports"
    exported = await client.get(url, params={"format": "csv"})
    rows = list(csv.DictReader(io.StringIO(exported.text)))
    assert list(rows[0]) == VERSION_3_COLUMNS
    lines = {line["line_id"]: line for line in document["sections"]["traceability_appendix"]["lines"]}
    for row in rows:
        line = lines[row["line_id"]]
        anchored = {*line["source_anchor"].get("identifiers", []), *line["ledger_anchor"].get("identifiers", [])}
        assert row["evidence_bundle_references"] == "|".join(sorted(anchored)), row["line_id"]
    assert any(row["evidence_bundle_references"] for row in rows)

    preview = (await client.get("/reports/package", params=HK_PERIOD)).json()
    assert (preview["schema_version"], "framework_policy" in preview) == ("3", False)
    assert (await client.get("/reports/package/policy-decisions", params=HK_PERIOD)).status_code == 404


def _position(user_id: UUID, snapshot_date: date, asset_type: AssetType | None) -> AtomicPosition:
    return AtomicPosition(
        user_id=user_id,
        snapshot_date=snapshot_date,
        asset_identifier="NOTYPE",
        broker="Broker",
        quantity=Decimal("1"),
        market_value=Decimal("10.00"),
        currency="SGD",
        asset_type=asset_type,
        dedup_hash=f"untyped-{uuid4().hex}",
        source_documents={},
    )


@pytest.mark.old_path
async def test_a_statement_position_without_an_asset_type_keeps_the_package_untrusted(
    client, db: AsyncSession, test_user, monkeypatch
) -> None:
    """Main blocked such a position through the matrix, also before the portfolio holds it."""
    await seed_ready_package_state(db, test_user.id, monkeypatch)
    period = {
        "framework_id": "personal_us_gaap_like",
        "start_date": "2026-06-01",
        "end_date": "2026-06-30",
        "as_of_date": "2026-06-30",
        "currency": "SGD",
    }
    db.add(_position(test_user.id, date(2026, 6, 15), None))
    await db.commit()

    held = (await client.post("/reports/package/snapshots", json=period)).json()["document"]

    assert (held["status"], held["readiness"]["state"]) == ("draft", "blocked")
    [blocker] = held["readiness"]["blockers"]
    assert (blocker["code"], blocker["count"]) == ("position_asset_type_missing", 1)
    assert "NOTYPE" in blocker["reason"]

    # A later statement that states the type clears it.
    db.add(_position(test_user.id, date(2026, 6, 20), AssetType.STOCK))
    await db.commit()

    cleared = (await client.post("/reports/package/snapshots", json=period)).json()["document"]
    assert "position_asset_type_missing" not in {b["code"] for b in cleared["readiness"]["blockers"]}
