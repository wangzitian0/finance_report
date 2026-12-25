"""Pure AI preference evaluation over per-user override mappings."""

from __future__ import annotations

from collections.abc import Mapping


def evaluate_classification_enabled(
    overrides: Mapping[str, object] | None,
    *,
    default: bool,
) -> bool:
    """Evaluate the AI classification flag with the per-user override on top."""
    return bool((overrides or {}).get("enable_ai_classification", default))
