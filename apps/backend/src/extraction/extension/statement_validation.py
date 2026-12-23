"""Stage 1 statement review and balance-chain validation on StatementSummary."""

from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
import hashlib
from typing import Any
from uuid import UUID

from sqlalchemy import and_, desc, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import STATEMENT_BALANCE_TOLERANCE, InvariantResult, evaluate_promotion
from src.audit.money.adopt import balance_check
from src.extraction.base.source_vocabulary import BankStatementStatus, Stage1Status, TransactionDirection
from src.extraction.base.validation import evaluate_statement_balance
from src.extraction.extension.reviewed_statement_envelope import (
    get_current_statement_extraction_result,
    require_current_statement_envelope_trust,
)
from src.extraction.extension.source_document_links import (
    atomic_txn_matches_any_document,
    atomic_txn_matches_document,
    list_atomic_txn_source_document_ids_batch,
)
from src.extraction.extension.statement_runs import ActiveRunExists, get_active_run
from src.extraction.extension.transaction_identity import (
    resolve_transaction_identity,
    source_custody_scope,
    versioned_transaction_hash,
)
from src.extraction.orm.layer2 import AtomicTransaction, AtomicTransactionIdentity
from src.extraction.orm.reviewed_statement_envelope import StatementExtractionResultRecord
from src.extraction.orm.statement_summary import STAGE1_CONFLICT_RESOLUTION_META_KEY, StatementSummary
from src.ledger import account_name_scalar_subquery, account_service
from src.platform import ConflictError, ResourceNotFoundError, ValidationFailedError

BALANCE_TOLERANCE = STATEMENT_BALANCE_TOLERANCE


class BalanceChainValidationError(ValidationFailedError):
    """Raise when statement balance-chain validation fails."""

    default_error_id = "balance_chain_mismatch"


def pending_stage1_review_filter():
    return or_(
        StatementSummary.stage1_status == Stage1Status.PENDING_REVIEW,
        StatementSummary.stage1_status.is_(None),
    )


