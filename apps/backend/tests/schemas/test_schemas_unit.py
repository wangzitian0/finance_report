from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from src.identity import UserAiSettingsResponse, UserAiSettingsUpdate
from src.schemas.extraction import (
    AiFeedbackRequest,
    AiFeedbackResponse,
    AiSuggestionListResponse,
    AiSuggestionResponse,
)

pytestmark = pytest.mark.no_db


def test_user_ai_settings_update_partial():
    empty, partial = UserAiSettingsUpdate(), UserAiSettingsUpdate(enable_ai_reconciliation=True)
    resp = UserAiSettingsResponse(
        enable_ai_reconciliation=True,
        enable_ai_classification=False,
        auto_accept_ai_suggestions=True,
        auto_accept_ai_suggestions_active=False,
    )
    assert (
        empty.enable_ai_reconciliation,
        empty.enable_ai_classification,
        partial.enable_ai_reconciliation,
        partial.enable_ai_classification,
    ) == (None, None, True, None)
    assert (
        resp.enable_ai_reconciliation,
        resp.enable_ai_classification,
        resp.auto_accept_ai_suggestions,
        resp.auto_accept_ai_suggestions_active,
    ) == (True, False, True, False)
    assert "auto_accept_ai_suggestions_active" not in UserAiSettingsUpdate.model_fields
    with pytest.raises(ValidationError):
        UserAiSettingsResponse(enable_ai_reconciliation=True)


@pytest.mark.parametrize("missing", ["auto_accept_ai_suggestions", "auto_accept_ai_suggestions_active"])
def test_user_ai_settings_response_needs_the_choice_and_the_value_in_use(missing):
    values = {
        "enable_ai_reconciliation": True,
        "enable_ai_classification": False,
        "auto_accept_ai_suggestions": True,
        "auto_accept_ai_suggestions_active": False,
    }
    del values[missing]
    with pytest.raises(ValidationError):
        UserAiSettingsResponse(**values)


def test_ai_feedback_and_suggestion_schemas():
    accept = AiFeedbackRequest(suggestion_id=uuid4(), action="accept")
    edit = AiFeedbackRequest(suggestion_id=uuid4(), action="edit_accept", corrected_value={"category": "Food"})
    assert (accept.action, accept.corrected_value, edit.corrected_value) == ("accept", None, {"category": "Food"})
    for bad in ({"suggestion_id": uuid4(), "action": "ignore"}, {"suggestion_id": "not-a-uuid", "action": "accept"}):
        with pytest.raises(ValidationError):
            AiFeedbackRequest(**bad)

    resp = AiFeedbackResponse.model_validate(
        {
            "id": uuid4(),
            "suggestion_id": uuid4(),
            "user_id": uuid4(),
            "action": "accept",
            "corrected_value": None,
            "created_at": datetime(2025, 1, 1, 12, 0, 0),
        }
    )
    suggestion = AiSuggestionResponse(
        suggestion_id=uuid4(),
        transaction="GRAB *FOOD",
        suggested_category_or_match="Food",
        ai_score=72,
        ai_reasoning="merchant token match",
    )
    assert (resp.action, suggestion.ai_score, AiSuggestionListResponse(items=[], total=0).total) == ("accept", 72, 0)


@pytest.mark.parametrize("bad_score", [59, 85, 0, 100])
def test_ai_suggestion_response_score_out_of_range(bad_score):
    with pytest.raises(ValidationError):
        AiSuggestionResponse(
            suggestion_id=uuid4(),
            transaction="X",
            suggested_category_or_match="Y",
            ai_score=bad_score,
            ai_reasoning="r",
        )
