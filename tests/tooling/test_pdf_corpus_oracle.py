"""The staging hook manifest, the benchmark corpus, and that its runner reports a wrong file as wrong."""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

import yaml  # noqa: E402
from infra2_sdk.delivery import RuntimeHooksManifest  # noqa: E402
from common.testing.matrix import CORE_E2E_MARKER  # noqa: E402
from tests.tooling.hook_text import hook_text  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "apps" / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "apps" / "backend"))


def test_core_e2e_marker_and_benchmark_manifest() -> None:
    assert CORE_E2E_MARKER == "(smoke or e2e) and not llm"
    manifest = RuntimeHooksManifest.from_file(REPO_ROOT / "runtime-hooks.manifest.json")
    assert "common.testing.test_selection --stage core_e2e --run" in hook_text(
        manifest, "staging.post"
    )
    bench_manifest = yaml.safe_load(
        (REPO_ROOT / "tests/fixtures/benchmarks/manifest.yaml").read_text()
    )
    assert bench_manifest["version"] == "2.2"
    assert len(bench_manifest["fixtures"]) == 20


@pytest.mark.parametrize(
    ("status", "failure"),
    [
        ("approved", "fundamental_accounting_equation"),
        ("parsed", "NOT_IN_THE_BOOKS"),
        ("rejected", "STATEMENT_REJECTED"),
    ],
)
def test_a_wrong_file_is_reported_as_wrong(status: str, failure: str) -> None:
    """A file that is in the books with other amounts than the manifest, and one that is not in them."""
    from tests.benchmarks import pdf_corpus_oracle as oracle_mod

    def product(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST":
            return httpx.Response(202, json={"id": "s1"})
        if request.method == "DELETE":
            return httpx.Response(204)
        if path.endswith("/runs"):
            return httpx.Response(200, json={"items": []})
        if path == "/api/statements":
            return httpx.Response(200, json={"items": [{"id": "s1"}]})
        if path == "/api/statements/s1":
            return httpx.Response(200, json={"status": status, "transactions": []})
        return httpx.Response(200, json={})

    # A file of the repository: no test fetches one.
    spec = next(s for s in oracle_mod.load_pdf_benchmark_corpus() if not s.download_url)
    with httpx.Client(
        base_url="http://product", transport=httpx.MockTransport(product)
    ) as client:
        found = oracle_mod.run_live_pdf_statement_verification(
            client, spec, poll_interval_seconds=Decimal("0")
        )

    assert found["statement_status"] == status
    assert found["comparison"]["passed"] is False
    assert any(failure in said for said in found["comparison"]["failures"]), found[
        "comparison"
    ]["failures"]


def test_brokerage_pdf_fixtures_contain_holdings_table() -> None:
    import fitz

    generated_dir = REPO_ROOT / "tests/fixtures/pdf/generated"
    for stem in ("futu_statement_fixture", "moomoo_statement_fixture"):
        pdf_path = generated_dir / f"{stem}.pdf"
        expected_path = generated_dir / f"{stem}_expected.json"
        with fitz.open(pdf_path) as doc:
            full_text = "\n".join(page.get_text("text") for page in doc)
        assert "Holdings / Positions" in full_text, (
            f"{pdf_path.name} missing Holdings / Positions table"
        )
        expected = json.loads(expected_path.read_text(encoding="utf-8"))
        assert expected.get("positions"), (
            f"{expected_path.name} missing non-empty positions"
        )