async def resolve_statement_transactions(
    db: AsyncSession,
    statement: StatementSummary,
) -> list[AtomicTransaction]:
    """Resolve Layer-2 AtomicTransaction rows ordered by source_row, txn_date, created_at."""
    uploaded_doc_id = getattr(statement, "uploaded_document_id", None)
    if uploaded_doc_id is None:
        return []

    query = select(AtomicTransaction).where(
        AtomicTransaction.user_id == statement.user_id,
        atomic_txn_matches_document(uploaded_doc_id),
    )
    metadata = statement.extraction_metadata
    payload: dict[str, Any] | None = None
    if statement.current_extraction_result_id is not None:
        current_result = await get_current_statement_extraction_result(
            db, user_id=statement.user_id, statement_id=statement.id, statement=statement
        )
        if current_result is None:
            raise ValidationFailedError("Current source result is unavailable for transaction resolution")
        payload = current_result.to_payload()
    elif isinstance(metadata, dict) and "statement_extraction_result" in metadata:
        raise ValidationFailedError(
            "Legacy statement_extraction_result metadata cannot prove transaction identity; persist a StatementExtractionResultRecord"
        )
    facts = payload.get("transactions") if isinstance(payload, dict) else None
    if isinstance(facts, list):
        if not facts:
            return []
        scope = await source_custody_scope(db, user_id=statement.user_id, document_id=uploaded_doc_id)
        current_ids = {fact["fact_id"] for fact in facts}
        current_ids.update(
            versioned_transaction_hash(fact["fact_id"], fact["currency"], scope)
            for fact in facts
            if fact.get("currency")
        )
        alias_ids = select(AtomicTransactionIdentity.atomic_txn_id).where(
            AtomicTransactionIdentity.user_id == statement.user_id,
            AtomicTransactionIdentity.identity_version == "v2",
            AtomicTransactionIdentity.identity_hash.in_(current_ids),
        )
        query = query.where(or_(AtomicTransaction.dedup_hash.in_(current_ids), AtomicTransaction.id.in_(alias_ids)))

    rows = list(
        (await db.execute(query.order_by(AtomicTransaction.txn_date, AtomicTransaction.created_at))).scalars().all()
    )
    if isinstance(facts, list):
        if len(rows) != len(facts):
            raise ValidationFailedError(
                "Current source transaction identity requires review: incomplete persisted facts"
            )
        alias_pairs = list(
            (
                await db.execute(
                    select(AtomicTransactionIdentity.atomic_txn_id, AtomicTransactionIdentity.identity_hash).where(
                        AtomicTransactionIdentity.user_id == statement.user_id,
                        AtomicTransactionIdentity.identity_version == "v2",
                        AtomicTransactionIdentity.identity_hash.in_(current_ids),
                    )
                )
            ).all()
        )
        aliased_rows = {txn_id for txn_id, _ in alias_pairs}
        alias_hashes_by_row: dict[UUID, set[str]] = {}
        for txn_id, identity_hash in alias_pairs:
            alias_hashes_by_row.setdefault(txn_id, set()).add(identity_hash)

        ordinals_by_hash: dict[str, list[int]] = {}
        fact_keys: set[tuple[Decimal, str, str, str | None]] = set()
        for idx, fact in enumerate(facts):
            ordinal = idx + 1
            fact_id = fact["fact_id"]
            ordinals_by_hash.setdefault(fact_id, []).append(ordinal)
            if fact.get("currency"):
                v2_hash = versioned_transaction_hash(fact_id, fact["currency"], scope)
                if v2_hash != fact_id:
                    ordinals_by_hash.setdefault(v2_hash, []).append(ordinal)
            fact_keys.add(
                (Decimal(str(fact["amount"])), fact["transaction_date"], fact["direction"], fact.get("currency"))
            )

        used_ordinals: set[int] = set()
        for row in rows:
            row_date = row.txn_date.isoformat()
            row_dir = row.direction.value if hasattr(row.direction, "value") else row.direction
            if (row.amount, row_date, row_dir, row.currency) not in fact_keys and (
                row.amount,
                row_date,
                row_dir,
                None,
            ) not in fact_keys:
                raise ValidationFailedError(
                    "Current source transaction identity requires review: source fact or currency differs"
                )
            if row.id not in aliased_rows:
                _, resolved = await resolve_transaction_identity(
                    db,
                    user_id=statement.user_id,
                    legacy_hash=row.dedup_hash,
                    currency=row.currency,
                    custody_scope=scope,
                )
                if resolved is None or resolved.id != row.id:
                    raise ValidationFailedError(
                        "Current source transaction identity requires review: legacy custody differs"
                    )

            candidate_hashes = [row.dedup_hash, *sorted(alias_hashes_by_row.get(row.id, ()))]
            if row.currency:
                candidate_hashes.append(versioned_transaction_hash(row.dedup_hash, row.currency, scope))
            source_row = next(
                (
                    ordinal
                    for ch in candidate_hashes
                    for ordinal in ordinals_by_hash.get(ch, ())
                    if ordinal not in used_ordinals
                ),
                next(ordinal for ordinal in range(1, len(rows) + 2) if ordinal not in used_ordinals),
            )
            used_ordinals.add(source_row)
            setattr(row, "source_row", source_row)
        rows.sort(key=lambda r: (getattr(r, "source_row", 1), r.txn_date, r.created_at))
    else:
        for idx, row in enumerate(rows):
            setattr(row, "source_row", idx + 1)
    return rows


def _direction_val(direction: object) -> object:
    return direction.value if hasattr(direction, "value") else direction


def _signed_txn_amount(txn: AtomicTransaction) -> Decimal:
    return txn.amount if _direction_val(txn.direction) == TransactionDirection.IN.value else -txn.amount


def _undeclared_currency_row(currency: str, net: Decimal) -> dict:
    expected, delta = balance_check(Decimal("0"), Decimal("0"), net, currency)
    return {
        "currency": currency,
        "opening_balance": None,
        "closing_balance": None,
        "calculated_closing": str(expected),
        "closing_delta": str(delta),
        "closing_match": False,
        "declared_balance": False,
    }


def _per_currency_validation_response(per_currency: list[dict], primary_currency: str, *, declared_mode: bool) -> dict:
    primary = next((row for row in per_currency if row["currency"] == primary_currency), per_currency[0])
    return {
        "opening_balance": primary["opening_balance"],
        "closing_balance": primary["closing_balance"],
        "calculated_closing": primary["calculated_closing"],
        "opening_delta": "0",
        "closing_delta": primary["closing_delta"],
        "opening_match": declared_mode,
        "closing_known": declared_mode,
        "closing_match": primary["closing_match"] if declared_mode else False,
        "balance_valid": all(row["closing_match"] for row in per_currency) if declared_mode else False,
        "per_currency": per_currency,
        "validated_at": datetime.now(UTC).isoformat(),
    }


@dataclass(frozen=True, slots=True)
class _QuarantinedBalanceRow:
    """Lightweight transaction projection for quarantined review balance consistency."""

    amount: Decimal
    direction: str
    currency: str


