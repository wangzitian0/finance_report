"""The provider client loads at process start, not in the first AI call of a request (#3358)."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import src.llm.extension.agent as agent_module

pytestmark = pytest.mark.no_db


async def test_load_model_client_builds_no_agent_when_the_ai_key_is_empty(monkeypatch) -> None:
    built = MagicMock()
    monkeypatch.setattr(agent_module.src.config.settings, "ai_api_key", "")
    monkeypatch.setattr(agent_module, "create_llm_agent", built)
    assert await agent_module.load_model_client() is False
    built.assert_not_called()
