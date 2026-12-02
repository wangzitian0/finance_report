"""Brokerage position snapshot import into AtomicPosition and ManagedPosition reconciliation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, NoReturn, Protocol, cast
from uuid import UUID

from sqlalchemy import Numeric, String, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import text_digest
from src.audit.money import Currency, InvalidCurrencyError
from src.extraction import (
    AtomicPosition,
    BrokerageImportRejectedError,
    BrokeragePositionSnapshot,
    detect_broker,
    parse_brokerage_positions,
)
from src.ledger import Account, AccountType

BROKERAGE_SNAPSHOT_DATE_MISSING = "brokerage_snapshot_date_missing"
BROKERAGE_POSITION_OUT_OF_RANGE = "brokerage_position_out_of_range"

_NON_ISO_BROKER_CURRENCIES: dict[str, str] = {"CNH": "the offshore renminbi"}
_DOCUMENT_EXTENSIONS = frozenset({".pdf", ".png", ".jpg", ".jpeg"})


class PositionReconcileOutcome(Protocol):
    """Duck-typed reconcile summary matching ``ReconcileResult``."""

    created: int
    updated: int
    disposed: int
    skipped: int


@dataclass(frozen=True)
class BrokerageImportResult:
    """Result of importing brokerage positions."""

    broker: str
    parsed_positions: int
    created_atomic_positions: int
    existing_atomic_positions: int
    reconcile_created: int
    reconcile_updated: int
    reconcile_disposed: int
    skipped: int
    account_id: UUID | None = None


def _unpriceable_currency_reason(code: str) -> str:
    """Explain a non-ISO-4217 currency rejection and user remedy (#2649)."""
    known = _NON_ISO_BROKER_CURRENCIES.get(code)
    name = f"{code!r} ({known})" if known else repr(code)
    return (
        f"the currency {name} is not an ISO-4217 code. The app converts and prices only ISO-4217 "
        "currencies, and it has no FX rate for this code. Restate the amounts in an ISO-4217 currency "
        f"{'(for example CNY) ' if code == 'CNH' else ''}or in the account currency, then import again."
    )


def _undated_remedy(filename: str | None) -> str:
    """Return source-type-specific remedy when positions carry no as-of date (#2649)."""
    extension = Path(filename).suffix.lower() if filename else ""
    if extension == ".csv":
        return "The CSV import does not read a date column. Upload the broker statement PDF that shows the as-of date."
    if extension in _DOCUMENT_EXTENSIONS:
        return (
            "The parser did not read a statement date from this document. Retry the parse, "
            "or upload a statement page that shows the as-of date."
        )
    return "Give the source a statement period_end or a snapshot_date for each position, then import again."


def _storable_snapshots(snapshots: list[BrokeragePositionSnapshot]) -> list[BrokeragePositionSnapshot]:
    """Validate and round snapshots against ``AtomicPosition`` column limits (#2649)."""
    columns = AtomicPosition.__table__.c
    storable: list[BrokeragePositionSnapshot] = []
    for snapshot in snapshots:
        label = snapshot.asset_identifier[:40]

        def reject(reason: str, label: str = label) -> NoReturn:
            raise BrokerageImportRejectedError(BROKERAGE_POSITION_OUT_OF_RANGE, f"Position {label!r}: {reason}")

        for field in ("asset_identifier", "broker", "currency", "sector", "geography"):
            text = getattr(snapshot, field)
            limit = cast(String, columns[field].type).length
            if text is not None and "\x00" in text:
                reject(f"the {field} contains a NUL character.")
            if text is not None and limit is not None and len(text) > limit:
                reject(f"the {field} has {len(text)} characters. The limit is {limit}.")
        try:
            Currency(snapshot.currency)
        except InvalidCurrencyError:
            reject(_unpriceable_currency_reason(snapshot.currency))
        rounded: dict[str, Decimal] = {}
        for field in ("quantity", "market_value", "cost_basis", "unit_cost"):
            amount = getattr(snapshot, field)
            if amount is None:
                continue
            numeric = cast(Numeric, columns[field].type)
            if numeric.precision is None or numeric.scale is None:
                continue
            integer_digits = numeric.precision - numeric.scale
            try:
                rounded[field] = amount.quantize(Decimal(1).scaleb(-numeric.scale), rounding=ROUND_HALF_UP)
            except InvalidOperation:
                reject(f"the {field} {amount} is out of range.")
            if abs(rounded[field]) >= Decimal(10) ** integer_digits:
                reject(
                    f"the {field} {amount} is out of range. "
                    f"The limit is {integer_digits} digits before the decimal point."
                )
        storable.append(
            replace(
                snapshot,
                quantity=rounded.get("quantity", snapshot.quantity),
                market_value=rounded.get("market_value", snapshot.market_value),
                cost_basis=rounded.get("cost_basis", snapshot.cost_basis),
                unit_cost=rounded.get("unit_cost", snapshot.unit_cost),
            )
        )
    return storable


def _dedup_hash(user_id: UUID, snapshot: BrokeragePositionSnapshot) -> str:
    if snapshot.snapshot_date is None:
        raise ValueError("Brokerage position snapshot date is required for import")
    return text_digest(
        "|".join([str(user_id), snapshot.snapshot_date.isoformat(), snapshot.asset_identifier, snapshot.broker])
    )


class BrokeragePositionImportService:
    """Import parsed brokerage positions into AtomicPosition then reconcile."""

    def __init__(
        self,
        *,
        position_reconciler: Callable[[AsyncSession, UUID], Awaitable[PositionReconcileOutcome]] | None = None,
    ) -> None:
        self._position_reconciler = position_reconciler

    async def import_positions(
        self,
        db: AsyncSession,
        *,
        user_id: UUID,
        payload: dict[str, Any],
        filename: str | None = None,
        source_document_id: str | None = None,
        reconcile: bool = True,
        position_reconciler: Callable[[AsyncSession, UUID], Awaitable[PositionReconcileOutcome]] | None = None,
    ) -> BrokerageImportResult:
        """Persist extracted brokerage positions as AtomicPositions and reconcile ManagedPositions."""
        snapshots = parse_brokerage_positions(payload, filename=filename)
        if source_document_id is not None:
            if "\x00" in source_document_id:
                raise BrokerageImportRejectedError(
                    BROKERAGE_POSITION_OUT_OF_RANGE,
                    "The source_document_id contains a NUL character.",
                )
            if len(source_document_id) > 255:
                raise BrokerageImportRejectedError(
                    BROKERAGE_POSITION_OUT_OF_RANGE,
                    f"The source_document_id has {len(source_document_id)} characters. The limit is 255.",
                )
        undated = sum(1 for snapshot in snapshots if snapshot.snapshot_date is None)
        if undated:
            raise BrokerageImportRejectedError(
                BROKERAGE_SNAPSHOT_DATE_MISSING,
                f"The positions source does not state an as-of date for {undated} of "
                f"{len(snapshots)} positions. The import needs the date that the source states. "
                f"{_undated_remedy(filename)}",
            )
        snapshots = _storable_snapshots(snapshots)
        reconciler = position_reconciler or self._position_reconciler
        if reconcile and snapshots and reconciler is None:
            raise RuntimeError("BrokeragePositionImportService requires position_reconciler when reconcile=True.")
        created = 0
        existing = 0
        broker = (
            snapshots[0].broker if snapshots else detect_broker(filename=filename, institution=None, text=str(payload))
        )

        for snapshot in snapshots:
            insert_result = await db.execute(
                postgresql_insert(AtomicPosition)
                .values(
                    user_id=user_id,
                    snapshot_date=snapshot.snapshot_date,
                    asset_identifier=snapshot.asset_identifier,
                    broker=snapshot.broker,
                    quantity=snapshot.quantity,
                    market_value=snapshot.market_value,
                    cost_basis=snapshot.cost_basis,
                    unit_cost=snapshot.unit_cost,
                    currency=snapshot.currency,
                    asset_type=snapshot.asset_type,
                    sector=snapshot.sector,
                    geography=snapshot.geography,
                    dedup_hash=_dedup_hash(user_id, snapshot),
                    source_documents={
                        "documents": [
                            {
                                "doc_id": source_document_id,
                                "doc_type": "brokerage_statement",
                                "broker": snapshot.broker,
                            }
                        ]
                    },
                )
                .on_conflict_do_nothing(constraint="uq_atomic_positions_user_dedup_hash")
                .returning(AtomicPosition.id)
            )
            if insert_result.scalar_one_or_none() is None:
                existing += 1
            else:
                created += 1

        reconcile_result = await reconciler(db, user_id) if reconcile and snapshots and reconciler is not None else None

        account_id: UUID | None = None
        brokers = {snapshot.broker for snapshot in snapshots}
        if reconcile_result is not None and len(brokers) == 1:
            (single_broker,) = brokers
            account_id = await db.scalar(
                select(Account.id)
                .where(Account.user_id == user_id)
                .where(Account.name == single_broker)
                .where(Account.type == AccountType.ASSET)
            )

        return BrokerageImportResult(
            broker=broker,
            parsed_positions=len(snapshots),
            created_atomic_positions=created,
            existing_atomic_positions=existing,
            reconcile_created=reconcile_result.created if reconcile_result else 0,
            reconcile_updated=reconcile_result.updated if reconcile_result else 0,
            reconcile_disposed=reconcile_result.disposed if reconcile_result else 0,
            skipped=reconcile_result.skipped if reconcile_result else 0,
            account_id=account_id,
        )