def _quarantined_balance_rows(statement: StatementSummary) -> list[_QuarantinedBalanceRow]:
    metadata = getattr(statement, "extraction_metadata", None)
    raw_rows = metadata.get("quarantined_transactions") if isinstance(metadata, dict) else None
    if not isinstance(raw_rows, list) or not raw_rows:
        return []
    fallback_currency = (statement.currency or "USD").strip().upper() or "USD"
    rows: list[_QuarantinedBalanceRow] = []
    for item in raw_rows:
        if not isinstance(item, dict) or item.get("amount") is None:
            continue
        rows.append(
            _QuarantinedBalanceRow(
                amount=Decimal(str(item["amount"])),
                direction=str(item.get("direction") or TransactionDirection.OUT.value),
                currency=str(item.get("currency") or fallback_currency).strip().upper() or fallback_currency,
            )
        )
    return rows


async def validate_balance_chain(
    db: AsyncSession,
    statement_id: UUID,
    *,
    statement: StatementSummary | None = None,
    transactions: list[AtomicTransaction] | None = None,
    include_previous_statement: bool = True,
) -> dict:
    if statement is None:
        statement = await db.get(StatementSummary, statement_id)
        if not statement:
            raise ResourceNotFoundError("Statement not found")

    if transactions is None:
        transactions = await resolve_statement_transactions(db, statement)

    validation_rows: list[Any] = list(transactions) if transactions else _quarantined_balance_rows(statement)

    typed_balances = statement.typed_currency_balances()
    if len(typed_balances):
        balance_dicts = [
            {
                "currency": balance.currency.code,
                "opening": str(balance.opening.amount),
                "closing": str(balance.closing.amount),
            }
            for balance in typed_balances
        ]
        txn_payloads = [
            {
                "amount": str(txn.amount),
                "direction": _direction_val(txn.direction),
                "currency": txn.currency.strip().upper(),
            }
            for txn in validation_rows
        ]
        eval_res = evaluate_statement_balance(
            opening=None,
            closing=None,
            currency=statement.currency,
            currency_balances=balance_dicts,
            transactions=txn_payloads,
            tolerance=BALANCE_TOLERANCE,
        )
        per_currency = []
        for row in eval_res.get("per_currency", []):
            ccy = row["currency"]
            if row.get("declared_balance"):
                bal = typed_balances.get(ccy)
                assert bal is not None
                per_currency.append(
                    {
                        "currency": ccy,
                        "opening_balance": str(bal.opening.amount),
                        "closing_balance": str(bal.closing.amount),
                        "calculated_closing": row["expected_closing"],
                        "closing_delta": row["raw_difference"],
                        "closing_match": bool(row["balance_valid"]),
                        "declared_balance": True,
                    }
                )
            else:
                per_currency.append(
                    {
                        "currency": ccy,
                        "opening_balance": None,
                        "closing_balance": None,
                        "calculated_closing": row["expected_closing"],
                        "closing_delta": row["raw_difference"],
                        "closing_match": False,
                        "declared_balance": False,
                    }
                )
        declared = set(typed_balances.currencies())
        primary_currency = (statement.currency or "").strip().upper()
        if (
            primary_currency
            and primary_currency not in declared
            and not any(row["currency"] == primary_currency for row in per_currency)
        ):
            per_currency.append(_undeclared_currency_row(primary_currency, Decimal("0")))

        return _per_currency_validation_response(per_currency, primary_currency, declared_mode=True)

    transaction_currencies = {txn.currency.strip().upper() for txn in validation_rows}
    scalar_currency = (statement.currency or "").strip().upper()
    if len(transaction_currencies) > 1 or (transaction_currencies and scalar_currency not in transaction_currencies):
        nets = {currency: Decimal("0") for currency in transaction_currencies}
        for txn in validation_rows:
            nets[txn.currency.strip().upper()] += _signed_txn_amount(txn)
        per_currency = [_undeclared_currency_row(ccy, nets[ccy]) for ccy in sorted(nets)]
        return _per_currency_validation_response(per_currency, scalar_currency, declared_mode=False)

    raw_opening_balance = statement.effective_opening_balance()
    opening_known = raw_opening_balance is not None
    closing_known = statement.closing_balance is not None
    opening_delta = Decimal("0.00")
    if not opening_known:
        net_amount = sum((_signed_txn_amount(txn) for txn in validation_rows), Decimal("0"))
        calculated_closing = net_amount.quantize(Decimal("0.01"))
        closing_delta = (
            abs(statement.closing_balance - calculated_closing)
            if closing_known and statement.closing_balance is not None
            else abs(calculated_closing)
        )
        opening_match = False
        closing_match = False
        balance_valid = False
    else:
        assert raw_opening_balance is not None
        opening_balance = raw_opening_balance
        txn_payloads = [
            {"amount": str(txn.amount), "direction": _direction_val(txn.direction)} for txn in validation_rows
        ]
        eval_res = evaluate_statement_balance(
            opening=opening_balance,
            closing=statement.closing_balance
            if closing_known and statement.closing_balance is not None
            else Decimal("0"),
            currency=statement.currency,
            currency_balances=None,
            transactions=txn_payloads,
            tolerance=BALANCE_TOLERANCE,
        )
        calculated_closing = Decimal(eval_res["expected_closing"])
        closing_delta = Decimal(eval_res["raw_difference"]) if closing_known else abs(calculated_closing)
        opening_match = opening_delta <= BALANCE_TOLERANCE
        closing_match = closing_known and closing_delta <= BALANCE_TOLERANCE
        balance_valid = opening_match and (not closing_known or closing_delta <= BALANCE_TOLERANCE)

    prev_statement = await _get_previous_approved_statement(db, statement) if include_previous_statement else None
    result: dict = {
        "opening_balance": str(raw_opening_balance) if opening_known else None,
        "closing_balance": str(statement.closing_balance) if closing_known else None,
        "calculated_closing": str(calculated_closing),
        "opening_delta": str(opening_delta),
        "closing_delta": str(closing_delta),
        "opening_known": opening_known,
        "opening_match": opening_match,
        "closing_known": closing_known,
        "closing_match": closing_match,
        "balance_valid": balance_valid,
        "per_currency": [],
        "validated_at": datetime.now(UTC).isoformat(),
    }
    if (
        opening_known
        and raw_opening_balance is not None
        and prev_statement is not None
        and prev_statement.closing_balance is not None
    ):
        cross_period_delta = raw_opening_balance - prev_statement.closing_balance
        result["previous_closing_balance"] = str(prev_statement.closing_balance)
        result["previous_period_end"] = prev_statement.period_end.isoformat() if prev_statement.period_end else None
        result["cross_period_delta"] = str(cross_period_delta)
        result["cross_period_match"] = abs(cross_period_delta) <= account_service.CROSS_PERIOD_GAP_PLUG_TOLERANCE
        result["has_date_gap"] = bool(
            statement.period_start
            and prev_statement.period_end
            and (statement.period_start - prev_statement.period_end).days > 1
        )
    return result


