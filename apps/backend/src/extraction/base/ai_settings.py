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


#: The tokens that one upload may spend on the pictures in its files, unless the user says otherwise. 0: the first
#: pass only. Two months of a club need up to 115,000 (``common.testing.files_to_report --budget``): one page of
#: pictures costs about 13,000, and what its payers are about 10,000 for each file.
LOOK_BUDGET_TOKENS = 150_000


def evaluate_look_budget(overrides: Mapping[str, object] | None) -> int:
    """The token budget of an upload, with the per-user override on top."""
    value = (overrides or {}).get("look_budget_tokens")
    return value if isinstance(value, int) else LOOK_BUDGET_TOKENS
