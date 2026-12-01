"""Product code reaches a model only through the entry point; a fake model and a recorder belong to tests (#3153)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.testing import preflight  # noqa: E402

imports_of_test_doubles_in = preflight._imports_of_test_doubles_in


def test_the_scan_of_test_only_imports_knows_each_import_form() -> None:
    forms = [
        "import vcr",
        "from vcr import VCR",
        "import pytest_recording",
        "import pydantic_ai.models.function as x",
        "from pydantic_ai.models.function import FunctionModel",
        "from pydantic_ai.models import function",
        "from pydantic_ai.models import test as t",
        "from pydantic_ai.models import TestModel",
        "from pydantic_ai.models import *",
        "import pydantic_ai.models\nx = pydantic_ai.models.function.FunctionModel",
        'importlib.import_module("pydantic_ai.models.function")',
        '__import__("vcr")',
        "from infra2_sdk.llm import create_llm_agent",
        "import infra2_sdk.llm as r\nr.create_llm_model()",
        "from pydantic_ai import Agent",
        "import openai",
        "import anthropic.types",
        'importlib.import_module("openai")',
    ]
    assert [form for form in forms if not imports_of_test_doubles_in(form)] == []
    clean = "import json\nfrom infra2_sdk.llm import DecodingSpec\nx = 'vcrx'\ny = 'vcr.py cassette'\nz = 'openai-compatible'"
    assert imports_of_test_doubles_in(clean) == []
    # The entry point may call the factory and import the SDK types.
    assert (
        imports_of_test_doubles_in(
            "from infra2_sdk.llm import create_llm_agent", entry_point=True
        )
        == []
    )
    assert (
        imports_of_test_doubles_in(
            "from pydantic_ai import BinaryContent, ImageUrl", entry_point=True
        )
        == []
    )
    # A recorder or a fake model stays banned in the entry point too.
    assert imports_of_test_doubles_in("import vcr", entry_point=True) != []


def test_product_code_imports_no_model_test_double_and_no_recorder() -> None:
    """#3153: a fake model and a recording belong to tests; product code reaches a model through the entry point."""
    assert preflight._gate_model_entry_boundary(ROOT) == 0


def test_each_literal_path_of_gitattributes_exists() -> None:
    """Review of #3205: a rule for a renamed file (the readings baseline) silently stops applying."""
    missing = []
    for line in (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        pattern = line.split()[0]
        if not any(char in pattern for char in "*?[") and not (ROOT / pattern).exists():
            missing.append(pattern)
    assert missing == []
