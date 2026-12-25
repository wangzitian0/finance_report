"""Versioned custody identity and conservative adoption of legacy atomic facts."""

from collections import defaultdict
from collections.abc import Collection
from datetime import datetime
from uuid import UUID

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction.base.normalization_engine import compute_transaction_identity_hash
from src.extraction.base.source_vocabulary import BankStatementStatus
from src.extraction.extension._base import ExtractionError
from src.extraction.extension.source_document_links import load_relational_txn_source_links
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.layer2 import AtomicTransaction, AtomicTransactionIdentity
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import get_account_by_id


#: Where a removed file keeps the hash that it gave up for a new upload of the same bytes.
REMOVED_FILE_HASH = "removed_file_hash"


class TransactionIdentityReviewRequired(ExtractionError):
    """Existing source identity cannot be adopted without a custody review."""


def versioned_transaction_hash(legacy_hash: str, currency: str, custody_scope: str) -> str:
    """Version salt prevents v1/v2 ambiguity without changing historical hashes."""
    return compute_transaction_identity_hash(legacy_hash, currency, custody_scope)


async def source_custody_scope(
    db: AsyncSession,
    *,
    user_id: UUID,
    document_id: UUID,
    account_id: UUID | None = None,
    scopes_of_row: Collection[str] = (),
) -> str:
    """Where the rows of a source are held. ``scopes_of_row`` tell it for a source that holds several accounts."""
    document = await db.get(UploadedDocument, document_id)
    if document is not None and document.user_id != user_id:
        raise ValueError("Transaction source belongs to another user")
    summaries = list(
        (
            await db.scalars(
                select(StatementSummary).where(
                    StatementSummary.user_id == user_id, StatementSummary.uploaded_document_id == document_id
                )
            )
        ).all()
    )
    bound_accounts = [s.account_id for s in summaries if s.account_id is not None]
    source_account = bound_accounts[0] if len(set(bound_accounts)) == 1 else None
    if account_id is not None and bound_accounts and account_id not in set(bound_accounts):
        raise TransactionIdentityReviewRequired("Transaction identity requires review: source custody changed")
    account_id = account_id or source_account
    if account_id is not None:
        account = await get_account_by_id(db, account_id)
        if account is None or account.user_id != user_id:
            raise ValueError("Transaction custody account belongs to another user or is missing")
        return f"account:{account_id}"
    recorded = {f"account:{bound}" for bound in bound_accounts} & set(scopes_of_row)
    if len(recorded) == 1:
        return recorded.pop()
    # Unknown custody is never a claim that two documents are the same account.
    if document is None:
        return f"source:{document_id}"
    # A removed file gave its hash to a new upload of the same bytes.
    return f"source:{(document.extraction_metadata or {}).get(REMOVED_FILE_HASH, document.file_hash)}"


def _age(row: AtomicTransaction) -> tuple[datetime, UUID]:
    return row.created_at, row.id


