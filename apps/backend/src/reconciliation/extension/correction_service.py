"""Correction service for the classification feedback learning loop."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
import re
from uuid import UUID

from sqlalchemy import desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction import (
    AtomicTransactionView,
    BankStatementStatus,
    StatementSummaryView,
    find_statement_for_document_ids,
    get_atomic_transactions_by_ids,
    get_owned_atomic_transaction,
    list_atomic_txn_source_document_ids,
    list_user_atomic_transaction_ids,
    lock_atomic_transaction,
    rows_on_several_statements,
)
from src.ledger import (
    JournalEntryLike,
    JournalEntryStatus,
    get_owned_account_or_none,
    is_taken_back_as_a_repeat,
    list_non_void_entry_ids_for_transaction,
    list_owned_journal_entries_by_ids,
    void_journal_entry,
    void_linked_fx_settlement_entries,
)
from src.observability import get_logger
from src.platform import ResourceNotFoundError
from src.reconciliation.base.classification_vocabulary import ClassificationStatus
from src.reconciliation.base.errors import SharedEntryCorrectionError
from src.reconciliation.base.types import ReconciliationStatus
from src.reconciliation.extension.reviewed_disposition import (
    ReviewedDispositionCommand,
    ReviewedDispositionDependencies,
    ReviewedSplitCommand,
    submit_reviewed_disposition,
)
from src.reconciliation.extension.transfer_pairs import current_transfer_leg_clauses
from src.reconciliation.orm.ai_feedback import AiFeedback
from src.reconciliation.orm.classification import TransactionClassification
from src.reconciliation.orm.correction import CorrectionLog
from src.reconciliation.orm.reconciliation import ReconciliationMatch, ReconciliationMatchJournalEntry

logger = get_logger(__name__)


async def _resolve_statement_for_transaction(
    db: AsyncSession,
    *,
    user_id: UUID,
    txn: AtomicTransactionView,
    for_update: bool = False,
) -> StatementSummaryView | None:
    """Resolve the parent StatementSummary for an AtomicTransaction."""
    doc_ids = await list_atomic_txn_source_document_ids(db, txn)
    return await find_statement_for_document_ids(db, user_id, doc_ids, for_update=for_update)


async def _refuse_to_void_more_than_the_row(db: AsyncSession, *, user_id: UUID, transaction_id: UUID) -> None:
    """Refuse a correction that would void an entry which one category cannot replace.

    The correction voids the entries of the row and the entries that its match holds, then posts this row alone to one
    counter account. That loses the other accounts of a split entry, and it takes away the other side of an entry that
    is also another statement row: the row it was posted from, or a row that a match holds it for.
    """
    entry_ids = set(await list_non_void_entry_ids_for_transaction(db, user_id=user_id, transaction_id=transaction_id))
    live = (
        ReconciliationMatch.status.notin_((ReconciliationStatus.REJECTED, ReconciliationStatus.SUPERSEDED)),
        ReconciliationMatch.superseded_by_id.is_(None),
    )
    matched = await db.scalars(
        select(ReconciliationMatch.journal_entry_ids).where(ReconciliationMatch.atomic_txn_id == transaction_id, *live)
    )
    entry_ids.update(UUID(entry_id) for held in matched for entry_id in held or [])
    entries = [
        entry
        for entry in await list_owned_journal_entries_by_ids(
            db, user_id=user_id, entry_ids=entry_ids, include_lines=True
        )
        if entry.status != JournalEntryStatus.VOID
    ]
    held_by_another_row = await db.scalar(
        select(ReconciliationMatch.id)
        .join(ReconciliationMatchJournalEntry, ReconciliationMatchJournalEntry.match_id == ReconciliationMatch.id)
        .where(
            ReconciliationMatchJournalEntry.journal_entry_id.in_([entry.id for entry in entries]),
            ReconciliationMatch.atomic_txn_id != transaction_id,
            *live,
        )
        .limit(1)
    )
    # A source id can also name something that is not a row (a trade); voiding that entry here is no better.
    posted_from_something_else = any(entry.source_id not in (None, transaction_id) for entry in entries)
    if held_by_another_row or posted_from_something_else or any(len(entry.lines) > 2 for entry in entries):
        raise SharedEntryCorrectionError(
            "One category cannot replace the journal entry of this transaction: the entry is split over several "
            "accounts, or it also records something else, such as a row of another statement. Void the entry in the "
            "journal, then decide this transaction again."
        )


async def _void_the_entries_of_a_row(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
    reason: str,
    supersede_transfer_legs: Callable[[AsyncSession, UUID, UUID, str], Awaitable[None]] | None,
) -> None:
    """Take what the books have for a row out of them, so that the row can be booked as a person says."""
    voided_ids: list[UUID] = []
    for entry_id in await list_non_void_entry_ids_for_transaction(db, user_id=user_id, transaction_id=transaction_id):
        await void_journal_entry(db, entry_id, reason=reason, user_id=user_id, allow_reconciled=True)
        voided_ids.append(entry_id)
    if voided_ids:
        await void_linked_fx_settlement_entries(db, user_id=user_id, voided_entry_ids=voided_ids, reason=reason)
    if supersede_transfer_legs is not None:
        await supersede_transfer_legs(db, user_id, transaction_id, reason)


async def decide_row(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
    command: ReviewedDispositionCommand | ReviewedSplitCommand,
    dependencies: ReviewedDispositionDependencies,
    base_currency: str,
    supersede_transfer_legs: Callable[[AsyncSession, UUID, UUID, str], Awaitable[None]],
    settle: Callable[[AsyncSession, UUID, str], Awaitable[None]],
) -> JournalEntryLike:
    """Book a row to the account, or the accounts, that a person names.

    A row of an approved statement is in the books already. What the person says takes the place of that entry, under
    the same limits as a corrected category.
    """
    txn = await get_owned_atomic_transaction(db, transaction_id, user_id)
    if txn is None:
        raise ResourceNotFoundError("Transaction not found")
    statement = await _resolve_statement_for_transaction(db, user_id=user_id, txn=txn, for_update=True)

    async def take_the_booked_entry_out() -> None:
        await _refuse_to_void_more_than_the_row(db, user_id=user_id, transaction_id=transaction_id)
        await _void_the_entries_of_a_row(
            db,
            user_id=user_id,
            transaction_id=transaction_id,
            reason="A person named the other side",
            supersede_transfer_legs=supersede_transfer_legs,
        )

    is_booked = statement is not None and statement.status == BankStatementStatus.APPROVED
    entry = await submit_reviewed_disposition(
        db,
        transaction_id=transaction_id,
        user_id=user_id,
        command=command,
        dependencies=dependencies,
        base_currency=base_currency,
        make_room=take_the_booked_entry_out if is_booked else None,
    )
    await settle(db, user_id, base_currency)
    await _refuse_a_category_that_the_books_took_back(db, user_id=user_id, transaction_id=transaction_id)
    return entry


async def _is_taken_back(db: AsyncSession, *, user_id: UUID, transaction_id: UUID) -> bool | None:
    """Whether the books took back an entry of the row. ``None`` when the row has no entry."""
    entry_ids = await list_non_void_entry_ids_for_transaction(db, user_id=user_id, transaction_id=transaction_id)
    if not entry_ids:
        return None
    return any([await is_taken_back_as_a_repeat(db, user_id=user_id, entry_id=entry_id) for entry_id in entry_ids])


async def _refuse_a_category_that_the_books_took_back(db: AsyncSession, *, user_id: UUID, transaction_id: UUID) -> None:
    """Refuse a correction that changes nothing, because another entry stands for the event.

    Another statement of the account lists this row too. What a person says last of one of the two rows counts, unless
    a match holds the event: the entry that a person typed in for it, or one that is a row of another account as well.
    That the row is a transfer is no change to refuse when the entry of the other statement stands: that entry has the
    other side already, or it stays because of what the person said.
    """
    if not await _is_taken_back(db, user_id=user_id, transaction_id=transaction_id):
        return
    is_a_transfer = await db.scalar(
        select(ReconciliationMatch.id)
        .where(ReconciliationMatch.atomic_txn_id == transaction_id, *current_transfer_leg_clauses())
        .limit(1)
    )
    if is_a_transfer is not None:
        for group in await rows_on_several_statements(db, user_id):
            if transaction_id not in (row_ids := {row_id for ids in group.row_ids_by_statement for row_id in ids}):
                continue
            for row_id in row_ids - {transaction_id}:
                if await _is_taken_back(db, user_id=user_id, transaction_id=row_id) is False:
                    return
    raise SharedEntryCorrectionError(
        "Another statement of this account lists this transaction too, and one journal entry stands for both. "
        "A person typed that entry in, or it is also a row of another account, such as a payment on the bill "
        "of a card. Void that entry in the journal, then decide this transaction again."
    )


async def record_correction(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
    corrected_category: str,
    corrected_account_id: UUID | None = None,
    supersede_transfer_legs: Callable[[AsyncSession, UUID, UUID, str], Awaitable[None]] | None = None,
    repost_approved_statement: (
        Callable[[AsyncSession, StatementSummaryView, UUID, list[AtomicTransactionView]], Awaitable[None]] | None
    ) = None,
) -> CorrectionLog:
    """Record a user correction to a transaction category.

    Categories are no longer pre-suggested at extraction time, so
    ``original_category`` is left unset and only the user-corrected
    category is recorded.
    """
    txn = await get_owned_atomic_transaction(db, transaction_id, user_id)
    if not txn:
        raise ResourceNotFoundError(f"Transaction {transaction_id} not found")

    if corrected_account_id is not None:
        if await get_owned_account_or_none(db, user_id=user_id, account_id=corrected_account_id) is None:
            raise ResourceNotFoundError(f"Account {corrected_account_id} not found")

    # Lock StatementSummary -> AtomicTransaction -> ClassificationRule/TransactionClassification -> Account (#3055).
    statement = await _resolve_statement_for_transaction(db, user_id=user_id, txn=txn, for_update=True)
    await lock_atomic_transaction(db, transaction_id, user_id=user_id)
    # Before any change: a refused correction leaves no trace.
    if statement is not None and statement.status == BankStatementStatus.APPROVED:
        await _refuse_to_void_more_than_the_row(db, user_id=user_id, transaction_id=transaction_id)

    from src.reconciliation.extension.transaction_classification import (
        apply_user_transaction_correction,
        parse_corrected_category,
    )

    canonical_category = parse_corrected_category({"category": corrected_category}).value
    original_category, resolved_account_id = await apply_user_transaction_correction(
        db,
        user_id=user_id,
        txn=txn,
        corrected_category=canonical_category,
        corrected_account_id=corrected_account_id,
    )

    if corrected_account_id is not None:
        await get_owned_account_or_none(
            db,
            user_id=user_id,
            account_id=corrected_account_id,
            for_key_share=True,
        )

    correction = CorrectionLog(
        user_id=user_id,
        transaction_id=transaction_id,
        original_category=original_category,
        corrected_category=canonical_category,
        corrected_account_id=resolved_account_id,
        transaction_description=txn.description,
    )
    db.add(correction)
    await db.flush()

    # Reclassify posted entry / supersede transfer legs and repost if statement is approved (#2423)
    if statement is not None and statement.status == BankStatementStatus.APPROVED:
        await _void_the_entries_of_a_row(
            db,
            user_id=user_id,
            transaction_id=txn.id,
            reason=f"Category corrected to {corrected_category}",
            supersede_transfer_legs=supersede_transfer_legs,
        )
        if repost_approved_statement is not None:
            await repost_approved_statement(db, statement, user_id, [txn])
        await _refuse_a_category_that_the_books_took_back(db, user_id=user_id, transaction_id=txn.id)

    logger.info(
        "Correction recorded",
        user_id=str(user_id),
        transaction_id=str(transaction_id),
        corrected=corrected_category,
    )

    return correction


_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")


def _normalize_desc(text: str | None) -> str:
    return " ".join((text or "").strip().casefold().split())


def _desc_tokens(text: str | None) -> set[str]:
    norm = _normalize_desc(text)
    tokens: set[str] = {tok for tok in norm.split() if len(tok) >= 2}
    for run in _CJK_RUN_RE.findall(norm):
        if len(run) == 1:
            tokens.add(run)
        else:
            for idx in range(len(run) - 1):
                tokens.add(run[idx : idx + 2])
    return tokens


@dataclass(frozen=True, slots=True)
class ExactCorrectionPrior:
    """Exact confirmed user correction prior matched by (normalized_description, direction)."""

    category: str
    corrected_account_id: UUID | None = None


async def lookup_exact_correction_priors(
    db: AsyncSession,
    *,
    user_id: UUID,
    rows: Sequence[tuple[str, str]],
) -> dict[tuple[str, str], ExactCorrectionPrior]:
    """Return latest confirmed user CorrectionLog decision for exact (normalized_description, direction) keys."""
    normalized_targets = {(_normalize_desc(desc), direction) for desc, direction in rows if _normalize_desc(desc)}
    if not normalized_targets:
        return {}

    target_descs = {desc for desc, _ in normalized_targets}
    corr_rows = (
        await db.execute(
            select(
                CorrectionLog.transaction_id,
                CorrectionLog.corrected_category,
                CorrectionLog.corrected_account_id,
                CorrectionLog.transaction_description,
            )
            .where(CorrectionLog.user_id == user_id)
            .order_by(desc(CorrectionLog.created_at), desc(CorrectionLog.id))
            .limit(500)
        )
    ).all()
    if not corr_rows:
        return {}

    matching_rows = [row for row in corr_rows if _normalize_desc(row.transaction_description) in target_descs]
    if not matching_rows:
        return {}

    txn_ids = {row.transaction_id for row in matching_rows if row.transaction_id is not None}
    txns_by_id = await get_atomic_transactions_by_ids(db, txn_ids, user_id=user_id) if txn_ids else {}

    priors: dict[tuple[str, str], ExactCorrectionPrior] = {}
    for row in matching_rows:
        norm_desc = _normalize_desc(row.transaction_description)
        category = str(row.corrected_category or "").strip()
        if not norm_desc or not category:
            continue
        txn = txns_by_id.get(row.transaction_id) if row.transaction_id is not None else None
        raw_dir = txn.direction if txn is not None else None
        dir_str = raw_dir.value if raw_dir is not None and hasattr(raw_dir, "value") else None
        if dir_str is not None:
            key = (norm_desc, dir_str)
            if key in normalized_targets and key not in priors:
                priors[key] = ExactCorrectionPrior(
                    category=category,
                    corrected_account_id=row.corrected_account_id,
                )
        else:
            for target_desc, target_dir in normalized_targets:
                if target_desc == norm_desc and (target_desc, target_dir) not in priors:
                    priors[(target_desc, target_dir)] = ExactCorrectionPrior(
                        category=category,
                        corrected_account_id=row.corrected_account_id,
                    )
    return priors


async def get_few_shot_examples(
    db: AsyncSession,
    *,
    user_id: UUID,
    limit: int = 10,
    current_descriptions: Sequence[str] = (),
) -> list[dict]:
    """Return latest confirmed user decisions and explicit rejections, prioritizing matching merchants."""
    corr_rows = (
        await db.execute(
            select(
                CorrectionLog.original_category,
                CorrectionLog.corrected_category,
                CorrectionLog.transaction_description,
                CorrectionLog.created_at,
                CorrectionLog.transaction_id,
            )
            .where(CorrectionLog.user_id == user_id)
            .order_by(desc(CorrectionLog.created_at), desc(CorrectionLog.id))
            .limit(500)
        )
    ).all()

    user_txn_ids = await list_user_atomic_transaction_ids(db, user_id)
    confirmed_rows = (
        (
            await db.execute(
                select(
                    TransactionClassification.atomic_txn_id,
                    TransactionClassification.tags,
                    TransactionClassification.updated_at,
                )
                .where(
                    TransactionClassification.atomic_txn_id.in_(user_txn_ids),
                    TransactionClassification.status == ClassificationStatus.APPLIED,
                    or_(
                        TransactionClassification.tags["accepted_by_user"].astext == "true",
                        TransactionClassification.tags["corrected_by_user"].astext == "true",
                    ),
                )
                .order_by(desc(TransactionClassification.updated_at), desc(TransactionClassification.id))
                .limit(100)
            )
        ).all()
        if user_txn_ids
        else []
    )

    rejected_rows = (
        await db.execute(
            select(
                TransactionClassification.atomic_txn_id,
                TransactionClassification.tags,
                AiFeedback.created_at,
            )
            .join(TransactionClassification, AiFeedback.suggestion_id == TransactionClassification.id)
            .where(AiFeedback.user_id == user_id, AiFeedback.action == "reject")
            .order_by(desc(AiFeedback.created_at), desc(AiFeedback.id))
            .limit(50)
        )
    ).all()

    needed_txn_ids: set[UUID] = {row.transaction_id for row in corr_rows if row.transaction_id is not None}
    needed_txn_ids.update(row.atomic_txn_id for row in confirmed_rows if row.atomic_txn_id is not None)
    needed_txn_ids.update(row.atomic_txn_id for row in rejected_rows if row.atomic_txn_id is not None)
    txns_by_id = await get_atomic_transactions_by_ids(db, needed_txn_ids, user_id=user_id)

    candidates: list[tuple[datetime | None, int, dict[str, object]]] = []
    for row in corr_rows:
        txn = txns_by_id.get(row.transaction_id) if row.transaction_id is not None else None
        raw_dir = txn.direction if txn is not None else None
        direction = raw_dir.value if raw_dir is not None and hasattr(raw_dir, "value") else None
        candidates.append(
            (
                row.created_at,
                3,
                {
                    "description": row.transaction_description or "",
                    **({"direction": direction} if direction else {}),
                    "original_category": row.original_category or "Other",
                    "corrected_category": str(row.corrected_category).strip(),
                },
            )
        )
    for row in confirmed_rows:
        txn = txns_by_id.get(row.atomic_txn_id)
        if txn is None:
            continue
        tags = row.tags if isinstance(row.tags, dict) else {}
        cat = str(tags.get("category") or "").strip()
        if not cat:
            continue
        direction = txn.direction.value if hasattr(txn.direction, "value") else str(txn.direction)
        candidates.append(
            (
                row.updated_at,
                2,
                {
                    "description": txn.description or "",
                    "direction": direction,
                    "original_category": "AI_SUGGESTION",
                    "corrected_category": cat,
                },
            )
        )
    for row in rejected_rows:
        txn = txns_by_id.get(row.atomic_txn_id)
        if txn is None:
            continue
        tags = row.tags if isinstance(row.tags, dict) else {}
        rejected_cat = str(tags.get("category") or "").strip()
        if not rejected_cat:
            continue
        direction = txn.direction.value if hasattr(txn.direction, "value") else str(txn.direction)
        candidates.append(
            (
                row.created_at,
                1,
                {
                    "description": txn.description or "",
                    "direction": direction,
                    "original_category": rejected_cat,
                    "rejected_category": rejected_cat,
                },
            )
        )

    if not candidates:
        return []

    def _ts_key(entry: tuple[datetime | None, int, dict[str, object]]) -> tuple[float, int]:
        ts, prio, _ = entry
        return (ts.timestamp() if ts is not None else 0.0, prio)

    candidates.sort(key=_ts_key, reverse=True)

    # Keep only the latest decision per normalized description + direction so newer corrections supersede old ones.
    seen_patterns: set[tuple[str, str]] = set()
    unique_examples: list[dict[str, object]] = []
    for _, _, example in candidates:
        norm_desc = _normalize_desc(str(example.get("description") or ""))
        if not norm_desc:
            continue
        dir_key = str(example.get("direction") or "")
        key = (norm_desc, dir_key)
        if key in seen_patterns:
            continue
        seen_patterns.add(key)
        unique_examples.append(example)

    if current_descriptions:
        target_tokens = {tok for desc_text in current_descriptions for tok in _desc_tokens(desc_text)}
        unique_examples.sort(
            key=lambda ex: 0 if (_desc_tokens(str(ex.get("description") or "")) & target_tokens) else 1
        )

    return unique_examples[:limit]
