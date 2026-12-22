"""The semantic score of the reconciliation, through the one model entry point (#3153).

A failure is an error and never a score: 50 always means that the model said 50.
"""

import pytest
from pydantic_ai.exceptions import ModelHTTPError

from src.llm import ModelCallFailed, ModelFailureKind
from src.llm.extension.semantic_scoring import ai_semantic_score

pytestmark = pytest.mark.no_db


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ('{"similarity_score": 92, "reasoning": "Both refer to salary"}', 92),
        ('{"similarity_score": 15, "reasoning": "Completely different"}', 15),
        ('{"similarity_score": 150, "reasoning": "Over 100"}', 100),
        ('{"similarity_score": -4}', 0),
        ('{"similarity_score": 50}', 50),
        ('{"similarity_score": "70"}', 70),
    ],
)
async def test_ai_semantic_score_reads_and_clamps_the_reply(fake_llm, reply: str, expected: int) -> None:
    sent = fake_llm(reply)
    assert await ai_semantic_score("compare A with B") == expected
    assert sent == ["compare A with B"]
