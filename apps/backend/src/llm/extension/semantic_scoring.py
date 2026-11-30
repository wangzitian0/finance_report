"""Prompt-driven semantic similarity scoring (moved from ``reconciliation``, #1859).

``ai_semantic_score`` was originally defined in
``src/reconciliation/extension/scoring.py`` (EPIC-018 Phase 3), but its entire
job is "call the LLM and parse its JSON reply" — a genuine LLM call, which is
disallowed inside ``reconciliation`` (declared ``CODE-ONLY``; see
``common/meta/readme.md``'s "Cross-tier MUST rules", rule 2: a CODE-ONLY
module MUST NOT depend on an LLM client). It belongs here instead, calling the
one model entry point ``extension.agent.complete_text`` (#3153).

Deliberately generic: this function takes an already-built ``prompt`` string
rather than reconciliation-specific parameters (transaction description /
entry memo / date diff / amount match), so it has no reason to import
anything reconciliation-owned. ``reconciliation`` already depends on ``llm``; a
reverse import here would cycle the package DAG
(``common/meta/extension/check_tier_imports.py``).
Reconciliation-specific prompt construction
(``src.reconciliation.base.prompts.build_reconciliation_prompt``) stays in
``reconciliation`` and is built by the caller before invoking this function.
"""

from __future__ import annotations

import json

from infra2_sdk.llm import DecodingSpec

from src.llm.base.errors import ModelFailureKind
from src.llm.extension.agent import CallSite, complete_text, model_call_failed
from src.observability import get_logger

logger = get_logger(__name__)

# GLM maps ``thinking=False`` to the lowest reasoning effort, which is what the small role used before.
_DECODING = DecodingSpec(decoding_version="reconciliation.semantic_score.v1", thinking=False, timeout=30.0)


async def ai_semantic_score(prompt: str) -> int:
    """Send ``prompt`` to the small model; return a 0-100 score.

    ``prompt`` must instruct the model to reply with a JSON object carrying a ``similarity_score`` field (0-100);
    this function parses and clamps that field.

    Raises ``ModelCallFailed`` when the model gives no score: a failed call, an empty reply, a reply that is not
    the JSON object, or an object without the field. There is no neutral score: a caller that cannot use the
    model decides what its result is, and a score of 50 always means that the model said 50.
    """
    content = await complete_text(CallSite.RECONCILIATION_SEMANTIC_SCORE, "small", prompt, decoding=_DECODING)
    try:
        score = int(json.loads(content)["similarity_score"])
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise model_call_failed(
            CallSite.RECONCILIATION_SEMANTIC_SCORE,
            ModelFailureKind.BAD_REPLY,
            f"the reply holds no similarity_score ({type(exc).__name__}, {len(content)} characters)",
        ) from exc
    logger.debug("AI semantic score computed", score=score)
    return max(0, min(100, score))
