"""Persistence for reconciliation-owned transfer-pair decisions."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import Select, delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import Currency, InvalidCurrencyError
from src.extraction import (
    TransactionDirection,
    get_atomic_transactions_by_ids,
    list_user_atomic_transaction_ids,
)
from src.ledger import TransferPair, settle_fx_transfer_pair
from src.reconciliation.orm.reconciliation import (
    DispositionKind,
    ReconciliationMatch,
    ReconciliationMatchJournalEntry,
    ReconciliationStatus,
    ReconciliationTransferPair,
    ReconciliationTransferPairLeg,
    TransferPairDecision,
    TransferPairLegRole,
    TransferPairReviewState,
)


class InvalidTransferPairError(ValueError):
    """Candidate violates the reconciliation transfer-pair aggregate."""


def _current_transfer_leg_clauses():
    return (
        ReconciliationMatch.disposition_kind == DispositionKind.TRANSFER_LEG,
        ReconciliationMatch.status != ReconciliationStatus.SUPERSEDED,
        ReconciliationMatch.superseded_by_id.is_(None),
    )


async def persist_transfer_pairs(
    db: AsyncSession,
    pairs: Sequence[TransferPair],
    *,
    decision: TransferPairDecision = TransferPairDecision.AUTO_PAIRED,
    base_currency: str | None = None,
) -> list[ReconciliationTransferPair]:
    """Persist discovered ledger pairs (same- or cross-currency via 1199) and settle FX variance."""
    if not pairs:
        return []

    entry_ids = {eid for p in pairs for eid in (p.out_entry.id, p.in_entry.id)}
    rows = (
        await db.execute(
            select(
                ReconciliationMatchJournalEntry.journal_entry_id,
                ReconciliationMatch,
            )
            .join(ReconciliationMatch, ReconciliationMatch.id == ReconciliationMatchJournalEntry.match_id)
            .where(ReconciliationMatchJournalEntry.journal_entry_id.in_(entry_ids), *_current_transfer_leg_clauses())
        )
    ).all()
    txns_by_id = await get_atomic_transactions_by_ids(
        db, [disp.atomic_txn_id for _, disp in rows if disp.atomic_txn_id is not None]
    )
    by_entry = {
        eid: (disp, txn.user_id, txn.direction, txn.currency)
        for eid, disp in rows
        if (txn := txns_by_id.get(disp.atomic_txn_id)) is not None
    }
    persisted: list[ReconciliationTransferPair] = []

    for pair in pairs:
        out_leg, in_leg = by_entry.get(pair.out_entry.id), by_entry.get(pair.in_entry.id)
        if out_leg is None or in_leg is None:
            continue
        out_disp, out_user_id, out_direction, out_ccy = out_leg
        in_disp, in_user_id, in_direction, in_ccy = in_leg
        try:
            Currency.of(out_ccy)
            Currency.of(in_ccy)
        except InvalidCurrencyError as exc:
            raise InvalidTransferPairError("Transfer pair legs require valid ISO-4217 currencies") from exc
        if (
            pair.out_entry.id == pair.in_entry.id
            or pair.out_entry.user_id != out_user_id
            or pair.in_entry.user_id != in_user_id
            or out_user_id != in_user_id
            or out_direction != TransactionDirection.OUT
            or in_direction != TransactionDirection.IN
        ):
            raise InvalidTransferPairError(
                "Transfer pair legs must be distinct, tenant-consistent, and opposite-direction"
            )
        pair_id = uuid4()
        now = datetime.now(UTC)
        persisted_pair = ReconciliationTransferPair(
            id=pair_id,
            decision=decision,
            review_state=TransferPairReviewState.PAIRED,
            confidence=pair.confidence,
            score_breakdown=pair.score_breakdown,
            version=1,
            created_at=now,
            updated_at=now,
        )
        await _delete_broken_pairs(db, (out_disp.id, in_disp.id))
        try:
            async with db.begin_nested():
                db.add_all(
                    [
                        persisted_pair,
                        ReconciliationTransferPairLeg(
                            pair_id=pair_id, role=TransferPairLegRole.OUT, disposition_id=out_disp.id
                        ),
                        ReconciliationTransferPairLeg(
                            pair_id=pair_id, role=TransferPairLegRole.IN, disposition_id=in_disp.id
                        ),
                    ]
                )
                await db.flush()
        except IntegrityError:
            continue
        await settle_fx_transfer_pair(
            db,
            user_id=out_user_id,
            out_entry_id=pair.out_entry.id,
            in_entry_id=pair.in_entry.id,
            base_currency=base_currency,
        )
        persisted.append(persisted_pair)
    return persisted


def _current_pair_ids() -> Select[tuple[UUID]]:
    return (
        select(ReconciliationTransferPairLeg.pair_id)
        .join(ReconciliationMatch, ReconciliationMatch.id == ReconciliationTransferPairLeg.disposition_id)
        .where(
            ReconciliationMatch.status != ReconciliationStatus.SUPERSEDED,
            ReconciliationMatch.superseded_by_id.is_(None),
        )
        .group_by(ReconciliationTransferPairLeg.pair_id)
        .having(func.count() == 2)
    )


async def _delete_broken_pairs(db: AsyncSession, disposition_ids: Sequence[UUID]) -> None:
    """Delete the pairs of these legs whose other leg was superseded: a leg can be in one pair only."""
    broken = list(
        await db.scalars(
            select(ReconciliationTransferPairLeg.pair_id).where(
                ReconciliationTransferPairLeg.disposition_id.in_(disposition_ids),
                ReconciliationTransferPairLeg.pair_id.not_in(_current_pair_ids()),
            )
        )
    )
    if broken:
        await db.execute(delete(ReconciliationTransferPairLeg).where(ReconciliationTransferPairLeg.pair_id.in_(broken)))
        await db.execute(delete(ReconciliationTransferPair).where(ReconciliationTransferPair.id.in_(broken)))


async def paired_transfer_entry_ids(db: AsyncSession, *, user_id: UUID) -> set[UUID]:
    user_txn_ids = await list_user_atomic_transaction_ids(db, user_id)
    if not user_txn_ids:
        return set()
    result = await db.execute(
        select(ReconciliationMatchJournalEntry.journal_entry_id)
        .join(ReconciliationMatch, ReconciliationMatch.id == ReconciliationMatchJournalEntry.match_id)
        .join(ReconciliationTransferPairLeg, ReconciliationTransferPairLeg.disposition_id == ReconciliationMatch.id)
        .join(ReconciliationTransferPair, ReconciliationTransferPair.id == ReconciliationTransferPairLeg.pair_id)
        .where(
            ReconciliationMatch.atomic_txn_id.in_(user_txn_ids),
            *_current_transfer_leg_clauses(),
            ReconciliationTransferPair.review_state == TransferPairReviewState.PAIRED,
            ReconciliationTransferPair.id.in_(_current_pair_ids()),
        )
    )
    return set(result.scalars().all())


__all__ = [
    "InvalidTransferPairError",
    "paired_transfer_entry_ids",
    "persist_transfer_pairs",
]