async def _get_previous_approved_statement(db: AsyncSession, statement: StatementSummary) -> StatementSummary | None:
    if not statement.period_start:
        return None
    filters = [
        StatementSummary.user_id == statement.user_id,
        StatementSummary.status == BankStatementStatus.APPROVED,
        StatementSummary.period_end < statement.period_start,
    ]
    if statement.account_id is not None:
        filters.append(StatementSummary.account_id == statement.account_id)
    else:
        filters.append(StatementSummary.account_id.is_(None))
        if statement.institution:
            filters.append(StatementSummary.institution == statement.institution)
        if statement.account_last4:
            filters.append(StatementSummary.account_last4 == statement.account_last4)

    return (
        await db.execute(
            select(StatementSummary).where(and_(*filters)).order_by(desc(StatementSummary.period_end)).limit(1)
        )
    ).scalar_one_or_none()


async def _get_statement_for_update(db: AsyncSession, statement_id: UUID, user_id: UUID) -> StatementSummary:
    """Lock the statement row and return it as the database holds it now.

    `populate_existing` makes the row replace the cached object. A caller that read the statement before
    the lock, for example the approve route, then sees a status that another transaction committed in between,
    such as the PARSING of a rerun.
    """
    statement = (
        await db.execute(
            select(StatementSummary)
            .where(StatementSummary.id == statement_id, StatementSummary.user_id == user_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if not statement:
        raise ResourceNotFoundError("Statement not found or access denied")
    return statement


def _raise_if_balance_chain_invalid(validation_result: dict) -> None:
    failed_currencies = [
        row["currency"] for row in validation_result.get("per_currency", []) if not row["closing_match"]
    ]
    if failed_currencies:
        raise BalanceChainValidationError(f"Balance mismatch for currency: {', '.join(failed_currencies)}")
    if validation_result.get("opening_known") is False:
        raise BalanceChainValidationError("Opening balance is required to validate statement balance chain")

    verdict = evaluate_promotion(
        [
            InvariantResult(
                name="opening_balance_chain",
                passed=validation_result["opening_match"],
                delta=Decimal(validation_result["opening_delta"]),
                tolerance=BALANCE_TOLERANCE,
            ),
            InvariantResult(
                name="closing_balance_chain",
                passed=(not validation_result.get("closing_known", True)) or validation_result["closing_match"],
                delta=Decimal(validation_result["closing_delta"]),
                tolerance=BALANCE_TOLERANCE,
            ),
        ],
        confidence_rank=0,
        min_confidence=0,
    )
    if verdict.is_authoritative:
        return
    if verdict.failed_invariant == "opening_balance_chain":
        raise BalanceChainValidationError(
            f"Opening balance mismatch: delta={validation_result['opening_delta']} exceeds tolerance "
            f"{BALANCE_TOLERANCE}"
        )
    raise BalanceChainValidationError(
        f"Balance mismatch: delta={validation_result['closing_delta']} exceeds tolerance {BALANCE_TOLERANCE}"
    )


async def acquire_user_statement_approval_lock(db: AsyncSession, user_id: UUID) -> None:
    """Serialize statement approvals for one user so concurrent cross-account uploads cannot race past duplicate detection (#2966)."""
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    lock_key = int.from_bytes(
        hashlib.sha256(f"statement_approval:{user_id}".encode()).digest()[:8],
        "big",
        signed=True,
    )
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})


def _has_unresolved_statement_conflicts(transactions: list[AtomicTransaction]) -> bool:
    duplicates, transfer_pairs = find_statement_review_conflicts(transactions)
    return bool(duplicates or transfer_pairs)


# A month that is approved on one account and uploaded again on another account of the user posts each row twice:
# the row identity holds the account, so no unique key sees it (#2917). These two numbers define "the same month".
# The share is of the statement with fewer rows: a quarter that holds an approved month matches too.
OTHER_STATEMENT_MIN_MATCHED_ROWS = 3
OTHER_STATEMENT_MIN_MATCHED_SHARE = Decimal("0.8")


@dataclass(frozen=True)
class OtherStatementMatch:
    """An approved statement of another account whose rows equal the rows of this statement."""

    statement_id: UUID
    account_name: str
    matched_rows: int
    total_rows: int
    approved_at: datetime | None = None


def _row_key(txn: AtomicTransaction) -> tuple:
    return (txn.txn_date, txn.amount.copy_abs(), _direction_val(txn.direction))


def _counter_from_extraction_payload(payload: Any) -> Counter[tuple] | None:
    if not isinstance(payload, dict):
        return None
    raw_txns = payload.get("transactions")
    if not isinstance(raw_txns, list):
        return None
    counts: Counter[tuple] = Counter()
    for item in raw_txns:
        if not isinstance(item, dict):
            return None
        raw_date = item.get("transaction_date") or item.get("date")
        if raw_date is None or item.get("amount") is None or item.get("direction") is None:
            return None
        txn_date = date.fromisoformat(str(raw_date))
        amount = Decimal(str(item["amount"])).copy_abs()
        counts[(txn_date, amount, str(item["direction"]))] += 1
    return counts


async def _batch_sibling_row_counters(
    db: AsyncSession,
    *,
    user_id: UUID,
    siblings: list[tuple[StatementSummary, str]],
) -> dict[UUID, Counter[tuple]]:
    """Load row counters for sibling statements without per-statement N+1 queries (#2966)."""
    counters: dict[UUID, Counter[tuple]] = {}
    result_ids = [other.current_extraction_result_id for other, _ in siblings if other.current_extraction_result_id]
    records_by_id: dict[UUID, StatementExtractionResultRecord] = {}
    if result_ids:
        records = (
            (
                await db.execute(
                    select(StatementExtractionResultRecord).where(
                        StatementExtractionResultRecord.user_id == user_id,
                        StatementExtractionResultRecord.id.in_(result_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        records_by_id = {rec.id: rec for rec in records}

    fallback_docs: list[tuple[StatementSummary, UUID]] = []
    for other, _ in siblings:
        rec = records_by_id.get(other.current_extraction_result_id) if other.current_extraction_result_id else None
        payload_counter = _counter_from_extraction_payload(rec.payload) if rec is not None else None
        if payload_counter is not None:
            counters[other.id] = payload_counter
        elif other.uploaded_document_id is not None:
            fallback_docs.append((other, other.uploaded_document_id))
        else:
            counters[other.id] = Counter()

    if fallback_docs:
        doc_ids = list({doc_id for _, doc_id in fallback_docs})
        target_doc_ids = set(doc_ids)
        rows = (
            (
                await db.execute(
                    select(AtomicTransaction).where(
                        AtomicTransaction.user_id == user_id,
                        atomic_txn_matches_any_document(doc_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        doc_ids_by_txn = await list_atomic_txn_source_document_ids_batch(db, rows)
        counters_by_doc: dict[UUID, Counter[tuple]] = {doc_id: Counter() for doc_id in doc_ids}
        for txn in rows:
            key = _row_key(txn)
            for doc_id in doc_ids_by_txn.get(txn.id, ()):
                if doc_id in target_doc_ids:
                    counters_by_doc[doc_id][key] += 1
        for other, doc_id in fallback_docs:
            counters[other.id] = counters_by_doc.get(doc_id, Counter())

    return counters


async def find_other_account_statement_matches(
    db: AsyncSession, statement: StatementSummary, transactions: list[AtomicTransaction]
) -> list[OtherStatementMatch]:
    """Return each approved statement of another account that holds the rows of this statement.

    Rows are equal when date, absolute amount and direction are equal. The description is not compared: a PDF and
    a CSV of one month print different descriptions.
    """
    currency = (statement.currency or "").strip().upper()
    if (
        len(transactions) < OTHER_STATEMENT_MIN_MATCHED_ROWS
        or statement.account_id is None
        or not currency
        or statement.period_start is None
        or statement.period_end is None
    ):
        return []
    others = (
        await db.execute(
            select(
                StatementSummary,
                account_name_scalar_subquery(StatementSummary.account_id, user_id=statement.user_id),
            )
            .where(
                StatementSummary.user_id == statement.user_id,
                StatementSummary.id != statement.id,
                StatementSummary.account_id.is_not(None),
                StatementSummary.account_id != statement.account_id,
                StatementSummary.status == BankStatementStatus.APPROVED,
                func.upper(StatementSummary.currency) == currency,
                StatementSummary.period_start <= statement.period_end,
                StatementSummary.period_end >= statement.period_start,
            )
            .order_by(StatementSummary.created_at)
        )
    ).all()
    eligible = [(other, account_name) for other, account_name in others if account_name is not None]
    if not eligible:
        return []
    sibling_counters = await _batch_sibling_row_counters(db, user_id=statement.user_id, siblings=eligible)
    mine = Counter(_row_key(txn) for txn in transactions)
    matches: list[OtherStatementMatch] = []
    for other, account_name in eligible:
        theirs = sibling_counters.get(other.id, Counter())
        matched = sum((mine & theirs).values())
        smaller = min(len(transactions), sum(theirs.values()))
        if matched >= OTHER_STATEMENT_MIN_MATCHED_ROWS and matched >= OTHER_STATEMENT_MIN_MATCHED_SHARE * smaller:
            matches.append(
                OtherStatementMatch(
                    statement_id=other.id,
                    account_name=account_name,
                    matched_rows=matched,
                    total_rows=len(transactions),
                    approved_at=other.stage1_reviewed_at,
                )
            )
    return matches


def _conflict_resolution_meta(statement: StatementSummary) -> dict[str, Any] | None:
    meta = getattr(statement, "extraction_metadata", None)
    if not isinstance(meta, dict):
        return None
    record = meta.get(STAGE1_CONFLICT_RESOLUTION_META_KEY)
    return record if isinstance(record, dict) else None


def conflict_resolution_is_current(
    statement: StatementSummary,
    current_result_digest: str | None = None,
) -> bool:
    """Whether Stage-1 conflict confirmation matches the statement's current source digest."""
    if statement.stage1_conflicts_resolved_at is None:
        return False
    record = _conflict_resolution_meta(statement)
    if record is None:
        return True
    recorded_digest = record.get("source_result_digest")
    if "source_result_digest" in record and current_result_digest != recorded_digest:
        return False
    return True


def other_account_matches_not_confirmed(
    statement: StatementSummary, matches: list[OtherStatementMatch]
) -> list[OtherStatementMatch]:
    """Return the matches that the reviewer has not confirmed.

    A confirmation covers the statements confirmed at resolution time. A newly approved statement or one
    re-approved later needs a new confirmation (#2917, #2966).
    """
    confirmed_at = statement.stage1_conflicts_resolved_at
    if confirmed_at is None:
        return matches
    record = _conflict_resolution_meta(statement)
    if record is not None and isinstance(record.get("matched_statement_ids"), list):
        confirmed_ids = set(record["matched_statement_ids"])
        unconfirmed: list[OtherStatementMatch] = []
        for match in matches:
            if str(match.statement_id) not in confirmed_ids:
                unconfirmed.append(match)
            elif match.approved_at is not None and match.approved_at > confirmed_at:
                unconfirmed.append(match)
        return unconfirmed
    return [match for match in matches if match.approved_at is not None and match.approved_at > confirmed_at]


async def _raise_if_statement_conflicts_unresolved(
    db: AsyncSession,
    statement: StatementSummary,
    transactions: list[AtomicTransaction],
    *,
    current_result_digest: str | None = None,
) -> None:
    conflicts_confirmed = conflict_resolution_is_current(statement, current_result_digest)
    if (not conflicts_confirmed) and _has_unresolved_statement_conflicts(transactions):
        raise ValidationFailedError(
            "Cannot approve statement while unresolved duplicate or transfer-pair candidates remain"
        )
    matches = await find_other_account_statement_matches(db, statement, transactions)
    unconfirmed = matches if not conflicts_confirmed else other_account_matches_not_confirmed(statement, matches)
    for match in unconfirmed:
        raise ValidationFailedError(
            f"{match.matched_rows} of {match.total_rows} rows equal the rows of an approved statement of account "
            f"{match.account_name}. Confirm that this statement is a different account before posting."
        )


def _raise_if_approved_envelope_incomplete(statement: StatementSummary) -> None:
    if statement.account_id is None:
        raise ValidationFailedError(
            "Account mapping required before posting. Confirm the statement account before posting."
        )
    if not (statement.currency or "").strip():
        raise ValidationFailedError(
            "Statement currency required before posting. Confirm the source currency before posting."
        )
    if statement.period_start is None or statement.period_end is None:
        raise ValidationFailedError(
            "Statement period required before posting. Confirm the source date range before posting."
        )
    if statement.period_start > statement.period_end:
        raise ValidationFailedError("Statement period is invalid. Confirm the source date range before posting.")
    if statement.opening_balance is None or statement.closing_balance is None:
        raise ValidationFailedError(
            "Statement opening and closing balances required before approval. Confirm the source balances first."
        )


# PARSED is the status that waits for a review. APPROVED passes too: the auto-approve sets it as the candidate mark
# before it posts (`auto_approve_parsed_candidate`), and a repeated approve posts nothing new. Any other status, such
# as the PARSING of a rerun, must not be approved: its entries would disagree with the statement.
_APPROVABLE_STATUSES = frozenset({BankStatementStatus.PARSED, BankStatementStatus.APPROVED})


async def approve_statement_with_transactions(
    db: AsyncSession,
    statement_id: UUID,
    user_id: UUID,
    *,
    ignore_run_id: UUID | None = None,
    statement: StatementSummary | None = None,
    expected_source_result_digest: str | None = None,
    released_by_a_person: Callable[[AsyncSession, Sequence[UUID]], Awaitable[set[UUID]]] | None = None,
) -> tuple[StatementSummary, list[AtomicTransaction]]:
    """Validate the statement, mark it APPROVED and return the rows to post.

    A repeated approval of an APPROVED statement posts nothing new, so it leaves out the rows that
    ``released_by_a_person`` names: a person voided their entries since.
    """
    await acquire_user_statement_approval_lock(db, user_id)
    if statement is None:
        statement = await _get_statement_for_update(db, statement_id, user_id)
    # An active run changes the statement under the approve, whatever its status says: a rerun parses it again, or a
    # classify run writes answers. The route answers 409 with its id. Only the auto-approve of a classify run passes
    # `ignore_run_id`: that run ends in the transaction of its approve.
    active_run = await get_active_run(db, statement_id)
    if active_run is not None and active_run.id != ignore_run_id:
        raise ActiveRunExists(active_run.id)
    current_result = (
        await get_current_statement_extraction_result(
            db, user_id=user_id, statement_id=statement_id, statement=statement
        )
        if (expected_source_result_digest is not None or statement.current_extraction_result_id is not None)
        else None
    )
    current_digest = current_result.content_digest if current_result is not None else None
    if expected_source_result_digest is not None:
        if current_digest is None or current_digest != expected_source_result_digest:
            raise ConflictError("Extraction result changed since you opened this page. Reload and review again.")
    if statement.status not in _APPROVABLE_STATUSES:
        raise ValidationFailedError(
            f"Statement cannot be approved while its status is {statement.status.value}. Reload the statement."
        )
    await require_current_statement_envelope_trust(db, statement=statement)
    _raise_if_approved_envelope_incomplete(statement)
    transactions = await resolve_statement_transactions(db, statement)
    validation_result = await validate_balance_chain(
        db,
        statement_id,
        statement=statement,
        transactions=transactions,
        include_previous_statement=False,
    )

    _raise_if_balance_chain_invalid(validation_result)
    await _raise_if_statement_conflicts_unresolved(db, statement, transactions, current_result_digest=current_digest)

    if statement.status == BankStatementStatus.APPROVED and released_by_a_person is not None:
        released = await released_by_a_person(db, [txn.id for txn in transactions])
        transactions = [txn for txn in transactions if txn.id not in released]

    statement.stage1_status = Stage1Status.APPROVED
    statement.stage1_reviewed_at = datetime.now(UTC)
    statement.balance_validation_result = validation_result
    statement.status = BankStatementStatus.APPROVED
    await db.flush()
    return statement, transactions


async def reject_statement(
    db: AsyncSession, statement_id: UUID, user_id: UUID, reason: str | None = None
) -> StatementSummary:
    statement = await _get_statement_for_update(db, statement_id, user_id)
    statement.stage1_status = Stage1Status.REJECTED
    statement.stage1_reviewed_at = datetime.now(UTC)
    statement.status = BankStatementStatus.REJECTED
    statement.clear_conflict_resolution()
    if reason:
        statement.validation_error = reason
    await db.flush()
    return statement


async def resolve_statement_conflicts(
    db: AsyncSession,
    statement_id: UUID,
    user_id: UUID,
    *,
    expected_source_result_digest: str | None = None,
) -> StatementSummary:
    statement = await _get_statement_for_update(db, statement_id, user_id)
    active_run = await get_active_run(db, statement_id)
    if active_run is not None:
        raise ActiveRunExists(active_run.id)
    if statement.status != BankStatementStatus.PARSED:
        raise ValidationFailedError(
            f"Statement conflicts cannot be resolved while status is {statement.status.value}. Reload the statement."
        )
    current_result = (
        await get_current_statement_extraction_result(
            db, user_id=user_id, statement_id=statement_id, statement=statement
        )
        if statement.current_extraction_result_id is not None
        else None
    )
    current_digest = current_result.content_digest if current_result is not None else None
    if expected_source_result_digest is not None:
        if current_digest is None or current_digest != expected_source_result_digest:
            raise ConflictError("Extraction result changed since you opened this page. Reload and review again.")
    transactions = await resolve_statement_transactions(db, statement)
    other_matches = await find_other_account_statement_matches(db, statement, transactions)
    resolved_at = datetime.now(UTC)
    statement.stage1_conflicts_resolved_at = resolved_at
    meta = dict(statement.extraction_metadata) if isinstance(statement.extraction_metadata, dict) else {}
    meta[STAGE1_CONFLICT_RESOLUTION_META_KEY] = {
        "resolved_at": resolved_at.isoformat(),
        "source_result_digest": current_digest,
        "matched_statement_ids": sorted(str(match.statement_id) for match in other_matches),
    }
    statement.extraction_metadata = meta
    await db.flush()
    return statement


def find_statement_review_conflicts(
    transactions: list[AtomicTransaction],
) -> tuple[list[AtomicTransaction], list[AtomicTransaction]]:
    """Identify duplicate and opposite-direction transfer-pair candidates within a statement."""
    dup_groups: dict[tuple[Any, ...], list[AtomicTransaction]] = {}
    transfer_groups: dict[tuple[Any, ...], list[AtomicTransaction]] = {}
    for txn in transactions:
        direction = _direction_val(txn.direction)
        balance_key = None if txn.balance_after is None else txn.balance_after.normalize()
        dedup_key = (txn.txn_date, txn.description.casefold(), txn.amount.copy_abs(), direction, balance_key)
        dup_groups.setdefault(dedup_key, []).append(txn)

        transfer_key = (txn.txn_date, txn.amount.copy_abs())
        transfer_groups.setdefault(transfer_key, []).append(txn)

    duplicate_ids: set[int] = set()
    for group in dup_groups.values():
        if len(group) > 1:
            duplicate_ids.update(id(txn) for txn in group)

    transfer_ids: set[int] = set()
    for group in transfer_groups.values():
        if len({_direction_val(txn.direction) for txn in group}) > 1:
            transfer_ids.update(id(txn) for txn in group)

    duplicates = [txn for txn in transactions if id(txn) in duplicate_ids]
    transfer_pairs = [txn for txn in transactions if id(txn) in transfer_ids]
    return duplicates, transfer_pairs