async def resolve_transaction_identity(
    db: AsyncSession, *, user_id: UUID, legacy_hash: str, currency: str, custody_scope: str
) -> tuple[str, AtomicTransaction | None]:
    """Serialize one v2 identity and conservatively resolve a historical alias."""
    identity_hash = versioned_transaction_hash(legacy_hash, currency, custody_scope)
    lock_id = int.from_bytes(bytes.fromhex(identity_hash)[:8], "big", signed=True)
    await db.execute(text("SELECT pg_advisory_xact_lock(:identity_lock)"), {"identity_lock": lock_id})
    alias = await db.get(AtomicTransactionIdentity, (user_id, "v2", identity_hash))
    if alias is not None:
        existing = await db.get(AtomicTransaction, alias.atomic_txn_id)
        if (
            existing is None
            or existing.user_id != user_id
            or existing.currency != currency
            or alias.currency != currency
            or alias.custody_scope != custody_scope
        ):
            raise TransactionIdentityReviewRequired("Transaction identity requires review: inconsistent alias")

    candidate_ids = select(AtomicTransactionIdentity.atomic_txn_id).where(
        AtomicTransactionIdentity.user_id == user_id, AtomicTransactionIdentity.legacy_hash == legacy_hash
    )
    candidates = list(
        (
            await db.scalars(
                select(AtomicTransaction).where(
                    AtomicTransaction.user_id == user_id,
                    or_(AtomicTransaction.dedup_hash == legacy_hash, AtomicTransaction.id.in_(candidate_ids)),
                )
            )
        ).all()
    )
    relational_links = await load_relational_txn_source_links(db, [candidate.id for candidate in candidates])
    recorded_scopes: dict[UUID, set[str]] = defaultdict(set)
    if candidates:
        for row_id, scope in await db.execute(
            select(AtomicTransactionIdentity.atomic_txn_id, AtomicTransactionIdentity.custody_scope).where(
                AtomicTransactionIdentity.user_id == user_id,
                AtomicTransactionIdentity.atomic_txn_id.in_([candidate.id for candidate in candidates]),
            )
        ):
            recorded_scopes[row_id].add(scope)
    compatible: list[AtomicTransaction] = []
    of_removed_files: list[AtomicTransaction] = []
    for candidate in candidates:
        if candidate.currency != currency:
            continue
        if candidate.id in relational_links:
            candidate_doc_ids = [doc_id for doc_id, _dt in relational_links[candidate.id]]
        else:
            sources = candidate.source_documents if isinstance(candidate.source_documents, list) else []
            candidate_doc_ids = []
            for source in sources:
                try:
                    candidate_doc_ids.append(UUID(source["doc_id"]))
                except (ValueError, KeyError, TypeError):
                    raise TransactionIdentityReviewRequired(
                        "Transaction identity requires review: incomplete legacy lineage"
                    ) from None
        standing: set[str] = set()
        removed: set[str] = set()
        for document_id in candidate_doc_ids:
            scope = await source_custody_scope(
                db, user_id=user_id, document_id=document_id, scopes_of_row=recorded_scopes[candidate.id]
            )
            summaries = list(
                await db.scalars(
                    select(StatementSummary).where(
                        StatementSummary.user_id == user_id, StatementSummary.uploaded_document_id == document_id
                    )
                )
            )
            was_removed = summaries and all(s.status is BankStatementStatus.RETIRED for s in summaries)
            (removed if was_removed else standing).add(scope)
            currencies = {
                stated
                for summary in summaries
                for stated in (summary.currency, *(bucket["currency"] for bucket in summary.currency_balances or ()))
                if stated
            }
            if currencies and currency not in currencies:
                raise TransactionIdentityReviewRequired(
                    "Transaction identity requires review: conflicting legacy currency"
                )
        if removed and not standing:
            # Nothing holds the row now. It comes back for the same file or the same account, with what a person said.
            if custody_scope in removed | recorded_scopes[candidate.id]:
                of_removed_files.append(candidate)
            continue
        if len(standing) != 1:
            raise TransactionIdentityReviewRequired("Transaction identity requires review: conflicting legacy custody")
        candidate_scope = next(iter(standing))
        if candidate_scope == custody_scope:
            compatible.append(candidate)
        elif candidate.dedup_hash == legacy_hash and (
            candidate_scope.startswith("source:") or custody_scope.startswith("source:")
        ):
            raise TransactionIdentityReviewRequired("Transaction identity requires review: missing legacy custody")
        # A v2 source-isolated fact or a proven different account is a novel
        # event. Its current source still requires custody review before posting.
    # Files that were read before they had an account can each hold a row for one event. The books count it once
    # (common/ledger/readme.md#repeated-rows), so any of the rows serves.
    usable = [*sorted(compatible, key=_age), *sorted(of_removed_files, key=_age)]
    if alias is None:
        return identity_hash, usable[0] if usable else None
    of_alias = next((row for row in usable if row.id == alias.atomic_txn_id), None)
    if of_alias is None:
        raise TransactionIdentityReviewRequired("Transaction identity requires review: alias custody no longer agrees")
    return identity_hash, of_alias


async def bind_transaction_identity(
    db: AsyncSession, *, transaction: AtomicTransaction, identity_hash: str, legacy_hash: str, custody_scope: str
) -> None:
    """Caller owns the identity lock and transaction; old hashes/UUIDs never change."""
    if await db.get(AtomicTransactionIdentity, (transaction.user_id, "v2", identity_hash)) is not None:
        return
    db.add(
        AtomicTransactionIdentity(
            user_id=transaction.user_id,
            identity_version="v2",
            identity_hash=identity_hash,
            legacy_hash=legacy_hash,
            atomic_txn_id=transaction.id,
            currency=transaction.currency,
            custody_scope=custody_scope,
        )
    )
