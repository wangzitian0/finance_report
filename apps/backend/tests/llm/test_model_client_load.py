"""The provider client loads at process start, not in the first AI call of a request (#3358)."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import src.llm.extension.agent as agent_module

pytestmark = pytest.mark.no_db

BACKEND_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_ROOT.parents[1]

_FIRST_AGENT_AFTER_LOAD = """
import sys
from infra2_sdk.llm import DecodingSpec
from src.llm.extension.agent import CallSite, _agent, load_model_client

assert load_model_client() is True
loaded = set(sys.modules)
_agent(CallSite.CLASSIFICATION_PROPOSE, "small", DecodingSpec(), None, None, 3)
print(len(set(sys.modules) - loaded))
"""


def test_after_load_model_client_the_first_agent_of_a_process_imports_no_module() -> None:
    result = subprocess.run(
        [sys.executable, "-c", _FIRST_AGENT_AFTER_LOAD],
        cwd=BACKEND_ROOT,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join((str(BACKEND_ROOT), str(REPO_ROOT))),
            "LLM_API_KEY": "test-key-not-a-secret",
        },
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().splitlines()[-1] == "0"


def test_load_model_client_builds_no_agent_when_the_ai_key_is_empty(monkeypatch) -> None:
    built = MagicMock()
    monkeypatch.setattr(agent_module.src.config.settings, "ai_api_key", "")
    monkeypatch.setattr(agent_module, "create_llm_agent", built)
    assert agent_module.load_model_client() is False
    built.assert_not_called()


async def test_lifespan_loads_the_model_client_before_the_app_serves(monkeypatch) -> None:
    from src import main as main_module
    from src.boot import Bootloader

    load = MagicMock(return_value=True)
    monkeypatch.setattr(Bootloader, "validate", AsyncMock())
    monkeypatch.setattr(Bootloader, "print_config", lambda: None)
    monkeypatch.setattr(main_module, "init_db", AsyncMock())
    monkeypatch.setattr(main_module, "BACKGROUND_JOBS", ())
    monkeypatch.setattr(main_module, "load_model_client", load, raising=False)

    async with main_module.lifespan(main_module.app):
        load.assert_called_once_with()
