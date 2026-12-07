"""Evidence Graph lineage routes."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Query

import src.routers.statements as _pkg
from src.deps import ReadCtx
from src.extraction import DEFAULT_MAX_DEPTH, EvidenceLineageQueryError
from src.platform import ConflictError, DomainError
from src.schemas.evidence import (
    EvidenceLineageBlocker,
    EvidenceLineageDirection,
    EvidenceLineageError,
    EvidenceLineageResponse,
)

router = APIRouter()


@router.get("/evidence-lineage", response_model=EvidenceLineageResponse)
async def get_evidence_lineage(
    ctx: ReadCtx,
    entity_type: str = Query(..., min_length=1, max_length=100),
    entity_id: UUID = Query(...),
    node_kind: str | None = Query(default=None, min_length=1, max_length=50),
    direction: EvidenceLineageDirection = Query(default="both"),
    max_depth: int = Query(default=DEFAULT_MAX_DEPTH, ge=0, le=DEFAULT_MAX_DEPTH),
) -> EvidenceLineageResponse:
    """Return bounded user-owned Evidence Graph lineage around one entity anchor."""
    try:
        bundle = await _pkg.load_evidence_lineage(
            ctx.db,
            user_id=ctx.user_id,
            entity_type=entity_type,
            entity_id=entity_id,
            node_kind=node_kind,
            direction=direction,
            max_depth=max_depth,
        )
    except EvidenceLineageQueryError as exc:
        mat_blockers = [EvidenceLineageBlocker(code=b.code, message=b.message) for b in exc.blockers]
        err = EvidenceLineageError(message=exc.message, blockers=mat_blockers)
        if exc.status_code == 409:
            raise ConflictError(err.message, detail_payload=err.model_dump()) from exc
        raise DomainError(err.message, status_code=exc.status_code, detail_payload=err.model_dump()) from exc

    blockers = [EvidenceLineageBlocker(code=b.code, message=b.message) for b in bundle.blockers]
    if bundle.anchor is None:
        return EvidenceLineageResponse(
            anchor=None,
            nodes=[],
            edges=[],
            blockers=blockers,
            max_depth=max_depth,
        )

    return EvidenceLineageResponse(
        anchor=_pkg._node_dto(bundle.anchor),
        nodes=[_pkg._node_dto(n) for n in bundle.nodes],
        edges=[
            *(_pkg._edge_dto(s, direction="upstream") for s in bundle.up_steps),
            *(_pkg._edge_dto(s, direction="downstream") for s in bundle.down_steps),
        ],
        blockers=blockers,
        max_depth=max_depth,
    )
