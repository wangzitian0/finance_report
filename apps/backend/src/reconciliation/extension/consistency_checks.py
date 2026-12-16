from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction import (
    AtomicTransactionView,
    TransactionDirection,
    get_atomic_transactions_by_ids,
    list_atomic_txn_source_document_ids_batch,
    list_effective_atomic_transactions,
    list_uploaded_doc_account_map,
)
from src.ledger import (
    TransferPair,
    find_transfer_pairs,
    list_owned_journal_entries_by_ids,
)
from src.platform import paginate
from src.reconciliation.base.errors import (
    CheckResolutionAction,
    ConsistencyCheckNotFoundError,
    InvalidCheckActionError,
)
from src.reconciliation.extension.anomaly import build_anomaly_metrics_batch, detect_anomalies

_DEFAULT_DETECT_ANOMALIES = detect_anomalies
from src.reconciliation.extension.scoring import score_description
from src.reconciliation.extension.transfer_pairs import paired_transfer_entry_ids, persist_transfer_pairs
from src.reconciliation.orm.consistency_check import CheckStatus, CheckType, ConsistencyCheck
from src.reconciliation.orm.reconciliation import (
    DispositionKind,
    ReconciliationMatch,
    ReconciliationMatchJournalEntry,
    ReconciliationStatus,
    ReconciliationTransferPair,
    ReconciliationTransferPairLeg,
    TransferPairDecision,
    TransferPairReviewState,
)

TRANSFER_TOLERANCE = Decimal("0.001")
TRANSFER_DATE_TOLERANCE_DAYS = 3


async def _load_doc_account_map(db: AsyncSession, user_id: UUID) -> dict[str, str]:
    """Map uploaded_document_id strings to their linked StatementSummary account_id or statement_id."""
    rows = await list_uploaded_doc_account_map(db, user_id)
    mapping: dict[str, str] = {}
    for doc_id, account_id, stmt_id in rows:
        mapping[str(doc_id)] = str(account_id) if account_id is not None else f"stmt:{stmt_id}"
    return mapping


def _txn_account_scope(
    txn: AtomicTransactionView,
    doc_ids_by_txn: dict[UUID, set[str]],
    doc_account_map: dict[str, str],
) -> str:
    """Resolve the statement/account scope for a transaction when linked to a known statement."""
    for doc_id in sorted(doc_ids_by_txn.get(txn.id, ())):
        if doc_id in doc_account_map:
            return doc_account_map[doc_id]
    return ""


async def _add_pending_check_if_absent(
    db: AsyncSession,
    checks: list[ConsistencyCheck],
    *,
    user_id: UUID,
    run_id: str | None,
    check_type: CheckType,
    related_txn_ids: list[str],
    details: dict[str, object],
    severity: str,
    anomaly_type: str | None = None,
) -> bool:
    """Persist a pending ConsistencyCheck unless an identical pending check already exists."""
    existing = (
        (
            await db.execute(
                select(ConsistencyCheck).where(
                    ConsistencyCheck.user_id == user_id,
                    ConsistencyCheck.check_type == check_type,
                    ConsistencyCheck.status == CheckStatus.PENDING,
                    ConsistencyCheck.related_txn_ids == related_txn_ids,
                )
            )
        )
        .scalars()
        .all()
    )
    if anomaly_type is not None:
        if any(item.details.get("anomaly_type") == anomaly_type for item in existing):
            return False
    elif existing:
        return False
    check = ConsistencyCheck(
        user_id=user_id,
        run_id=run_id,
        check_type=check_type,
        status=CheckStatus.PENDING,
        related_txn_ids=related_txn_ids,
        details=details,
        severity=severity,
    )
    checks.append(check)
    db.add(check)
    return True


