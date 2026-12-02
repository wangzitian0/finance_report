"""Pure dual-table verifier between Table P1 position snapshots and Table P2 trade lots."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

_DEFAULT_QTY_TOLERANCE = Decimal("0.000001")


class PortfolioVerificationState(StrEnum):
    """Cross-table verification state between P1 snapshots and P2 trade lots."""

    SNAPSHOT_ONLY = "SNAPSHOT_ONLY"
    LOT_ONLY = "LOT_ONLY"
    VERIFIED_DUAL_TABLE = "VERIFIED_DUAL_TABLE"
    QUANTITY_DRIFT = "QUANTITY_DRIFT"


@dataclass(frozen=True, slots=True)
class PositionLotReconciliationVerdict:
    """Deterministic reconciliation result comparing P1 snapshot and P2 open lots."""

    state: PortfolioVerificationState
    snapshot_quantity: Decimal | None
    lot_quantity: Decimal
    lot_cost_basis: Decimal | None
    quantity_delta: Decimal | None
    authoritative_cost_basis: Decimal | None


def reconcile_position_and_lots(
    *,
    snapshot_quantity: Decimal | None,
    snapshot_currency: str | None,
    lot_quantity: Decimal,
    lot_cost_basis: Decimal | None,
    lot_currency: str | None,
    has_snapshot: bool,
    tolerance: Decimal = _DEFAULT_QTY_TOLERANCE,
) -> PositionLotReconciliationVerdict:
    """Compare P1 position snapshot vs P2 trade lots without mutating either table."""
    norm_lot_qty = Decimal(str(lot_quantity))
    norm_snap_qty = Decimal(str(snapshot_quantity)) if (has_snapshot and snapshot_quantity is not None) else None
    norm_cost = Decimal(str(lot_cost_basis)) if lot_cost_basis is not None else None

    if not has_snapshot or norm_snap_qty is None:
        return PositionLotReconciliationVerdict(
            state=PortfolioVerificationState.LOT_ONLY,
            snapshot_quantity=None,
            lot_quantity=norm_lot_qty,
            lot_cost_basis=norm_cost,
            quantity_delta=None,
            authoritative_cost_basis=norm_cost,
        )

    if norm_lot_qty == Decimal("0"):
        return PositionLotReconciliationVerdict(
            state=PortfolioVerificationState.SNAPSHOT_ONLY,
            snapshot_quantity=norm_snap_qty,
            lot_quantity=norm_lot_qty,
            lot_cost_basis=None,
            quantity_delta=norm_snap_qty,
            authoritative_cost_basis=None,
        )

    delta = norm_snap_qty - norm_lot_qty
    same_currency = (
        snapshot_currency is None
        or lot_currency is None
        or snapshot_currency.strip().upper() == lot_currency.strip().upper()
    )
    if same_currency and abs(delta) <= tolerance:
        return PositionLotReconciliationVerdict(
            state=PortfolioVerificationState.VERIFIED_DUAL_TABLE,
            snapshot_quantity=norm_snap_qty,
            lot_quantity=norm_lot_qty,
            lot_cost_basis=norm_cost,
            quantity_delta=delta,
            authoritative_cost_basis=norm_cost,
        )

    return PositionLotReconciliationVerdict(
        state=PortfolioVerificationState.QUANTITY_DRIFT,
        snapshot_quantity=norm_snap_qty,
        lot_quantity=norm_lot_qty,
        lot_cost_basis=norm_cost,
        quantity_delta=delta,
        authoritative_cost_basis=None,
    )
