"""Transfer-detection phase for reconciliation matching."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction import AtomicTransactionView, resolve_custody_account_id_for_transaction
from src.ledger import (
    ProcessingCurrencyConflictError,
    TransferAccountCurrencyMismatchError,
    create_transfer_in_entry,
    create_transfer_out_entry,
    mark_journal_entry_reconciled,
)
from src.observability import get_logger
from src.platform import require_base_currency
from src.pricing import PricingError, get_exchange_rate
from src.reconciliation.base import ReconciliationRepository, detect_transfer_pattern
from src.reconciliation.orm.reconciliation import DispositionKind, ReconciliationMatch, ReconciliationStatus

logger = get_logger(__name__)


async def run_transfer_detection_phase(
    db: AsyncSession,
    *,
    transactions: list[AtomicTransactionView],
    matched_txn_ids: set[UUID],
    repository: ReconciliationRepository,
    user_id: UUID,
    base_currency: str | None = None,
) -> list[ReconciliationMatch]:
    """Materialize transfer fallback only after normal candidates are exhausted."""
    created_matches: list[ReconciliationMatch] = []
    resolved_base_currency = require_base_currency(base_currency)
    for txn in transactions:
        if txn.id in matched_txn_ids or not detect_transfer_pattern(txn.description):
            continue
        txn_ccy = (txn.currency or "").strip().upper()
        if not txn_ccy:
            continue
        fx_rate: Decimal | None = None
        if txn_ccy != resolved_base_currency:
            try:
                fx_rate = await get_exchange_rate(db, txn_ccy, resolved_base_currency, txn.txn_date, lazy_load=True)
            except PricingError as exc:
                logger.info(
                    "Transfer detected in foreign currency without FX rate - skipping Processing entry",
                    txn_id=str(txn.id),
                    txn_currency=txn_ccy,
                    base_currency=resolved_base_currency,
                    error=str(exc),
                )
                continue

        try:
            existing = await repository.claim_transaction(txn.id)
            if existing:
                logger.warning(
                    "Transfer already matched - skipping duplicate match creation",
                    txn_id=str(txn.id),
                    existing_match_id=str(existing.id),
                )
                matched_txn_ids.add(txn.id)
                continue
            if await repository.was_released_by_void(txn.id):
                continue  # only a person's decision posts a row that a void released

            source_account_id = await resolve_custody_account_id_for_transaction(
                db, txn, user_id=user_id, create_if_missing=True
            )
            if source_account_id is None:
                logger.warning(
                    "Transfer detected but source statement has no linked account - skipping Processing entry",
                    txn_id=str(txn.id),
                )
                continue

            if txn.direction in ("OUT", "IN"):
                match = await post_transfer_leg(
                    db,
                    repository=repository,
                    user_id=user_id,
                    txn=txn,
                    custody_account_id=source_account_id,
                    status=ReconciliationStatus.AUTO_ACCEPTED,
                    match_score=100,
                    base_currency=resolved_base_currency,
                    fx_rate=fx_rate,
                )
                matched_txn_ids.add(txn.id)
                created_matches.append(match)
        except ProcessingCurrencyConflictError:
            raise
        except TransferAccountCurrencyMismatchError as exc:
            logger.info(
                "Transfer candidate requires an FX-aware posting path",
                txn_id=str(txn.id),
                direction=txn.direction,
                error=str(exc),
            )
        except Exception as exc:
            logger.exception(
                "Transfer detection failed; propagating to transaction owner",
                txn_id=str(txn.id),
                direction=txn.direction,
                error=str(exc),
            )
            raise
    if created_matches:
        logger.info(
            "Transfer detection phase finished", created_matches_count=len(created_matches), user_id=str(user_id)
        )
    return created_matches


async def post_transfer_leg(
    db: AsyncSession,
    *,
    repository: ReconciliationRepository,
    user_id: UUID,
    txn: AtomicTransactionView,
    custody_account_id: UUID,
    status: ReconciliationStatus,
    match_score: int,
    extra_breakdown: dict[str, float | str] | None = None,
    base_currency: str | None = None,
    fx_rate: Decimal | None = None,
) -> ReconciliationMatch:
    """Post one Processing leg for a statement transaction and record it as a transfer-leg match."""
    is_out = txn.direction == "OUT"
    leg_key = "transfer_out" if is_out else "transfer_in"
    transfer_entry = (
        await create_transfer_out_entry(
            db=db,
            user_id=user_id,
            source_account_id=custody_account_id,
            amount=txn.amount,
            txn_date=txn.txn_date,
            description=txn.description,
            currency=txn.currency,
            source_id=txn.id,
            base_currency=base_currency,
            fx_rate=fx_rate,
        )
        if is_out
        else await create_transfer_in_entry(
            db=db,
            user_id=user_id,
            dest_account_id=custody_account_id,
            amount=txn.amount,
            txn_date=txn.txn_date,
            description=txn.description,
            currency=txn.currency,
            source_id=txn.id,
            base_currency=base_currency,
            fx_rate=fx_rate,
        )
    )
    match = ReconciliationMatch(
        atomic_txn_id=txn.id,
        journal_entry_ids=[str(transfer_entry.id)],
        match_score=match_score,
        score_breakdown={leg_key: 100.0, **(extra_breakdown or {})},
        status=status,
        disposition_kind=DispositionKind.TRANSFER_LEG,
    )
    await repository.add_match(match)
    mark_journal_entry_reconciled(transfer_entry)
    return match