async def detect_duplicates(
    db: AsyncSession,
    user_id: UUID,
    statement_id: UUID | None = None,
    run_id: str | None = None,
) -> list[ConsistencyCheck]:
    _ = statement_id
    all_txns = await list_effective_atomic_transactions(db, user_id)
    doc_ids_by_txn = {
        tid: {str(did) for did in doc_ids}
        for tid, doc_ids in (await list_atomic_txn_source_document_ids_batch(db, all_txns)).items()
    }
    doc_account_map = await _load_doc_account_map(db, user_id)

    groups: dict[str, list[AtomicTransactionView]] = {}
    for txn in all_txns:
        currency_code = txn.currency.upper() if txn.currency else ""
        account_scope = _txn_account_scope(txn, doc_ids_by_txn, doc_account_map)
        desc_prefix = txn.description[:50] if txn.description else ""
        key = f"{currency_code}_{txn.txn_date}_{txn.amount}_{txn.direction.value}_{desc_prefix}_{account_scope}"
        groups.setdefault(key, []).append(txn)

    checks: list[ConsistencyCheck] = []
    anchor_ids = {str(t.id) for t in all_txns}

    for group in groups.values():
        if len(group) <= 1 or not any(str(t.id) in anchor_ids for t in group):
            continue
        dates = sorted(t.txn_date for t in group)
        if (dates[-1] - dates[0]).days == 0:
            await _add_pending_check_if_absent(
                db,
                checks,
                user_id=user_id,
                run_id=run_id,
                check_type=CheckType.DUPLICATE,
                related_txn_ids=sorted(str(t.id) for t in group),
                details={
                    "count": len(group),
                    "currency": group[0].currency.upper() if group[0].currency else "",
                    "amount": str(group[0].amount),
                    "description": group[0].description,
                    "date_range": f"{dates[0]} to {dates[-1]}",
                },
                severity="high",
            )

    if checks:
        await db.flush()
    return checks


async def detect_transfer_pairs(
    db: AsyncSession,
    user_id: UUID,
    statement_id: UUID | None = None,
    run_id: str | None = None,
) -> list[ConsistencyCheck]:
    _ = statement_id
    paired_txn_ids = (
        (
            await db.execute(
                select(ReconciliationMatch.atomic_txn_id)
                .join(
                    ReconciliationTransferPairLeg,
                    ReconciliationTransferPairLeg.disposition_id == ReconciliationMatch.id,
                )
                .join(
                    ReconciliationTransferPair,
                    ReconciliationTransferPair.id == ReconciliationTransferPairLeg.pair_id,
                )
                .where(
                    ReconciliationMatch.disposition_kind == DispositionKind.TRANSFER_LEG,
                    ReconciliationMatch.status != ReconciliationStatus.SUPERSEDED,
                    ReconciliationMatch.superseded_by_id.is_(None),
                    ReconciliationTransferPair.review_state == TransferPairReviewState.PAIRED,
                )
            )
        )
        .scalars()
        .all()
    )
    all_txns = await list_effective_atomic_transactions(
        db,
        user_id,
        exclude_ids=[tid for tid in paired_txn_ids if tid is not None],
    )
    doc_ids_by_txn = {
        tid: {str(did) for did in doc_ids}
        for tid, doc_ids in (await list_atomic_txn_source_document_ids_batch(db, all_txns)).items()
    }
    doc_account_map = await _load_doc_account_map(db, user_id)
    out_txns = [t for t in all_txns if t.direction == TransactionDirection.OUT]

    in_txns_by_key: dict[tuple[str, Decimal], list[AtomicTransactionView]] = {}
    for t in all_txns:
        if t.direction == TransactionDirection.IN:
            curr = t.currency.upper() if t.currency else ""
            in_txns_by_key.setdefault((curr, t.amount), []).append(t)

    checks: list[ConsistencyCheck] = []
    matched_in: set[str] = set()

    for out_txn in out_txns:
        out_curr = out_txn.currency.upper() if out_txn.currency else ""
        out_docs = doc_ids_by_txn.get(out_txn.id, set())
        out_scope = _txn_account_scope(out_txn, doc_ids_by_txn, doc_account_map)
        for in_txn in in_txns_by_key.get((out_curr, out_txn.amount), []):
            if str(in_txn.id) in matched_in:
                continue
            in_docs = doc_ids_by_txn.get(in_txn.id, set())
            in_scope = _txn_account_scope(in_txn, doc_ids_by_txn, doc_account_map)
            if (out_docs and in_docs and (out_docs & in_docs)) or (out_scope and in_scope and out_scope == in_scope):
                continue

            date_diff = abs((out_txn.txn_date - in_txn.txn_date).days)
            if date_diff <= TRANSFER_DATE_TOLERANCE_DAYS:
                added = await _add_pending_check_if_absent(
                    db,
                    checks,
                    user_id=user_id,
                    run_id=run_id,
                    check_type=CheckType.TRANSFER_PAIR,
                    related_txn_ids=sorted([str(out_txn.id), str(in_txn.id)]),
                    details={
                        "amount": str(out_txn.amount),
                        "currency": out_curr,
                        "out_date": str(out_txn.txn_date),
                        "in_date": str(in_txn.txn_date),
                        "amount_delta": "0.00",
                        "date_diff_days": date_diff,
                    },
                    severity="medium",
                )
                matched_in.add(str(in_txn.id))
                if added:
                    break

    if checks:
        await db.flush()
    return checks


