"""The rows of a statement file, and what they lead to from its opening balance."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit.money import to_money
from src.extraction.base.read_models import StatementSummaryView
from src.extraction.base.source_vocabulary import BankStatementStatus, TransactionDirection
from src.extraction.extension.source_document_links import (
    atomic_txn_matches_document,
)
from src.extraction.extension.statement_results import (
    get_current_statement_extraction_result,
)
from src.extraction.extension.transaction_identity import (
    resolve_transaction_identity,
    source_custody_scope,
    versioned_transaction_hash,
)
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.layer2 import AtomicTransaction, AtomicTransactionIdentity
from src.extraction.orm.statement_summary import StatementSummary
from src.platform import ValidationFailedError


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
            raise ValidationFailedError("The current reading of this file is missing")
        payload = current_result.to_payload()
    elif isinstance(metadata, dict) and "statement_extraction_result" in metadata:
        raise ValidationFailedError("This file was read before its readings were kept: run it again")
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
            raise ValidationFailedError("The stored rows do not match the current reading of this file: run it again")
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


@dataclass(frozen=True, slots=True)
class _QuarantinedBalanceRow:
    """Lightweight transaction projection for quarantined review balance consistency."""

    amount: Decimal
    direction: str
    currency: str


def _quarantined_balance_rows(statement: StatementSummaryView) -> list[_QuarantinedBalanceRow]:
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


async def lock_user_statements(db: AsyncSession, user_id: UUID) -> None:
    """One file of a user goes into the books at a time, so that two never make the same account (#2966)."""
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    lock_key = int.from_bytes(hashlib.sha256(f"statement_approval:{user_id}".encode()).digest()[:8], "big", signed=True)
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})


def stated_balances(statement: StatementSummaryView, transactions: Sequence[AtomicTransaction]) -> list[dict[str, Any]]:
    """Each currency of a file: its opening and closing as printed, and what its rows lead to from the opening."""
    rows: Sequence[Any] = transactions or _quarantined_balance_rows(statement)
    nets: dict[str, Decimal] = {}
    for row in rows:
        currency = row.currency.strip().upper()
        nets[currency] = nets.get(currency, Decimal("0")) + _signed_txn_amount(row)
    printed = {
        balance.currency.code: (balance.opening.amount, balance.closing.amount)
        for balance in statement.typed_currency_balances()
    }
    opening, closing = statement.effective_opening_balance(), statement.closing_balance
    if not printed and statement.currency and (opening is not None or closing is not None):
        printed = {statement.currency.strip().upper(): (opening, closing)}
    return [
        {
            "currency": currency,
            "opening_balance": opening,
            "closing_balance": closing,
            "rows_lead_to": None if opening is None else opening + nets.get(currency, Decimal("0")),
        }
        for currency in sorted({*printed, *nets})
        for opening, closing in [printed.get(currency, (None, None))]
    ]


@dataclass(frozen=True, slots=True)
class OpenFile:
    statement_id: UUID
    # What the file leaves open, as one sentence that starts with its name.
    says: str
    # The money that the rows leave open, where that is what is open.
    amount: Decimal | None = None
    currency: str | None = None


async def list_open_files(db: AsyncSession, user_id: UUID, until: date) -> list[OpenFile]:
    """The files up to ``until`` that leave something open: could not be read, not in the books, or rows that do not
    lead to the printed closing. In this order."""
    found = await db.execute(
        select(StatementSummary, UploadedDocument.original_filename)
        .join(UploadedDocument, UploadedDocument.id == StatementSummary.uploaded_document_id)
        .where(
            StatementSummary.user_id == user_id,
            StatementSummary.status.in_(
                (BankStatementStatus.REJECTED, BankStatementStatus.PARSED, BankStatementStatus.APPROVED)
            ),
            or_(StatementSummary.period_end.is_(None), StatementSummary.period_end <= until),
            or_(
                StatementSummary.status != BankStatementStatus.APPROVED,
                StatementSummary.balance_validated.is_not(True),
            ),
        )
        .order_by(
            StatementSummary.status != BankStatementStatus.REJECTED,
            StatementSummary.status != BankStatementStatus.PARSED,
            UploadedDocument.original_filename,
            StatementSummary.id,
        )
    )
    files = []
    for statement, name in found.all():
        if statement.status is BankStatementStatus.REJECTED:
            files.append(OpenFile(statement.id, f"{name} could not be read."))
        elif statement.status is BankStatementStatus.PARSED:
            says = f"{name} is not in the books yet. {statement.validation_error or ''}".rstrip()
            files.append(OpenFile(statement.id, says))
        else:
            left = [
                (of["currency"], of["closing_balance"] - of["rows_lead_to"])
                for of in stated_balances(statement, await resolve_statement_transactions(db, statement))
                if None not in (of["closing_balance"], of["rows_lead_to"])
                and to_money(of["closing_balance"] - of["rows_lead_to"])
            ]
            if left:
                open_ = ", ".join(f"{currency} {amount:.2f}" for currency, amount in left)
                says = f"{name} leaves {open_} open: its rows do not lead to the printed closing."
                files.append(OpenFile(statement.id, says, left[0][1], left[0][0]))
    return files
