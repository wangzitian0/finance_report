from __future__ import annotations

from collections.abc import Callable
import re

CHECKPOINT_PROPERTY_PREFIX = "checkpoint."
CHECKPOINT_REACHED = "reached"
_VALID_CHECKPOINT_RE = re.compile(r"^(?:UC-\d{2}|deployed_revision)$")


def checkpoint(record_property: Callable[[str, object], None], *checkpoint_ids: str) -> None:
    if not checkpoint_ids:
        raise ValueError("checkpoint() requires at least one UC-xx or 'deployed_revision' identifier")
    for checkpoint_id in checkpoint_ids:
        if not _VALID_CHECKPOINT_RE.fullmatch(checkpoint_id):
            raise ValueError(
                f"Unsupported checkpoint identifier {checkpoint_id!r}; expected 'UC-xx' or 'deployed_revision'"
            )
        record_property(f"{CHECKPOINT_PROPERTY_PREFIX}{checkpoint_id}", CHECKPOINT_REACHED)