async def detect_anomalies_batch(
    db: AsyncSession,
    user_id: UUID,
    statement_id: UUID | None = None,
    run_id: str | None = None,
) -> list[ConsistencyCheck]:
    _ = statement_id
    transactions = await list_effective_atomic_transactions(db, user_id)
    if not transactions:
        return []

    existing_rows = (
        (
            await db.execute(
                select(ConsistencyCheck).where(
                    ConsistencyCheck.user_id == user_id,
                    ConsistencyCheck.check_type == CheckType.ANOMALY,
                    ConsistencyCheck.status == CheckStatus.PENDING,
                )
            )
        )
        .scalars()
        .all()
    )
    existing_keys: set[tuple[tuple[str, ...], str | None]] = {
        (
            tuple(str(item) for item in (row.related_txn_ids or ())),
            row.details.get("anomaly_type") if isinstance(row.details, dict) else None,
        )
        for row in existing_rows
    }

    use_precomputed = detect_anomalies is _DEFAULT_DETECT_ANOMALIES
    metrics_by_txn_id = build_anomaly_metrics_batch(transactions) if use_precomputed else {}

    checks: list[ConsistencyCheck] = []
    for txn in transactions:
        anomalies = (
            await detect_anomalies(db, txn, user_id=user_id, metrics=metrics_by_txn_id[txn.id])
            if use_precomputed
            else await detect_anomalies(db, txn, user_id=user_id)
        )
        txn_key = (str(txn.id),)
        for anomaly in anomalies:
            dedup_key = (txn_key, anomaly.anomaly_type)
            if dedup_key in existing_keys:
                continue
            existing_keys.add(dedup_key)
            checks.append(
                ConsistencyCheck(
                    user_id=user_id,
                    run_id=run_id,
                    check_type=CheckType.ANOMALY,
                    status=CheckStatus.PENDING,
                    related_txn_ids=[str(txn.id)],
                    details={
                        "anomaly_type": anomaly.anomaly_type,
                        "message": anomaly.message,
                        "amount": str(txn.amount),
                        "date": str(txn.txn_date),
                    },
                    severity=anomaly.severity,
                )
            )

    if checks:
        db.add_all(checks)
        await db.flush()
    return checks


async def run_all_consistency_checks(
    db: AsyncSession,
    user_id: UUID,
    statement_id: UUID,
    run_id: str | None = None,
) -> list[ConsistencyCheck]:
    checks: list[ConsistencyCheck] = []
    checks.extend(await detect_duplicates(db, user_id, statement_id, run_id=run_id))
    checks.extend(await detect_transfer_pairs(db, user_id, statement_id, run_id=run_id))
    checks.extend(await detect_anomalies_batch(db, user_id, statement_id, run_id=run_id))
    return checks


async def _persist_approved_transfer_pair_check(
    db: AsyncSession,
    check: ConsistencyCheck,
    user_id: UUID,
) -> None:
    if not check.related_txn_ids or len(check.related_txn_ids) != 2:
        return

    try:
        txn_ids = [UUID(tid) for tid in check.related_txn_ids]
    except (ValueError, TypeError):
        return

    match_rows = (
        await db.execute(
            select(
                ReconciliationMatchJournalEntry.journal_entry_id,
                ReconciliationMatch.atomic_txn_id,
            )
            .join(
                ReconciliationMatch,
                ReconciliationMatch.id == ReconciliationMatchJournalEntry.match_id,
            )
            .where(
                ReconciliationMatch.atomic_txn_id.in_(txn_ids),
                ReconciliationMatch.disposition_kind == DispositionKind.TRANSFER_LEG,
                ReconciliationMatch.status != ReconciliationStatus.SUPERSEDED,
                ReconciliationMatch.superseded_by_id.is_(None),
            )
        )
    ).all()
    txns_by_id = await get_atomic_transactions_by_ids(db, txn_ids, user_id=user_id)
    rows = [
        (entry_id, txn.direction, txn.currency)
        for entry_id, atomic_txn_id in match_rows
        if (txn := txns_by_id.get(atomic_txn_id)) is not None
    ]

    out_entry_id: UUID | None = None
    in_entry_id: UUID | None = None
    currency: str | None = None

    for entry_id, direction, curr in rows:
        if direction == TransactionDirection.OUT:
            out_entry_id = entry_id
            currency = curr
        elif direction == TransactionDirection.IN:
            in_entry_id = entry_id
            if currency is None:
                currency = curr

    if out_entry_id is None or in_entry_id is None or currency is None:
        return

    entries = {
        entry.id: entry
        for entry in await list_owned_journal_entries_by_ids(
            db,
            user_id=user_id,
            entry_ids=[out_entry_id, in_entry_id],
            include_lines=True,
        )
    }
    out_entry = entries.get(out_entry_id)
    in_entry = entries.get(in_entry_id)
    if out_entry is None or in_entry is None:
        return

    paired_ids = await paired_transfer_entry_ids(db, user_id=user_id) - {out_entry.id, in_entry.id}
    candidate_pairs = await find_transfer_pairs(
        db,
        user_id,
        currency=currency,
        description_scorer=score_description,
        threshold=0,
        exclude_entry_ids=paired_ids,
    )
    matched_pair = next(
        (p for p in candidate_pairs if p.out_entry.id == out_entry.id and p.in_entry.id == in_entry.id),
        None,
    )
    if matched_pair is None:
        matched_pair = TransferPair(
            out_entry=out_entry,
            in_entry=in_entry,
            confidence=100,
            score_breakdown={"reviewer_approved": 100.0},
        )

    await persist_transfer_pairs(db, [matched_pair], decision=TransferPairDecision.REVIEWER_PAIRED)


