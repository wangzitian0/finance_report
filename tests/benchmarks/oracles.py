"""The accounting identity that the browser journeys and the API tests hold the reports to."""

from __future__ import annotations

from decimal import Decimal
from typing import Any


def _dec(d: dict[str, Any], key: str, default: str = "0.00") -> Decimal:
    return Decimal(str(d.get(key) if key in d and d.get(key) is not None else default))


def assert_triple_accounting_articulation(
    bs: dict[str, Any],
    is_stmt: dict[str, Any] | None = None,
    tolerance: Decimal = Decimal("0.01"),
    cf_stmt: dict[str, Any] | None = None,
) -> None:
    net_worth = Decimal(str(bs["total_assets"])) - Decimal(str(bs["total_liabilities"]))
    bs_ni = _dec(bs, "net_income")
    ending_equity = (
        Decimal(str(bs["total_equity"]))
        + bs_ni
        + _dec(bs, "unrealized_fx_gain_loss")
        + _dec(bs, "cta_adjustment")
        + _dec(bs, "net_worth_adjustment_gain_loss")
    )
    equation_delta = _dec(bs, "equation_delta")
    is_balanced = bs.get("is_balanced", False)

    assert is_balanced is True, (
        f"Pillar 4 Invariant Failure: Balance Sheet not balanced: is_balanced={is_balanced}, equation_delta={equation_delta}"
    )
    assert abs(equation_delta) <= tolerance, (
        f"Pillar 4 Invariant Failure: Equation delta {equation_delta} exceeds tolerance {tolerance}"
    )
    nw_delta = abs(net_worth - ending_equity)
    assert nw_delta <= tolerance, (
        f"Pillar 4 Invariant Failure: Net Worth ({net_worth}) != Ending Total Equity ({ending_equity}), diff={nw_delta}"
    )
    if is_stmt is not None:
        is_ni = Decimal(str(is_stmt["net_income"]))
        assert abs(bs_ni - is_ni) <= tolerance, (
            f"Pillar 4 Invariant Failure: Balance Sheet Net Income ({bs_ni}) does not match Income Statement Net Income ({is_ni})"
        )
    if cf_stmt is not None:
        if "proof_state" in cf_stmt:
            assert cf_stmt.get("proof_state") == "proven", (
                f"Pillar 4 Invariant Failure: Cash Flow proof_state={cf_stmt.get('proof_state')!r} != 'proven'"
            )
        bridge = (
            cf_stmt.get("cash_bridge")
            if isinstance(cf_stmt.get("cash_bridge"), dict)
            else None
        )
        if bridge is not None and bridge.get("discrepancy") is not None:
            cf_discrepancy = abs(Decimal(str(bridge["discrepancy"])))
            assert cf_discrepancy <= tolerance, (
                f"Pillar 4 Invariant Failure: Cash Flow bridge discrepancy {cf_discrepancy} exceeds tolerance {tolerance}"
            )
        summary = (
            cf_stmt.get("summary")
            if isinstance(cf_stmt.get("summary"), dict)
            else cf_stmt
        )
        cf_beg = _dec(summary, "beginning_cash")
        cf_net = _dec(summary, "net_cash_flow")
        cf_end = _dec(summary, "ending_cash")
        opening_adj = (
            _dec(bridge, "opening_stock_adjustment")
            if bridge is not None
            else Decimal("0.00")
        )
        cf_roll_delta = abs(cf_end - (cf_beg + cf_net + opening_adj))
        assert cf_roll_delta <= tolerance, (
            f"Pillar 4 Invariant Failure: Cash Flow rollforward mismatch: {cf_beg} + {cf_net} + {opening_adj} != {cf_end}"
        )
