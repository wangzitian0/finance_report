from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import types
from datetime import date
from pathlib import Path
from typing import Literal

import fitz
import pytest
from pydantic import BaseModel, Field

pytestmark = pytest.mark.no_db

REPO_ROOT = Path(__file__).resolve().parents[4]


def _load_generate_all():
    pkg_name = "_repo_pdf_fixtures"
    fixtures_dir = REPO_ROOT / "tests" / "fixtures"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(fixtures_dir)]
        sys.modules[pkg_name] = pkg
    mod_name = f"{pkg_name}.generate_test_pdfs"
    if mod_name in sys.modules:
        return sys.modules[mod_name].generate_all
    spec = importlib.util.spec_from_file_location(mod_name, fixtures_dir / "generate_test_pdfs.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod.generate_all


EXPECTED_FIXTURES = {
    "DBS": ("dbs_statement_fixture.pdf", "dbs_statement_fixture_expected.json"),
    "CMB": ("cmb_statement_fixture.pdf", "cmb_statement_fixture_expected.json"),
    "GXS": ("gxs_statement_fixture.pdf", "gxs_statement_fixture_expected.json"),
    "MariBank": ("maribank_statement_fixture.pdf", "maribank_statement_fixture_expected.json"),
}


class StatementSchema(BaseModel):
    period_start: date
    period_end: date
    opening_balance: str = Field(pattern=r"^-?\d+\.\d{2}$")
    closing_balance: str = Field(pattern=r"^-?\d+\.\d{2}$")
    currency: str = Field(min_length=3, max_length=3)
    confidence_score: int = Field(ge=0, le=100)
    balance_validated: bool
    account_last4: str = Field(pattern=r"^[A-Za-z0-9]{4}$")


class EventSchema(BaseModel):
    date: date
    description: str = Field(min_length=1)
    amount: str = Field(pattern=r"^\d+\.\d{2}$")
    direction: Literal["IN", "OUT"]
    reference: str | None
    currency: str = Field(min_length=3, max_length=3)
    balance_after: str = Field(pattern=r"^-?\d+\.\d{2}$")
    confidence: float = Field(ge=0.0, le=1.0)
    raw_text: str = Field(min_length=1)
    suggested_category: str = Field(min_length=1)
    category_confidence: float = Field(ge=0.0, le=1.0)


class FixtureSchema(BaseModel):
    file: str = Field(pattern=r".+\.pdf$")
    institution: str
    success: bool
    statement: StatementSchema
    events: list[EventSchema] = Field(min_length=5, max_length=150)


def _hashes(output_dir: Path) -> dict[str, str]:
    return {
        filename: hashlib.sha256((output_dir / filename).read_bytes()).hexdigest()
        for pair in EXPECTED_FIXTURES.values()
        for filename in pair
    }


def test_generated_pdfs_exist_valid_and_deterministic(tmp_path: Path) -> None:
    generate_all = _load_generate_all()
    run1 = tmp_path / "run1"
    run2 = tmp_path / "run2"
    assert generate_all(run1) == 0

    for institution, (pdf_name, json_name) in EXPECTED_FIXTURES.items():
        pdf_path = run1 / pdf_name
        json_path = run1 / json_name
        assert pdf_path.exists() and json_path.exists()
        payload = pdf_path.read_bytes()
        assert payload.startswith(b"%PDF-") and b"%%EOF" in payload[-2048:]
        with fitz.open(str(pdf_path)) as doc:
            assert len(doc) >= (6 if institution == "CMB" else 1)
            if institution == "CMB":
                first_text = doc[0].get_text() or ""
                assert "Opening Balance:" not in first_text and "Closing Balance:" not in first_text
        fixture = FixtureSchema.model_validate(json.loads(json_path.read_text(encoding="utf-8")))
        assert (fixture.institution, fixture.file, fixture.success) == (institution, pdf_path.name, True)

    assert generate_all(run2) == 0
    assert _hashes(run1) == _hashes(run2)
