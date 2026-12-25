"""Read-only relational lineage traversal replacing the retired Evidence Graph sidecar."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import STATEMENT_SOURCE_TYPES, JournalEntrySourceType
from src.extraction.base.contribution import ResolvedStatementContribution
from src.extraction.base.source_vocabulary import BankStatementStatus
from src.extraction.base.types import extract_source_document_ids
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.layer2 import AtomicTransaction, AtomicTransactionSourceDocument
from src.extraction.orm.reviewed_statement_envelope import StatementExtractionResultRecord
from src.extraction.orm.source_row import SourceRow
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import (
    JournalEntryLike,
    JournalLineLike,
    OpeningPosition,
    get_journal_entry_by_id,
    get_journal_line_and_entry_by_line_id,
    get_owned_journal_entry_view,
    has_opening_position_journal,
    list_journal_entries_by_source_id,
    list_opening_positions,
)

DEFAULT_MAX_DEPTH = 6

ContributionResolver = Callable[..., Awaitable[ResolvedStatementContribution]]

_ENTITY_NODE_KINDS: dict[str, set[str]] = {
    "journal_line": {"ledger_line"},
    "journal_entry": {"ledger_entry"},
    "uploaded_document": {"source_document"},
    "atomic_transaction": {"atomic_fact"},
    "opening_position": {"atomic_fact"},
}

_SUPPORTED_NON_STATEMENT_SOURCES = {
    JournalEntrySourceType.MANUAL,
    JournalEntrySourceType.SYSTEM,
    JournalEntrySourceType.FX_REVALUATION,
}

_FAILURE_STATUS_BY_CODE = {
    "materialization_write_cap_reached": 503,
    "cross_user_lineage_blocked": 409,
    "unsupported_provenance": 422,
    "opening_authority_unproven": 409,
}

_MISSING_MSG = "No owned Evidence Graph node exists for this entity identity."


@dataclass(frozen=True, slots=True)
class RelationalLineageNode:
    """In-memory lineage node projected directly from authoritative business rows."""

    id: UUID
    node_kind: str
    entity_type: str
    entity_id: UUID
    properties: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RelationalLineageEdge:
    """In-memory directional lineage edge connecting two relational nodes."""

    id: UUID
    from_node_id: UUID
    to_node_id: UUID
    relation: str
    properties: dict[str, Any]


@dataclass(frozen=True, slots=True)
class EvidenceTraversalStep:
    """One hop reached from the lineage anchor along relational edges."""

    node: RelationalLineageNode
    edge: RelationalLineageEdge
    depth: int


@dataclass(frozen=True, slots=True)
class EvidenceLineageBlocker:
    """Explicit blocker emitted when relational provenance validation fails."""

    code: str
    message: str


EvidenceMaterializationBlocker = EvidenceLineageBlocker


class EvidenceLineageQueryError(Exception):
    """Raised when relational lineage resolution hits a cross-user or authority failure."""

    def __init__(
        self,
        *,
        status_code: int,
        message: str,
        blockers: Sequence[EvidenceLineageBlocker],
        has_writes: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.blockers = list(blockers)
        self.has_writes = has_writes


@dataclass(frozen=True, slots=True)
class EvidenceLineageBundle:
    """Bounded read-only relational lineage subgraph around an entity anchor."""

    anchor: RelationalLineageNode | None
    nodes: list[RelationalLineageNode]
    up_steps: list[EvidenceTraversalStep]
    down_steps: list[EvidenceTraversalStep]
    blockers: list[EvidenceLineageBlocker]
    has_writes: bool = False


def failure_status(blockers: Sequence[EvidenceLineageBlocker]) -> int | None:
    """Return the highest HTTP error status associated with a sequence of blockers."""
    statuses = [_FAILURE_STATUS_BY_CODE[b.code] for b in blockers if b.code in _FAILURE_STATUS_BY_CODE]
    return max(statuses) if statuses else None


def should_resolve_entity_lineage(*, entity_type: str, node_kind: str | None) -> bool:
    """Return True when (entity_type, node_kind) names a valid relational lineage target."""
    expected = _ENTITY_NODE_KINDS.get(entity_type)
    return expected is not None and (node_kind is None or node_kind in expected)


def _node_uuid(user_id: UUID, node_kind: str, entity_type: str, entity_id: UUID) -> UUID:
    return uuid5(NAMESPACE_URL, f"relational-node:{user_id}:{node_kind}:{entity_type}:{entity_id}")


def _edge_uuid(user_id: UUID, from_node_id: UUID, relation: str, to_node_id: UUID) -> UUID:
    return uuid5(NAMESPACE_URL, f"relational-edge:{user_id}:{from_node_id}:{relation}:{to_node_id}")


def _make_node(
    user_id: UUID, *, node_kind: str, entity_type: str, entity_id: UUID, properties: dict[str, Any]
) -> RelationalLineageNode:
    return RelationalLineageNode(
        id=_node_uuid(user_id, node_kind, entity_type, entity_id),
        node_kind=node_kind,
        entity_type=entity_type,
        entity_id=entity_id,
        properties=properties,
    )


def _make_edge(
    user_id: UUID,
    *,
    from_node: RelationalLineageNode,
    to_node: RelationalLineageNode,
    relation: str,
    properties: dict[str, Any] | None = None,
) -> RelationalLineageEdge:
    return RelationalLineageEdge(
        id=_edge_uuid(user_id, from_node.id, relation, to_node.id),
        from_node_id=from_node.id,
        to_node_id=to_node.id,
        relation=relation,
        properties=properties or {"adapter": "relational_lineage"},
    )


def doc_node_props(doc: UploadedDocument) -> dict[str, Any]:
    return {
        "document_type": doc.document_type.value,
        "original_filename": doc.original_filename,
        "file_hash": doc.file_hash,
    }


def txn_node_props(txn: AtomicTransaction) -> dict[str, Any]:
    return {
        "dedup_hash": txn.dedup_hash,
        "txn_date": txn.txn_date.isoformat(),
        "direction": txn.direction.value,
        "amount": str(txn.amount),
        "currency": txn.currency,
    }


def entry_node_props(entry: JournalEntryLike) -> dict[str, Any]:
    return {
        "source_type": entry.source_type.value,
        "source_id": str(entry.source_id) if entry.source_id else None,
        "status": entry.status.value,
    }


def line_node_props(line: JournalLineLike) -> dict[str, Any]:
    return {
        "journal_entry_id": str(line.journal_entry_id),
        "account_id": str(line.account_id),
        "direction": line.direction.value,
        "amount": str(line.amount),
        "currency": line.currency,
    }


def _opening_props(position: OpeningPosition, document: UploadedDocument | None) -> dict[str, Any]:
    return {
        "account_id": str(position.account_id),
        "amount": str(position.amount),
        "currency": position.currency,
        "effective_date": position.effective_date.isoformat(),
        "decision_id": str(position.decision.decision_id) if position.decision else None,
        "source_decision_id": str(position.source_decision.decision_id) if position.source_decision else None,
        "source_document_id": str(document.id) if document else None,
        "journal_entry_id": str(position.journal_entry_id) if position.journal_entry_id else None,
    }


async def _resolve_opening_position(
    db: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    contribution_resolver: ContributionResolver | None,
    require_exists: bool,
) -> tuple[OpeningPosition, UploadedDocument | None] | None:
    positions = await list_opening_positions(db, user_id=user_id, as_of=date.max)
    position = next((item for item in positions if item.account_id == account_id), None)
    if position is None:
        if require_exists:
            raise EvidenceLineageQueryError(
                status_code=409,
                message="Opening lineage no longer has current source authority.",
                blockers=[EvidenceLineageBlocker("opening_authority_unproven", "No current owned opening position.")],
            )
        return None
    if position.state != "authoritative" or position.decision is None:
        raise EvidenceLineageQueryError(
            status_code=409,
            message="Opening lineage no longer has current source authority.",
            blockers=[
                EvidenceLineageBlocker("opening_authority_unproven", "Opening position authority is not current.")
            ],
        )
    if position.source_decision is None:
        return position, None
    source_ref = position.source_decision
    if source_ref.target.kind not in {"statement_extraction_result", "reviewed_statement_envelope"}:
        raise EvidenceLineageQueryError(
            status_code=409,
            message="Opening lineage no longer has current source authority.",
            blockers=[EvidenceLineageBlocker("opening_authority_unproven", "Opening source decision has no owner.")],
        )
    summaries = (
        (
            await db.execute(
                select(StatementSummary)
                .join(
                    StatementExtractionResultRecord,
                    StatementExtractionResultRecord.id == StatementSummary.current_extraction_result_id,
                )
                .where(
                    StatementSummary.user_id == user_id,
                    StatementExtractionResultRecord.user_id == user_id,
                    StatementExtractionResultRecord.statement_id == StatementSummary.id,
                    StatementExtractionResultRecord.payload["result_id"].astext == source_ref.target.id,
                    StatementSummary.account_id == account_id,
                    StatementSummary.status != BankStatementStatus.RETIRED,
                )
            )
        )
        .scalars()
        .all()
    )
    if len(summaries) != 1:
        raise EvidenceLineageQueryError(
            status_code=409,
            message="Opening lineage no longer has current source authority.",
            blockers=[
                EvidenceLineageBlocker("opening_authority_unproven", "Opening source is not a current owned statement.")
            ],
        )
    if contribution_resolver is None:
        doc = (
            await db.get(UploadedDocument, summaries[0].uploaded_document_id)
            if summaries[0].uploaded_document_id is not None
            else None
        )
        if doc is None or doc.user_id != user_id:
            raise EvidenceLineageQueryError(
                status_code=409,
                message="Opening lineage no longer has current source authority.",
                blockers=[
                    EvidenceLineageBlocker(
                        "opening_authority_unproven", "Opening source document identity cannot be verified."
                    )
                ],
            )
        return position, doc

    contribution = await contribution_resolver(db, user_id=user_id, statement_id=summaries[0].id)
    if (
        contribution.state != "authoritative"
        or contribution.decision != source_ref
        or contribution.account_id != account_id
        or contribution.source_document_id is None
    ):
        raise EvidenceLineageQueryError(
            status_code=409,
            message="Opening lineage no longer has current source authority.",
            blockers=[
                EvidenceLineageBlocker(
                    "opening_authority_unproven", "Opening source decision no longer authorizes its statement."
                )
            ],
        )
    document = await db.get(UploadedDocument, contribution.source_document_id)
    if (
        document is None
        or document.user_id != user_id
        or contribution.source_result is None
        or document.file_hash != contribution.source_result.source_content_digest
    ):
        raise EvidenceLineageQueryError(
            status_code=409,
            message="Opening lineage no longer has current source authority.",
            blockers=[
                EvidenceLineageBlocker(
                    "opening_authority_unproven", "Opening source document identity cannot be verified."
                )
            ],
        )
    return position, document


async def _docs_for_transaction(
    db: AsyncSession,
    *,
    user_id: UUID,
    txn: AtomicTransaction,
    blockers: list[EvidenceLineageBlocker],
) -> list[UploadedDocument]:
    linked = list(
        (
            await db.execute(
                select(UploadedDocument)
                .join(
                    AtomicTransactionSourceDocument,
                    AtomicTransactionSourceDocument.uploaded_document_id == UploadedDocument.id,
                )
                .where(AtomicTransactionSourceDocument.atomic_txn_id == txn.id, UploadedDocument.user_id == user_id)
                .order_by(
                    AtomicTransactionSourceDocument.ordinal.asc(),
                    AtomicTransactionSourceDocument.uploaded_document_id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    if linked:
        return linked
    doc_ids = extract_source_document_ids(txn.source_documents)
    if not doc_ids:
        return []
    by_id = {
        doc.id: doc
        for doc in (
            await db.execute(
                select(UploadedDocument).where(UploadedDocument.user_id == user_id, UploadedDocument.id.in_(doc_ids))
            )
        )
        .scalars()
        .all()
    }
    resolved: list[UploadedDocument] = []
    for doc_id in doc_ids:
        doc = by_id.get(doc_id)
        if doc is None:
            blocker = EvidenceLineageBlocker(
                "entity_missing",
                "Legacy atomic source document does not resolve to an owned uploaded document.",
            )
            if blocker not in blockers:
                blockers.append(blocker)
        else:
            resolved.append(doc)
    return resolved


async def _link_documents_to_statements(
    db: AsyncSession, *, user_id: UUID, nodes: Iterable[RelationalLineageNode]
) -> None:
    """Name on each source document node the statement through which its original file is read.

    One file can hold several accounts, each with its own statement: the statement of an account that the
    graph's journal lines use is preferred. A retired statement is not named, its page does not open.
    """
    nodes = list(nodes)
    documents = {node.entity_id: node for node in nodes if node.node_kind == "source_document"}
    if not documents:
        return
    used_accounts = {node.properties.get("account_id") for node in nodes if node.node_kind == "ledger_line"}
    hashes = {node.properties["file_hash"]: document_id for document_id, node in documents.items()}
    rows = (
        await db.execute(
            select(
                StatementSummary.id,
                StatementSummary.uploaded_document_id,
                StatementSummary.file_hash,
                StatementSummary.account_id,
            )
            .where(
                StatementSummary.user_id == user_id,
                StatementSummary.status != BankStatementStatus.RETIRED,
                or_(
                    StatementSummary.uploaded_document_id.in_(documents),
                    and_(StatementSummary.uploaded_document_id.is_(None), StatementSummary.file_hash.in_(hashes)),
                ),
            )
            .order_by(StatementSummary.sub_account_key, StatementSummary.id)
        )
    ).all()
    for row in sorted(rows, key=lambda item: str(item.account_id) not in used_accounts):
        document_id = row.uploaded_document_id or hashes[row.file_hash]
        documents[document_id].properties.setdefault("statement_id", str(row.id))


class _GraphAccumulator:
    def __init__(self, user_id: UUID) -> None:
        self.user_id = user_id
        self.nodes: dict[UUID, RelationalLineageNode] = {}
        self.adj_up: dict[UUID, list[tuple[RelationalLineageNode, RelationalLineageEdge]]] = {}
        self.adj_down: dict[UUID, list[tuple[RelationalLineageNode, RelationalLineageEdge]]] = {}
        self._edge_keys: set[tuple[UUID, UUID, str]] = set()

    def add_node(
        self, *, node_kind: str, entity_type: str, entity_id: UUID, properties: dict[str, Any]
    ) -> RelationalLineageNode:
        node = _make_node(
            self.user_id,
            node_kind=node_kind,
            entity_type=entity_type,
            entity_id=entity_id,
            properties=properties,
        )
        self.nodes.setdefault(node.id, node)
        return self.nodes[node.id]

    def add_edge(
        self,
        *,
        from_node: RelationalLineageNode,
        to_node: RelationalLineageNode,
        relation: str,
        properties: dict[str, Any] | None = None,
    ) -> None:
        key = (from_node.id, to_node.id, relation)
        if key in self._edge_keys:
            return
        self._edge_keys.add(key)
        edge = _make_edge(self.user_id, from_node=from_node, to_node=to_node, relation=relation, properties=properties)
        self.adj_down.setdefault(from_node.id, []).append((to_node, edge))
        self.adj_up.setdefault(to_node.id, []).append((from_node, edge))

    def traverse(
        self,
        anchor: RelationalLineageNode,
        *,
        adjacency: dict[UUID, list[tuple[RelationalLineageNode, RelationalLineageEdge]]],
        max_depth: int,
    ) -> list[EvidenceTraversalStep]:
        if max_depth <= 0:
            return []
        steps: list[EvidenceTraversalStep] = []
        visited_nodes: set[UUID] = {anchor.id}
        queue: list[tuple[UUID, int]] = [(anchor.id, 0)]
        while queue:
            current_id, depth = queue.pop(0)
            if depth >= max_depth:
                continue
            for neighbor, edge in adjacency.get(current_id, ()):
                if neighbor.id in visited_nodes:
                    continue
                visited_nodes.add(neighbor.id)
                steps.append(EvidenceTraversalStep(node=neighbor, edge=edge, depth=depth + 1))
                queue.append((neighbor.id, depth + 1))
        return steps


def _missing_bundle() -> EvidenceLineageBundle:
    return EvidenceLineageBundle(
        anchor=None,
        nodes=[],
        up_steps=[],
        down_steps=[],
        blockers=[EvidenceLineageBlocker(code="graph_node_missing", message=_MISSING_MSG)],
        has_writes=False,
    )


async def _add_source_of_book_entry(
    db: AsyncSession, *, acc: _GraphAccumulator, entry: JournalEntryLike, entry_node: RelationalLineageNode
) -> None:
    """The row that the entry is of and its file. An entry of a printed balance names the statement alone."""
    row = await db.scalar(select(SourceRow).where(SourceRow.user_id == entry.user_id, SourceRow.id == entry.source_id))
    booked = entry_node
    if row is not None:
        booked = acc.add_node(
            node_kind="atomic_fact",
            entity_type="source_row",
            entity_id=row.id,
            properties={
                "txn_date": row.on.isoformat(),
                "direction": "IN" if row.money_in else "OUT",
                "amount": str(row.amount),
                "currency": row.currency,
            },
        )
        acc.add_edge(from_node=booked, to_node=entry_node, relation="posted_as")
    doc = await db.scalar(
        select(UploadedDocument)
        .join(StatementSummary, StatementSummary.uploaded_document_id == UploadedDocument.id)
        .where(
            StatementSummary.user_id == entry.user_id,
            StatementSummary.id == (row.statement_id if row is not None else entry.source_id),
        )
    )
    if doc is not None:
        doc_node = acc.add_node(
            node_kind="source_document",
            entity_type="uploaded_document",
            entity_id=doc.id,
            properties=doc_node_props(doc),
        )
        acc.add_edge(from_node=doc_node, to_node=booked, relation="supports")


async def _populate_entry_lineage(
    db: AsyncSession,
    *,
    acc: _GraphAccumulator,
    user_id: UUID,
    entry: JournalEntryLike,
    direction: str,
    contribution_resolver: ContributionResolver | None,
    blockers: list[EvidenceLineageBlocker],
) -> RelationalLineageNode:
    entry_node = acc.add_node(
        node_kind="ledger_entry",
        entity_type="journal_entry",
        entity_id=entry.id,
        properties=entry_node_props(entry),
    )
    if direction in {"downstream", "both"}:
        for line in entry.lines:
            line_node = acc.add_node(
                node_kind="ledger_line",
                entity_type="journal_line",
                entity_id=line.id,
                properties=line_node_props(line),
            )
            acc.add_edge(from_node=entry_node, to_node=line_node, relation="contains")
    if direction not in {"upstream", "both"}:
        return entry_node
    if entry.source_type is JournalEntrySourceType.BOOK:
        await _add_source_of_book_entry(db, acc=acc, entry=entry, entry_node=entry_node)
        return entry_node

    if entry.source_id is None:
        positions = await list_opening_positions(db, user_id=user_id, as_of=date.max)
        matched_pos = next((p for p in positions if p.journal_entry_id == entry.id), None)
        if matched_pos is None and await has_opening_position_journal(db, user_id=user_id, journal_entry_id=entry.id):
            raise EvidenceLineageQueryError(
                status_code=409,
                message="Opening lineage no longer has current source authority.",
                blockers=[
                    EvidenceLineageBlocker(
                        "opening_authority_unproven", "Opening entry authority is no longer current."
                    )
                ],
            )
        if matched_pos is not None:
            resolved = await _resolve_opening_position(
                db,
                user_id=user_id,
                account_id=matched_pos.account_id,
                contribution_resolver=contribution_resolver,
                require_exists=True,
            )
            assert resolved is not None
            pos, doc = resolved
            open_node = acc.add_node(
                node_kind="atomic_fact",
                entity_type="opening_position",
                entity_id=pos.account_id,
                properties=_opening_props(pos, doc),
            )
            acc.add_edge(
                from_node=open_node,
                to_node=entry_node,
                relation="posted_as",
                properties={"adapter": "opening_position"},
            )
            if doc is not None:
                doc_node = acc.add_node(
                    node_kind="source_document",
                    entity_type="uploaded_document",
                    entity_id=doc.id,
                    properties=doc_node_props(doc),
                )
                acc.add_edge(
                    from_node=doc_node,
                    to_node=open_node,
                    relation="supports",
                    properties={"adapter": "opening_position"},
                )
        elif entry.source_type not in _SUPPORTED_NON_STATEMENT_SOURCES:
            raise EvidenceLineageQueryError(
                status_code=422,
                message="Evidence Graph materialization could not complete for this entity.",
                blockers=[
                    EvidenceLineageBlocker(
                        "unsupported_provenance",
                        f"Unsupported journal source type for relational lineage: {entry.source_type.value}.",
                    )
                ],
            )
        return entry_node

    txn = (
        await db.execute(
            select(AtomicTransaction).where(
                AtomicTransaction.user_id == user_id, AtomicTransaction.id == entry.source_id
            )
        )
    ).scalar_one_or_none()
    if txn is not None:
        txn_node = acc.add_node(
            node_kind="atomic_fact",
            entity_type="atomic_transaction",
            entity_id=txn.id,
            properties=txn_node_props(txn),
        )
        acc.add_edge(
            from_node=txn_node,
            to_node=entry_node,
            relation="posted_as",
            properties={"adapter": "relational_lineage"},
        )
        for doc in await _docs_for_transaction(db, user_id=user_id, txn=txn, blockers=blockers):
            doc_node = acc.add_node(
                node_kind="source_document",
                entity_type="uploaded_document",
                entity_id=doc.id,
                properties=doc_node_props(doc),
            )
            acc.add_edge(
                from_node=doc_node,
                to_node=txn_node,
                relation="deduped_into",
                properties={"dedup_hash": txn.dedup_hash, "adapter": "relational_lineage"},
            )
        return entry_node

    if entry.source_type in STATEMENT_SOURCE_TYPES:
        blockers.append(
            EvidenceLineageBlocker("entity_missing", "Journal entry source_id does not resolve to an owned source.")
        )
    elif entry.source_type not in _SUPPORTED_NON_STATEMENT_SOURCES:
        raise EvidenceLineageQueryError(
            status_code=422,
            message="Evidence Graph materialization could not complete for this entity.",
            blockers=[
                EvidenceLineageBlocker(
                    "unsupported_provenance",
                    f"Unsupported journal source type for relational lineage: {entry.source_type.value}.",
                )
            ],
        )
    return entry_node


async def _populate_atomic_downstream(
    db: AsyncSession,
    *,
    acc: _GraphAccumulator,
    user_id: UUID,
    txn: AtomicTransaction,
    txn_node: RelationalLineageNode,
) -> None:
    entries = await list_journal_entries_by_source_id(
        db,
        user_id=user_id,
        source_id=txn.id,
        include_lines=True,
    )
    for entry in entries:
        entry_node = acc.add_node(
            node_kind="ledger_entry",
            entity_type="journal_entry",
            entity_id=entry.id,
            properties=entry_node_props(entry),
        )
        acc.add_edge(from_node=txn_node, to_node=entry_node, relation="posted_as")
        for line in entry.lines:
            line_node = acc.add_node(
                node_kind="ledger_line",
                entity_type="journal_line",
                entity_id=line.id,
                properties=line_node_props(line),
            )
            acc.add_edge(from_node=entry_node, to_node=line_node, relation="contains")


async def load_relational_lineage(
    db: AsyncSession,
    *,
    user_id: UUID,
    entity_type: str,
    entity_id: UUID,
    node_kind: str | None = None,
    direction: str = "both",
    max_depth: int = DEFAULT_MAX_DEPTH,
    contribution_resolver: ContributionResolver | None = None,
) -> EvidenceLineageBundle:
    """Resolve bounded read-only relational lineage directly from business tables."""
    if not should_resolve_entity_lineage(entity_type=entity_type, node_kind=node_kind):
        return _missing_bundle()

    acc = _GraphAccumulator(user_id)
    blockers: list[EvidenceLineageBlocker] = []
    anchor: RelationalLineageNode | None = None

    if entity_type == "journal_line":
        row = await get_journal_line_and_entry_by_line_id(db, entity_id)
        if row is None:
            return _missing_bundle()
        line, entry = row
        if entry.user_id != user_id:
            raise EvidenceLineageQueryError(
                status_code=409,
                message="Evidence Graph materialization could not complete for this entity.",
                blockers=[
                    EvidenceLineageBlocker("cross_user_lineage_blocked", "Journal line belongs to another user.")
                ],
            )
        full_entry = await get_journal_entry_by_id(db, entry.id, include_lines=True)
        assert full_entry is not None
        entry_node = await _populate_entry_lineage(
            db,
            acc=acc,
            user_id=user_id,
            entry=full_entry,
            direction="both",
            contribution_resolver=contribution_resolver,
            blockers=blockers,
        )
        anchor = acc.nodes.get(_node_uuid(user_id, "ledger_line", "journal_line", line.id)) or acc.add_node(
            node_kind="ledger_line",
            entity_type="journal_line",
            entity_id=line.id,
            properties=line_node_props(line),
        )
        acc.add_edge(from_node=entry_node, to_node=anchor, relation="contains")

    elif entity_type == "journal_entry":
        entry = await get_journal_entry_by_id(db, entity_id, include_lines=True)
        if entry is None:
            return _missing_bundle()
        if entry.user_id != user_id:
            raise EvidenceLineageQueryError(
                status_code=409,
                message="Evidence Graph materialization could not complete for this entity.",
                blockers=[
                    EvidenceLineageBlocker("cross_user_lineage_blocked", "Journal entry belongs to another user.")
                ],
            )
        anchor = await _populate_entry_lineage(
            db,
            acc=acc,
            user_id=user_id,
            entry=entry,
            direction=direction,
            contribution_resolver=contribution_resolver,
            blockers=blockers,
        )

    elif entity_type == "opening_position":
        resolved = await _resolve_opening_position(
            db,
            user_id=user_id,
            account_id=entity_id,
            contribution_resolver=contribution_resolver,
            require_exists=False,
        )
        if resolved is None:
            return _missing_bundle()
        pos, doc = resolved
        anchor = acc.add_node(
            node_kind="atomic_fact",
            entity_type="opening_position",
            entity_id=pos.account_id,
            properties=_opening_props(pos, doc),
        )
        if doc is not None and direction in {"upstream", "both"}:
            doc_node = acc.add_node(
                node_kind="source_document",
                entity_type="uploaded_document",
                entity_id=doc.id,
                properties=doc_node_props(doc),
            )
            acc.add_edge(
                from_node=doc_node,
                to_node=anchor,
                relation="supports",
                properties={"adapter": "opening_position"},
            )
        if pos.journal_entry_id is not None and direction in {"downstream", "both"}:
            entry = await get_owned_journal_entry_view(
                db,
                user_id=user_id,
                entry_id=pos.journal_entry_id,
                include_lines=True,
            )
            if entry is not None:
                entry_node = acc.add_node(
                    node_kind="ledger_entry",
                    entity_type="journal_entry",
                    entity_id=entry.id,
                    properties=entry_node_props(entry),
                )
                acc.add_edge(from_node=anchor, to_node=entry_node, relation="posted_as")
                for line in entry.lines:
                    line_node = acc.add_node(
                        node_kind="ledger_line",
                        entity_type="journal_line",
                        entity_id=line.id,
                        properties=line_node_props(line),
                    )
                    acc.add_edge(from_node=entry_node, to_node=line_node, relation="contains")

    elif entity_type == "atomic_transaction":
        txn = (
            await db.execute(
                select(AtomicTransaction).where(AtomicTransaction.user_id == user_id, AtomicTransaction.id == entity_id)
            )
        ).scalar_one_or_none()
        if txn is None:
            return _missing_bundle()
        anchor = acc.add_node(
            node_kind="atomic_fact",
            entity_type="atomic_transaction",
            entity_id=txn.id,
            properties=txn_node_props(txn),
        )
        if direction in {"upstream", "both"}:
            for doc in await _docs_for_transaction(db, user_id=user_id, txn=txn, blockers=blockers):
                doc_node = acc.add_node(
                    node_kind="source_document",
                    entity_type="uploaded_document",
                    entity_id=doc.id,
                    properties=doc_node_props(doc),
                )
                acc.add_edge(from_node=doc_node, to_node=anchor, relation="deduped_into")
        if direction in {"downstream", "both"}:
            await _populate_atomic_downstream(db, acc=acc, user_id=user_id, txn=txn, txn_node=anchor)

    elif entity_type == "uploaded_document":
        doc = (
            await db.execute(
                select(UploadedDocument).where(UploadedDocument.user_id == user_id, UploadedDocument.id == entity_id)
            )
        ).scalar_one_or_none()
        if doc is None:
            return _missing_bundle()
        anchor = acc.add_node(
            node_kind="source_document",
            entity_type="uploaded_document",
            entity_id=doc.id,
            properties=doc_node_props(doc),
        )
        if direction in {"downstream", "both"}:
            txns = list(
                (
                    await db.execute(
                        select(AtomicTransaction)
                        .join(
                            AtomicTransactionSourceDocument,
                            AtomicTransactionSourceDocument.atomic_txn_id == AtomicTransaction.id,
                        )
                        .where(
                            AtomicTransaction.user_id == user_id,
                            AtomicTransactionSourceDocument.uploaded_document_id == doc.id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            for txn in txns:
                txn_node = acc.add_node(
                    node_kind="atomic_fact",
                    entity_type="atomic_transaction",
                    entity_id=txn.id,
                    properties=txn_node_props(txn),
                )
                acc.add_edge(from_node=anchor, to_node=txn_node, relation="deduped_into")
                await _populate_atomic_downstream(db, acc=acc, user_id=user_id, txn=txn, txn_node=txn_node)

    assert anchor is not None
    up_steps = (
        acc.traverse(anchor, adjacency=acc.adj_up, max_depth=max_depth) if direction in {"upstream", "both"} else []
    )
    down_steps = (
        acc.traverse(anchor, adjacency=acc.adj_down, max_depth=max_depth) if direction in {"downstream", "both"} else []
    )
    visited: Iterable[RelationalLineageNode] = (anchor, *(s.node for s in up_steps), *(s.node for s in down_steps))
    nodes = list({n.id: n for n in visited}.values())
    await _link_documents_to_statements(db, user_id=user_id, nodes=nodes)
    return EvidenceLineageBundle(
        anchor=anchor,
        nodes=nodes,
        up_steps=up_steps,
        down_steps=down_steps,
        blockers=blockers,
        has_writes=False,
    )
