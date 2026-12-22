from __future__ import annotations

from datetime import date

import pytest

from src.ledger import AccountType
from tests.reconciliation import _reconciliation_audit_harness as audit

pytestmark = pytest.mark.no_db


def test_backend_reconciliation_audit_writes_reports(tmp_path) -> None:
    report = audit.build_report(benchmark_size=3)
    json_path, markdown_path = audit.write_report(report, tmp_path)
    assert json_path.exists() and markdown_path.exists()
    assert ("epic" not in report["metadata"], report["targets"]["passed"], report["summary"]["failed"]) == (
        True,
        True,
        0,
    )
    assert "Target gate passed" in markdown_path.read_text(encoding="utf-8")
