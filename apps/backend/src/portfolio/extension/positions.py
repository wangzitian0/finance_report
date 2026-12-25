"""Managed-position service (split from services/assets.py, #1677/#1610).

Manual asset positions and reconciliation from parsed brokerage facts are
portfolio-owned; the valuation-snapshot half lives in
``src.pricing.extension.valuation``.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit.money import Currency, InvalidCurrencyError
from src.audit.money.currency import normalize_currency_code
from src.audit.quantity import Quantity, Unit
from src.extraction import first_held_dates, list_latest_atomic_positions_by_asset_broker
from src.portfolio.orm.portfolio import (
    CostBasisMethod,
    DividendIncome,
    InvestmentTransaction,
    InvestmentTransactionType,
    ManagedPosition,
    PositionStatus,
)
from src.ledger import (
    NON_CASH_ASSET_CODES,
    AccountLike,
    AccountNature,
    AccountType,
    account_service,
    list_account_names_by_ids,
    list_user_accounts,
)
from src.observability import get_logger
from src.platform.base.errors import DomainError

logger = get_logger(__name__)

ASSET_QUANTITY_UNIT = Unit("units")
_CURRENCY_ALIASES: dict[str, str] = {"CNH": "CNY"}


def _resolve_snapshot_currency(raw_currency: str | None, *, asset_identifier: str) -> Currency:
    """Normalize a snapshot currency (aliasing legacy CNH -> CNY) and validate ISO-4217 (#2661)."""
    if raw_currency is None:
        return Currency("USD")
    normalized = normalize_currency_code(raw_currency)
    canonical = _CURRENCY_ALIASES.get(normalized, normalized)
    try:
        return Currency(canonical)
    except InvalidCurrencyError as exc:
        raise PositionServiceError(
            f"Position {asset_identifier!r} has unsupported currency {raw_currency!r}",
            status_code=422,
        ) from exc


class PositionServiceError(DomainError):
    """Position service failure (was PositionServiceError, #1677)."""


@dataclass
class ReconcileResult:
    """Result of position reconciliation."""

    created: int = 0
    updated: int = 0
    disposed: int = 0
    skipped: int = 0
    skipped_assets: list[str] = field(default_factory=list)
    broker_account_ids: dict[str, UUID] = field(default_factory=dict)
    """The securities account of each broker in this run."""


class PositionService:
    """Managed-position operations (was AssetService's position half)."""

    async def reconcile_positions(self, db: AsyncSession, user_id: UUID) -> ReconcileResult:
        """Reconcile managed positions from latest atomic snapshots.

        Uses a window function to get the latest snapshot per (asset, broker) pair.
        A snapshot has a market value and no purchase cost, so this function never
        writes ``cost_basis``. Only a recorded purchase writes it (#2920).

        Returns:
            ReconcileResult with counts of created, updated, and disposed positions.

        Raises:
            PositionServiceError: If reconciliation fails.
        """
        result = ReconcileResult()

        latest_snapshots = await list_latest_atomic_positions_by_asset_broker(db, user_id)
        first_held = await first_held_dates(db, user_id)

        for snap in latest_snapshots:
            # Validate snapshot data - defensive check against corrupted/legacy data
            if snap.quantity is None or snap.market_value is None:
                logger.warning(
                    "Skipping snapshot with null data - potential data integrity issue",
                    snapshot_id=str(snap.id),
                    asset=snap.asset_identifier,
                    quantity_null=snap.quantity is None,
                    market_value_null=snap.market_value is None,
                )
                result.skipped += 1
                result.skipped_assets.append(snap.asset_identifier)
                continue

            # Handle negative quantities (short positions) - treat as regular positions
            quantity = snap.quantity

            broker_name = snap.broker or "Unknown Broker"
            if not snap.broker:
                logger.warning(
                    "Snapshot missing broker - using fallback",
                    snapshot_id=str(snap.id),
                    asset=snap.asset_identifier,
                )

            snapshot_currency = _resolve_snapshot_currency(snap.currency, asset_identifier=snap.asset_identifier)
            position, securities = await self._find_broker_position(db, user_id, broker_name, snap.asset_identifier)
            if position is None and securities is None:
                account = await self._get_or_create_broker_account(db, user_id, broker_name, snapshot_currency.code)
                securities = account.id
            if securities is not None:
                result.broker_account_ids[broker_name] = securities
            snapshot_quantity = Quantity(quantity, ASSET_QUANTITY_UNIT).quantize()
            since = first_held.get((snap.asset_identifier, snap.broker))

            if position:
                position.acquisition_date = min(position.acquisition_date, since or position.acquisition_date)
                position.currency = _resolve_snapshot_currency(
                    position.currency, asset_identifier=position.asset_identifier
                ).code
                quantity_changed = position.quantity != quantity
                snapshot_date = snap.snapshot_date.isoformat()
                snapshot_changed = (position.position_metadata or {}).get(
                    "latest_snapshot_date"
                ) != snapshot_date or position.currency != snapshot_currency.code
                snapshot_currency_changed = position.currency != snapshot_currency.code
                if quantity_changed or snapshot_changed:
                    logger.info(
                        "Updating managed position from latest atomic snapshot",
                        asset=snap.asset_identifier,
                        old_qty=str(position.quantity),
                        new_qty=str(quantity),
                    )
                    position.quantity = quantity
                    if snapshot_currency_changed:
                        position.cost_basis = None
                    position.currency = snapshot_currency.code
                    position.position_metadata = {
                        **(position.position_metadata or {}),
                        "broker": snap.broker,
                        "latest_snapshot_date": snapshot_date,
                        "latest_snapshot_quantity": str(quantity),
                    }

                if snapshot_quantity.is_zero():
                    position.status = PositionStatus.DISPOSED
                    position.disposal_date = snap.snapshot_date
                    result.disposed += 1
                else:
                    position.status = PositionStatus.ACTIVE
                    position.disposal_date = None
                    if quantity_changed or snapshot_changed:
                        result.updated += 1

            else:
                # A position for what is held or was held: the latest list can be the one that no longer has it.
                if since is not None:
                    logger.info("Creating new managed position", asset=snap.asset_identifier)
                    position = ManagedPosition(
                        user_id=user_id,
                        account_id=securities,
                        asset_identifier=snap.asset_identifier,
                        quantity=quantity,
                        cost_basis=None,
                        acquisition_date=since,
                        status=PositionStatus.DISPOSED if snapshot_quantity.is_zero() else PositionStatus.ACTIVE,
                        disposal_date=snap.snapshot_date if snapshot_quantity.is_zero() else None,
                        currency=snapshot_currency.code,
                        position_metadata={
                            "broker": snap.broker,
                            "latest_snapshot_date": snap.snapshot_date.isoformat(),
                            "latest_snapshot_quantity": str(quantity),
                        },
                    )
                    db.add(position)
                    result.created += 1

        await db.flush()
        logger.info(
            "Reconciliation complete",
            user_id=str(user_id),
            created=result.created,
            updated=result.updated,
            disposed=result.disposed,
            skipped=result.skipped,
        )
        return result

    async def _find_broker_position(
        self, db: AsyncSession, user_id: UUID, broker_name: str, asset_identifier: str
    ) -> tuple[ManagedPosition | None, UUID | None]:
        """The position of an asset of a broker, and the securities account of that broker.

        Its positions are the ones made from its lists, whatever their account is called now, and the ones on an
        account named after it. A position that an earlier import attached to a cash account is updated where it
        is: a second one on a securities account would count the holding twice.
        """
        accounts = await list_user_accounts(db, user_id, account_types=(AccountType.ASSET,))
        is_cash = {a.id: (a.code or "").strip().upper() not in NON_CASH_ASSET_CODES for a in accounts if a.is_active}
        named = [a.id for a in accounts if a.name == broker_name]
        of_broker = or_(
            ManagedPosition.position_metadata["broker"].astext == broker_name, ManagedPosition.account_id.in_(named)
        )
        found = await db.scalars(
            select(ManagedPosition)
            .where(ManagedPosition.user_id == user_id, ManagedPosition.account_id.in_(is_cash), of_broker)
            .order_by(ManagedPosition.created_at, ManagedPosition.id)
        )
        # A position on a securities account comes first.
        positions = sorted(found, key=lambda position: is_cash[position.account_id])
        return (
            next((held for held in positions if held.asset_identifier == asset_identifier), None),
            next((held.account_id for held in positions if not is_cash[held.account_id]), None),
        )

    async def _get_or_create_broker_account(
        self, db: AsyncSession, user_id: UUID, broker_name: str, currency: str | None = None
    ) -> AccountLike:
        """Find or create an investment account for the broker.

        Only an account with an investment code is reused. A bank account of the same name is cash, so the
        broker gets its own account.

        A newly created account adopts the currency of the holding that triggered
        it (``currency``) rather than a hardcoded ``USD`` — a Hong Kong (HKD) or
        Singapore (SGD) brokerage must not be stamped as a USD account. Existing
        accounts keep their currency; ``USD`` remains the fallback when no
        snapshot currency is available.
        """

        return await account_service.get_or_create_named_account(
            db,
            user_id=user_id,
            name=broker_name,
            account_type=AccountType.ASSET,
            currency=normalize_currency_code(currency) or "USD",
            code="AUTO-ASSET",
            nature=AccountNature.LISTED_SECURITY,
            match_currency=False,
            only_codes=tuple(sorted(NON_CASH_ASSET_CODES)),
        )

    async def list_realized_lots(
        self,
        db: AsyncSession,
        *,
        user_id: UUID,
        ticker: str,
        limit: int,
        offset: int,
    ) -> Sequence[tuple[InvestmentTransaction, ManagedPosition | None]]:
        """List SELL lot transactions paired with their originating managed position."""
        result = await db.execute(
            select(InvestmentTransaction, ManagedPosition)
            .outerjoin(ManagedPosition, InvestmentTransaction.position_id == ManagedPosition.id)
            .where(
                InvestmentTransaction.user_id == user_id,
                InvestmentTransaction.transaction_type == InvestmentTransactionType.SELL,
                InvestmentTransaction.asset_identifier == ticker,
            )
            .order_by(InvestmentTransaction.transaction_date.desc(), InvestmentTransaction.id.desc())
            .offset(offset)
            .limit(limit)
        )
        return [(txn, pos) for txn, pos in result.all()]

    async def update_cost_basis_method(
        self,
        db: AsyncSession,
        *,
        user_id: UUID,
        ticker: str,
        cost_basis_method: CostBasisMethod,
    ) -> int:
        """Update cost_basis_method for all active managed positions matching a ticker."""
        positions = list(
            (
                await db.execute(
                    select(ManagedPosition).where(
                        ManagedPosition.user_id == user_id,
                        ManagedPosition.asset_identifier == ticker,
                        ManagedPosition.status == PositionStatus.ACTIVE,
                    )
                )
            )
            .scalars()
            .all()
        )
        for position in positions:
            position.cost_basis_method = cost_basis_method
        return len(positions)


async def cleanup_positions_after_snapshot_release(
    db: AsyncSession,
    *,
    user_id: UUID,
    affected_assets: Sequence[tuple[str, str | None]],
) -> int:
    """Reconcile or remove managed positions after statement snapshots are deleted or detached (#2962)."""
    if not affected_assets:
        return 0

    asset_names = {asset for asset, _broker in affected_assets}
    affected_keys = {(asset, (broker or "").strip().lower()) for asset, broker in affected_assets}
    affected_wildcard_assets = {asset for asset, broker in affected_assets if not (broker or "").strip()}

    positions = list(
        (
            await db.scalars(
                select(ManagedPosition).where(
                    ManagedPosition.user_id == user_id,
                    ManagedPosition.asset_identifier.in_(asset_names),
                )
            )
        ).all()
    )
    if not positions:
        return 0

    account_names = await list_account_names_by_ids(db, user_id=user_id, account_ids={p.account_id for p in positions})
    remaining_snapshots = await list_latest_atomic_positions_by_asset_broker(
        db,
        user_id,
        asset_identifiers=asset_names,
    )
    snap_by_key = {(snap.asset_identifier, (snap.broker or "").strip().lower()): snap for snap in remaining_snapshots}
    pos_ids = [pos.id for pos in positions]
    txns = list(
        (
            await db.scalars(
                select(InvestmentTransaction)
                .where(
                    InvestmentTransaction.user_id == user_id,
                    InvestmentTransaction.position_id.in_(pos_ids),
                )
                .order_by(InvestmentTransaction.transaction_date.asc(), InvestmentTransaction.created_at.asc())
            )
        ).all()
    )
    txns_by_pos: dict[UUID, list[InvestmentTransaction]] = {}
    for txn in txns:
        if txn.position_id is not None:
            txns_by_pos.setdefault(txn.position_id, []).append(txn)

    div_counts = {
        pid: cnt
        for pid, cnt in (
            await db.execute(
                select(DividendIncome.position_id, func.count())
                .where(DividendIncome.user_id == user_id, DividendIncome.position_id.in_(pos_ids))
                .group_by(DividendIncome.position_id)
            )
        ).all()
        if pid is not None
    }

    changed = 0
    for position in positions:
        meta_broker = str((position.position_metadata or {}).get("broker") or "").strip().lower()
        acct_broker = (account_names.get(position.account_id) or "").strip().lower()
        matches_affected = (
            position.asset_identifier in affected_wildcard_assets
            or (position.asset_identifier, meta_broker) in affected_keys
            or (position.asset_identifier, acct_broker) in affected_keys
        )
        if not matches_affected:
            continue

        snap = snap_by_key.get((position.asset_identifier, meta_broker)) or snap_by_key.get(
            (position.asset_identifier, acct_broker)
        )
        if snap is not None:
            snapshot_qty = Quantity(snap.quantity, ASSET_QUANTITY_UNIT).quantize()
            snapshot_ccy = _resolve_snapshot_currency(snap.currency, asset_identifier=snap.asset_identifier).code
            position.quantity = snap.quantity
            if position.currency != snapshot_ccy:
                position.cost_basis = None
            position.currency = snapshot_ccy
            position.position_metadata = {
                **(position.position_metadata or {}),
                "broker": snap.broker,
                "latest_snapshot_date": snap.snapshot_date.isoformat(),
                "latest_snapshot_quantity": str(snap.quantity),
            }
            if snapshot_qty.is_zero():
                position.status = PositionStatus.DISPOSED
                position.disposal_date = snap.snapshot_date
            else:
                position.status = PositionStatus.ACTIVE
                position.disposal_date = None
            changed += 1
            continue

        pos_txns = txns_by_pos.get(position.id, [])
        if not pos_txns and div_counts.get(position.id, 0) == 0:
            await db.delete(position)
            changed += 1
            continue

        net_qty = Decimal("0")
        net_cost = Decimal("0.00")
        last_trade_date = position.acquisition_date
        for txn in pos_txns:
            if txn.transaction_type == InvestmentTransactionType.BUY:
                net_qty += Decimal(txn.quantity or 0)
                net_cost += Decimal(txn.cost_basis or 0)
                last_trade_date = txn.transaction_date
            elif txn.transaction_type == InvestmentTransactionType.SELL:
                net_qty -= Decimal(txn.quantity or 0)
                net_cost -= Decimal(txn.cost_basis or 0)
                last_trade_date = txn.transaction_date
        quantized_qty = Quantity(max(net_qty, Decimal("0")), ASSET_QUANTITY_UNIT).quantize()
        position.quantity = quantized_qty.value
        position.cost_basis = (
            max(net_cost, Decimal("0.00"))
            if any(t.transaction_type == InvestmentTransactionType.BUY for t in pos_txns)
            else None
        )
        meta = dict(position.position_metadata or {})
        meta.pop("latest_snapshot_date", None)
        meta.pop("latest_snapshot_quantity", None)
        position.position_metadata = meta or None
        if quantized_qty.is_zero():
            position.status = PositionStatus.DISPOSED
            position.disposal_date = last_trade_date
        else:
            position.status = PositionStatus.ACTIVE
            position.disposal_date = None
        changed += 1

    if changed:
        await db.flush()
    return changed
