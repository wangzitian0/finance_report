from __future__ import annotations

from datetime import date
from decimal import Decimal

import httpx
import pytest
from common.testing import money_amount

from tests.e2e._journey_helpers import (
    PARSING_TIMEOUT_MS,
    e2e_tls_verify,
    get_json,
    import_brokerage_and_holdings,
    line_total,
    register_e2e_user,
    release_ephemeral_e2e_user,
    unique_pdf_copy,
    upload_statement,
    wait_for_statement,
)
from tests.e2e.conftest import TestConfig
from tests.e2e.pdf_fixture_paths import generated_pdf_path


def _balance_sheet_asset_lines(balance_sheet: dict) -> list[dict]:
    assets = balance_sheet.get("assets")
    assert isinstance(assets, list), (
        f"balance sheet missing asset lines: {balance_sheet}"
    )
    return [line for line in assets if isinstance(line, dict)]


def _market_valuation_lines(balance_sheet: dict) -> list[dict]:
    return [
        ln
        for ln in _balance_sheet_asset_lines(balance_sheet)
        if "market valuation adjustment" in str(ln.get("name", "")).lower()
    ]


def _statement_poll_failure_message(
    statement_id: str, last_payload: dict | None
) -> str:
    if not last_payload:
        return (
            f"statement {statement_id} did not reach parsed within "
            f"{PARSING_TIMEOUT_MS}ms; no poll payload was returned"
        )
    status, progress, txns = (
        last_payload.get("status"),
        last_payload.get("parsing_progress"),
        last_payload.get("transactions"),
    )
    tx_count = len(txns) if isinstance(txns, list) else None
    reason = (
        "internal state-transition failure after OCR extraction"
        if status in {"uploaded", "parsing"}
        and progress == 100
        and tx_count
        and tx_count > 0
        else "provider parsing completed without importable transactions"
        if progress == 100 and tx_count == 0
        else "provider parsing did not complete before timeout"
        if status in {"uploaded", "parsing"}
        else f"unexpected statement status {status!r}"
    )
    return (
        f"statement {statement_id} did not reach parsed within {PARSING_TIMEOUT_MS}ms; "
        f"{reason}; status={status!r}; parsing_progress={progress!r}; "
        f"transactions={tx_count!r}; "
        f"balance_validated={last_payload.get('balance_validated')!r}; "
        f"validation_error={last_payload.get('validation_error')!r}"
    )


def _portfolio_valuation_failure_message(
    *,
    holdings: list[dict],
    total_market_value: Decimal,
    imported_positions: Decimal,
    balance_sheet: dict,
) -> str:
    asset_lines, val_lines = (
        _balance_sheet_asset_lines(balance_sheet),
        _market_valuation_lines(balance_sheet),
    )
    relevant = [
        {"name": ln.get("name"), "amount": str(ln.get("amount"))}
        for ln in asset_lines
        if ln in val_lines or money_amount(ln.get("amount", "0")) < Decimal("0.00")
    ]
    non_portfolio_total = line_total([ln for ln in asset_lines if ln not in val_lines])
    return (
        "portfolio market valuation coverage failed; "
        f"imported_positions={imported_positions}; "
        f"holdings_count={len(holdings)}; "
        f"holdings_total_market_value={total_market_value}; "
        f"market_valuation_adjustment_total={line_total(val_lines)}; "
        f"non_portfolio_asset_total={non_portfolio_total}; "
        f"total_assets={balance_sheet.get('total_assets')}; "
        "net_worth_adjustment_gain_loss="
        f"{balance_sheet.get('net_worth_adjustment_gain_loss')}; "
        f"relevant_asset_lines={relevant}"
    )


def _assert_portfolio_market_valuation_covered(
    *, holdings: list[dict], imported_positions: Decimal, balance_sheet: dict
) -> None:
    total_mv = money_amount(
        sum((money_amount(item["market_value"]) for item in holdings), Decimal("0.00"))
    )
    assert total_mv > Decimal("0.00")
    val_lines = _market_valuation_lines(balance_sheet)
    msg = _portfolio_valuation_failure_message(
        holdings=holdings,
        total_market_value=total_mv,
        imported_positions=imported_positions,
        balance_sheet=balance_sheet,
    )
    assert (
        val_lines
        and line_total(val_lines) >= total_mv
        and money_amount(balance_sheet["net_worth_adjustment_gain_loss"])
        > Decimal("0.00")
    ), msg


@pytest.mark.e2e
@pytest.mark.tier3
@pytest.mark.critical
@pytest.mark.llm
async def test_multi_brokerage_pdf_upload_imports_positions_and_updates_latest_portfolio_value() -> (
    None
):
    app_url = TestConfig.APP_URL
    state = await register_e2e_user(
        app_url,
        "e2e-brokerage",
        disable_auto_accept=True,
        disable_ai_classification=False,
    )
    try:
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {state.access_token}"},
            verify=e2e_tls_verify(app_url),
            timeout=120.0,
        ) as client:
            statement_ids = [
                await upload_statement(
                    client,
                    filename=(p := unique_pdf_copy(generated_pdf_path(src))).name,
                    content=p.read_bytes(),
                    content_type="application/pdf",
                    institution=inst,
                    base_url=app_url,
                    label=src,
                )
                for src, inst in (
                    ("moomoo", "Moomoo E2E Portfolio"),
                    ("futu", "Futu E2E Portfolio"),
                )
            ]
            parsed = [
                await wait_for_statement(
                    client,
                    sid,
                    poll_seconds=5,
                    target_statuses=("parsed",),
                    gate_name="brokerage OCR/import",
                    base_url=app_url,
                    timeout_formatter=_statement_poll_failure_message,
                )
                for sid in statement_ids
            ]
            imported_positions, holdings = Decimal("0"), []
            for st in parsed:
                count, holdings = await import_brokerage_and_holdings(
                    client, st["id"], base_url=app_url
                )
                imported_positions += Decimal(str(count))
            assert len(holdings) >= int(imported_positions) and all(
                money_amount(h["market_value"]) > Decimal("0.00")
                and Decimal(str(h["quantity"])) > Decimal("0")
                for h in holdings
            )
            # A statement import records no purchase: cost and profit are empty, not the market value (#2920),
            # and its dual-table verification state starts in SNAPSHOT_ONLY.
            assert {(h["cost_basis"], h["unrealized_pnl"]) for h in holdings} == {
                (None, None)
            }
            assert {h["verification_state"] for h in holdings} == {"SNAPSHOT_ONLY"}
            _assert_portfolio_market_valuation_covered(
                holdings=holdings,
                imported_positions=imported_positions,
                balance_sheet=await get_json(
                    client,
                    f"/reports/balance-sheet?as_of_date={date.today().isoformat()}",
                    base_url=app_url,
                ),
            )
    finally:
        release_ephemeral_e2e_user(state)
