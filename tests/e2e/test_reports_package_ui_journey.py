from __future__ import annotations

import hashlib
import json
import re
import zipfile
from pathlib import Path

import httpx
import pytest
from playwright.async_api import Page, expect
from tests.benchmarks.statement_generators import generate_standard_operations_csv
from tests.fixtures.statement_books import put_statement_in_books

from tests.e2e._journey_helpers import (
    api_url,
    auth_headers,
    e2e_tls_verify,
    get_url,
    setup_runner_page,
)

PERIOD_START = "2025-04-01"
PERIOD_END = "2025-04-30"
CURRENCY = "SGD"

@pytest.mark.uc("UC-46", "UC-47")
@pytest.mark.e2e
async def test_reports_package_snapshot_freeze_and_tax_zip_download(page: Page, tmp_path: Path) -> None:
    """Compact core_e2e proof: snapshot freeze on /reports?tab=package + Tax ZIP download + manifest.json SHA-256."""
    stmt_id = await setup_runner_page(
        page,
        "reports_pkg_ui",
        (("Operating Cash", "ASSET"),),
        csv_bytes=generate_standard_operations_csv(),
    )
    async with httpx.AsyncClient(headers=await auth_headers(page), verify=e2e_tls_verify(), timeout=60.0) as client:
        await put_statement_in_books(client, api_url=api_url, statement_id=stmt_id)

    await page.goto(
        get_url(f"/reports?tab=package&start={PERIOD_START}&end={PERIOD_END}&currency={CURRENCY}"),
        wait_until="domcontentloaded",
    )
    assert "/login" not in page.url

    await page.get_by_role("button", name="US-like", exact=True).click()
    gen_btn = page.get_by_role("button", name="Generate Snapshot", exact=True)
    await expect(gen_btn).to_be_enabled(timeout=20000)
    async with page.expect_response(
        lambda r: "/api/reports/package/snapshots" in r.url and r.request.method == "POST"
    ) as snap_resp_info:
        await gen_btn.click()
    snap_resp = await snap_resp_info.value
    assert snap_resp.status == 200, await snap_resp.text()
    snapshot_id = (await snap_resp.json())["id"]
    await expect(page.get_by_text(f"Frozen snapshot {snapshot_id}", exact=True)).to_be_visible(timeout=15000)

    zip_btn = page.get_by_role("button", name=re.compile(rf"^Download ZIP snapshot {re.escape(snapshot_id)}")).first
    await expect(zip_btn).to_be_visible(timeout=10000)
    async with page.expect_download() as download_info:
        await zip_btn.click()
    download = await download_info.value
    zip_path = tmp_path / "tax-package.zip"
    await download.save_as(str(zip_path))
    assert zip_path.exists() and zip_path.stat().st_size > 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["package_id"] == snapshot_id
        assert manifest["reporting_currency"] == CURRENCY
        assert manifest["files"]
        for entry in manifest["files"]:
            fname = entry["filename"]
            assert fname in names
            raw = zf.read(fname)
            assert len(raw) == entry["size_bytes"] > 0
            assert hashlib.sha256(raw).hexdigest() == entry["sha256"]