def parse_check_resolution_action(raw: str) -> CheckResolutionAction:
    """Convert raw action text into a typed CheckResolutionAction or raise InvalidCheckActionError."""
    try:
        return CheckResolutionAction(raw)
    except ValueError as exc:
        raise InvalidCheckActionError(f"Invalid action: {raw}") from exc


async def resolve_check(
    db: AsyncSession,
    check_id: UUID,
    action: CheckResolutionAction,
    user_id: UUID,
    note: str | None = None,
) -> ConsistencyCheck:
    result = await db.execute(
        select(ConsistencyCheck)
        .where(ConsistencyCheck.id == check_id)
        .where(ConsistencyCheck.user_id == user_id)
        .with_for_update()
    )
    check = result.scalar_one_or_none()
    if not check:
        raise ConsistencyCheckNotFoundError("Check not found or access denied")

    if action == CheckResolutionAction.APPROVE:
        check.status = CheckStatus.APPROVED
        if check.check_type == CheckType.TRANSFER_PAIR:
            await _persist_approved_transfer_pair_check(db, check, user_id)
    elif action == CheckResolutionAction.REJECT:
        check.status = CheckStatus.REJECTED
    elif action == CheckResolutionAction.FLAG:
        check.status = CheckStatus.FLAGGED
    else:
        raise InvalidCheckActionError(f"Invalid action: {action}")

    check.resolved_at = datetime.now(UTC)
    if note:
        check.resolution_note = note

    await db.flush()
    return check


async def has_unresolved_checks(
    db: AsyncSession,
    user_id: UUID,
    run_id: str | None = None,
) -> bool:
    query = (
        select(ConsistencyCheck.id)
        .where(ConsistencyCheck.user_id == user_id)
        .where(ConsistencyCheck.status == CheckStatus.PENDING)
        .where(
            or_(
                ConsistencyCheck.severity.is_(None),
                ConsistencyCheck.severity != "low",
            )
        )
        .limit(1)
    )
    if run_id:
        query = query.where(
            or_(
                ConsistencyCheck.run_id == run_id,
                ConsistencyCheck.run_id.is_(None),
            )
        )

    result = await db.execute(query)
    return result.scalar_one_or_none() is not None


async def list_checks(
    db: AsyncSession,
    user_id: UUID,
    *,
    status: CheckStatus | None = None,
    check_type: CheckType | None = None,
    severity: str | None = None,
    run_id: str | None = None,
    limit: int | None = 50,
    offset: int = 0,
) -> tuple[list[ConsistencyCheck], int]:
    """Return filtered consistency checks with total count."""
    clauses = [ConsistencyCheck.user_id == user_id]
    if status:
        clauses.append(ConsistencyCheck.status == status)
    if check_type:
        clauses.append(ConsistencyCheck.check_type == check_type)
    if severity:
        clauses.append(ConsistencyCheck.severity == severity)
    if run_id:
        clauses.append(or_(ConsistencyCheck.run_id == run_id, ConsistencyCheck.run_id.is_(None)))

    base_query = select(ConsistencyCheck).where(*clauses)
    if limit is not None:
        return await paginate(db, base_query, limit=limit, offset=offset, order_by=(desc(ConsistencyCheck.created_at),))
    checks = list((await db.execute(base_query.order_by(desc(ConsistencyCheck.created_at)).offset(offset))).scalars())
    if offset == 0:
        return checks, len(checks)
    total = (await db.scalar(select(func.count()).select_from(ConsistencyCheck).where(*clauses))) or 0
    return checks, int(total)
