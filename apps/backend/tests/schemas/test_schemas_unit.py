from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.identity import UserAiSettingsResponse, UserAiSettingsUpdate

pytestmark = pytest.mark.no_db


def test_user_ai_settings_update_partial_and_response_needs_the_choice():
    assert UserAiSettingsUpdate().enable_ai_classification is None
    assert (
        UserAiSettingsResponse(enable_ai_classification=False, look_budget_tokens=0).enable_ai_classification is False
    )
    with pytest.raises(ValidationError):
        UserAiSettingsResponse()
