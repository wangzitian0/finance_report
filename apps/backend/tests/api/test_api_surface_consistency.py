from __future__ import annotations

import inspect
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter, status
from fastapi.routing import APIRoute, iter_route_contexts
from httpx import AsyncClient

from src.deps import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from src.main import _resolve_app_version, app
from src.reporting import DEFAULT_INCLUDE_RESTRICTED, PACKAGE_INCLUDE_RESTRICTED

_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"
_UNTAGGED_UTILITY_PATHS = frozenset(
    {"/", "/livez", "/readyz", "/health", "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}
)
_api_routes = lambda: [c for c in iter_route_contexts(app.routes) if isinstance(c.route, APIRoute)]


@pytest.mark.no_db
def test_AC12_29_4_no_route_or_tag_collisions() -> None:
    routes, seen, collisions, untagged, multi_tagged = _api_routes(), {}, [], [], []
    for route in routes:
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            collisions.append(f"{method} {route.path}") if (method, route.path) in seen else None
            seen[(method, route.path)] = route.name
        if route.path not in _UNTAGGED_UTILITY_PATHS:
            tags = list(route.tags or [])
            untagged.append(route.path) if not tags else multi_tagged.append(route.path) if len(tags) > 1 else None
    tags_under = lambda p: {t for r in routes if r.path.startswith(p) for t in (r.tags or [])}
    assert not collisions and not untagged and not multi_tagged, (collisions, untagged, multi_tagged)
    assert (tags_under("/statements"), tags_under("/ai"), tags_under("/reconciliation"), tags_under("/pricing")) == (
        {"statements"},
        set(),
        {"reconciliation"},
        {"pricing"},
    )


@pytest.mark.no_db
def test_AC12_29_1_async_statements_uses_202(openapi_schema: dict[str, Any]) -> None:
    assert "202" in openapi_schema["paths"]["/statements"]["post"]["responses"]


FINITE_COLLECTION_GET_PATHS = frozenset(
    {
        "/reports/currencies",
        "/pricing/market-data/status",
        "/pricing/valuation-components",
        "/statements/coverage",
        "/reports/account-lineage",
    }
)


@pytest.mark.no_db
def test_AC12_29_2_and_AC_platform_29_7_bounded_limits(openapi_schema: dict[str, Any]) -> None:
    paths = openapi_schema["paths"]
    schemas = openapi_schema.get("components", {}).get("schemas", {})
    for path in ("/reconciliation/transactions/{txn_id}/anomalies", "/reports/package/snapshots"):
        params = {p["name"]: p for p in paths[path]["get"].get("parameters", [])}
        assert (
            params["limit"]["schema"].get("maximum"),
            params["limit"]["schema"].get("minimum"),
            params["offset"]["schema"].get("minimum"),
        ) == (MAX_PAGE_LIMIT, 1, 0)

    unbounded: list[str] = []
    for path, item in sorted(paths.items()):
        get_op = item.get("get")
        if not get_op:
            continue
        params = {p["name"]: p for p in get_op.get("parameters", []) if p.get("in") == "query"}
        if "limit" in params:
            limit_schema = params["limit"].get("schema", {})
            if not isinstance(limit_schema.get("maximum"), int | float) or (limit_schema.get("minimum") or 0) < 1:
                unbounded.append(f"{path}: invalid limit bounds")
        resp_schema = (
            get_op.get("responses", {}).get("200", {}).get("content", {}).get("application/json", {}).get("schema", {})
        )
        ref_name = resp_schema.get("$ref", "").rsplit("/", 1)[-1] if "$ref" in resp_schema else ""
        props = set(schemas.get(ref_name, {}).get("properties", {}).keys()) if ref_name in schemas else set()
        is_collection = resp_schema.get("type") == "array" or bool(props & {"items", "sessions"})
        if is_collection and path not in FINITE_COLLECTION_GET_PATHS:
            if "limit" not in params or "offset" not in params:
                unbounded.append(f"{path}: missing limit/offset ({sorted(params)})")
            elif (params["offset"].get("schema", {}).get("minimum") is None) or (
                params["offset"]["schema"]["minimum"] < 0
            ):
                unbounded.append(f"{path}: missing offset minimum >= 0")

    assert unbounded == [], f"Unbounded or unpaginated collection GET endpoints: {unbounded}"


async def test_collection_get_endpoints_push_limit_offset_to_sql(client: AsyncClient, db_engine) -> None:
    from tests.query_budget import capture_sql

    endpoints = (
        "/accounts?limit=2&offset=1",
        "/journal-entries?limit=2&offset=1",
        "/statements?limit=2&offset=1",
        "/statements/pending-review?limit=2&offset=1",
        "/reconciliation/matches?limit=2&offset=1",
        "/reconciliation/unmatched?limit=2&offset=1",
        "/reconciliation/consistency-checks?limit=2&offset=1",
        "/reports/package/snapshots?limit=2&offset=1",
        "/pricing/manual-valuations?limit=2&offset=1",
        "/chat/history?limit=2&offset=1",
    )
    missing_sql_pagination: list[str] = []
    with capture_sql(db_engine) as recorded:
        for url in endpoints:
            recorded.clear()
            resp = await client.get(url)
            assert resp.status_code == 200, (url, resp.text)
            has_limit = any(re.search(r"\bLIMIT\b", sql, re.IGNORECASE) for sql in recorded)
            has_offset = any(re.search(r"\bOFFSET\b", sql, re.IGNORECASE) for sql in recorded)
            if not (has_limit and has_offset):
                missing_sql_pagination.append(f"{url}: limit={has_limit}, offset={has_offset}")

    assert missing_sql_pagination == [], f"Collection endpoints missing SQL LIMIT/OFFSET: {missing_sql_pagination}"


@pytest.mark.no_db
def test_AC_platform_29_9_report_wire_shape_and_policy_are_single(openapi_schema: dict[str, Any]) -> None:
    paths = openapi_schema["paths"]
    gen = paths["/reports/package/snapshots"]["post"]
    body_ref = gen["requestBody"]["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[-1]
    assert (
        DEFAULT_INCLUDE_RESTRICTED is True
        and PACKAGE_INCLUDE_RESTRICTED is False
        and gen.get("parameters", []) == []
        and gen["requestBody"]["required"] is True
        and openapi_schema["components"]["schemas"][body_ref]["properties"]["include_restricted"].get("default") is None
    )
    for path, expected in [
        ("/pricing/valuation-components", True),
        ("/reports/balance-sheet", True),
        ("/reports/balance-sheet/diagnostics", True),
        ("/reports/exports", True),
        ("/reports/net-worth/allocation", True),
        ("/reports/net-worth/timeseries", True),
        ("/reports/package", False),
    ]:
        assert {i["name"]: i for i in paths[path]["get"]["parameters"]}["include_restricted"]["schema"][
            "default"
        ] is expected


async def test_AC12_29_3_pagination_convention_is_enforced(client: AsyncClient) -> None:
    checks = await client.get("/reconciliation/consistency-checks")
    assert checks.status_code == status.HTTP_200_OK and "items" in checks.json()
    assert (
        1 <= DEFAULT_PAGE_LIMIT <= MAX_PAGE_LIMIT
        and (await client.get("/reports/package/snapshots", params={"limit": 5, "offset": 0})).status_code
        == status.HTTP_200_OK
        and (await client.get("/reports/package/snapshots", params={"limit": MAX_PAGE_LIMIT + 1})).status_code == 422
    )


@pytest.mark.no_db
def test_AC12_29_5_AC12_29_6_openapi_route_surface_and_retirements(openapi_schema: dict[str, Any]) -> None:
    paths = openapi_schema["paths"]
    renamed = {
        "/reconciliation/run": "/reconciliation/runs",
        "/market-data/sync/fx": "/pricing/fx/syncs",
        "/market-data/sync/stocks": "/pricing/stocks/syncs",
        "/journal-entries/{entry_id}/post": "/journal-entries/{entry_id}/postings",
        "/journal-entries/{entry_id}/void": "/journal-entries/{entry_id}/voidings",
        "/statements/upload": "/statements",
        "/statements/{statement_id}/review/approve": "/statements/{statement_id}/approvals",
        "/statements/{statement_id}/review/reject": "/statements/{statement_id}/rejections",
        "/statements/{statement_id}/review/envelope": "/statements/{statement_id}/review-envelopes",
        "/statements/{statement_id}/brokerage/import": "/portfolio/brokerage-imports",
        "/portfolio/brokerage/import": "/portfolio/brokerage-imports",
        "/portfolio/prices/update": "/pricing/price-overrides",
        "/reports/package/generate": "/reports/package/snapshots",
        "/reports/export": "/reports/exports",
        "/reports/package/snapshots/{snapshot_id}/export": "/reports/package/snapshots/{snapshot_id}/exports",
        "/reconciliation/matches/{match_id}/accept": "/reconciliation/matches/{match_id}",
        "/reconciliation/matches/{match_id}/reject": "/reconciliation/matches/{match_id}",
        "/reconciliation/unmatched/{txn_id}/reviewed-disposition": "/reconciliation/unmatched/{txn_id}/reviewed-dispositions",
        "/reconciliation/adjustment": "/reconciliation/adjustments",
        "/chat/session/{session_id}": "/chat/sessions/{session_id}",
        "/statements/{statement_id}/conflicts/resolve": "/statements/{statement_id}/conflict-resolutions",
        "/statements/{statement_id}/stage2/run-checks": "/reconciliation/consistency-checks/runs",
        "/statements/consistency-checks/{check_id}/resolve": "/reconciliation/consistency-checks/{check_id}/resolutions",
    }
    mock_only = (
        "/reports/trend",
        "/income/annualized",
        "/assets/restricted",
        "/portfolio/performance",
        "/reports/{report_type}/snapshots",
        "/statements/{statement_id}/review/edit",
        "/statements/{statement_id}/approve",
        "/statements/{statement_id}/reject",
        "/reports/package/annual-archive",
    )
    retired_ops = (
        ("get", "/users"),
        ("get", "/users/{user_id}"),
        ("put", "/users/{user_id}"),
        ("delete", "/users/{user_id}"),
        ("get", "/assets/positions"),
        ("get", "/assets/positions/{position_id}"),
        ("post", "/assets/reconcile"),
        ("get", "/accounts/{account_id}"),
        ("get", "/corrections/stats"),
        ("get", "/notifications"),
        ("get", "/transactions/{transaction_id}/audit"),
        ("get", "/journal-entries/{entry_id}/audit"),
        ("get", "/review/conflicts/{statement_id}"),
        ("post", "/review/conflicts/{statement_id}/resolve"),
        ("get", "/statements/consistency-checks/list"),
        ("post", "/reconciliation/batch-accept"),
        ("post", "/statements/batch-approve-matches"),
        ("post", "/statements/batch-reject-matches"),
    )
    required = (
        ("get", "/statements/{statement_id}/conflicts"),
        ("post", "/statements/{statement_id}/conflict-resolutions"),
        ("get", "/reconciliation/consistency-checks"),
        ("post", "/reconciliation/matches"),
    )
    assert all(old not in paths and new in paths for old, new in renamed.items())
    assert (
        not any(p in paths for p in mock_only)
        and not any(p.startswith("/classifications") for p in paths)
        and {"/statements/{statement_id}/approvals", "/statements/{statement_id}/rejections"} <= set(paths)
    )
    assert not [f"{m} {p}" for m, p in retired_ops if m in paths.get(p, {})] and all(
        m in paths.get(p, {}) for m, p in required
    )
    assert not [
        f"{p} ({seg})"
        for p in sorted(paths)
        for seg in p.strip("/").split("/")
        if not seg.startswith("{")
        and (
            seg in {"list", "session", "adjustment", "reviewed-disposition", "envelope"}
            or seg.startswith(("batch-", "get-", "create-", "update-", "delete-"))
        )
    ]

    # #3123: domain-aligned route locations & tags
    assert not any(p.startswith("/evidence") for p in paths)
    assert paths["/statements/evidence-lineage"]["get"]["tags"] == ["statements"]
    assert not any(p.startswith("/app-config") for p in paths)
    assert set(paths["/users/me/settings/base-currency"].keys()) == {"get", "put"}
    assert paths["/users/me/settings/base-currency"]["get"]["tags"] == ["user-settings"]
    assert paths["/users/me/settings/base-currency"]["put"]["tags"] == ["user-settings"]
    assert "/statements/{statement_id}/brokerage-imports" not in paths
    assert paths["/portfolio/brokerage-imports"]["post"]["tags"] == ["portfolio"]


_undocumented = lambda routes: [
    f"{c.path} ({c.endpoint.__name__})"
    for c in iter_route_contexts(routes)
    if isinstance(c.route, APIRoute)
    and c.endpoint is not None
    and c.endpoint.__module__ != "infra2_sdk.service"
    and (not (inspect.getdoc(c.endpoint) or "").strip() or (inspect.getdoc(c.endpoint) or "").strip().endswith(".."))
]


@pytest.mark.no_db
def test_issue3014_routes_have_docstrings_and_app_version_reads_git_tag(
    tmp_path: Path, monkeypatch: Any, openapi_schema: dict[str, Any]
) -> None:
    probe = APIRouter()

    @probe.get("/probe-missing-docstring")
    async def no_doc_handler() -> dict[str, str]:
        return {"status": "ok"}

    assert _undocumented(app.routes) == [] and _undocumented(probe.routes) == [
        "/probe-missing-docstring (no_doc_handler)"
    ]
    main_src = (_BACKEND_SRC / "main.py").read_text(encoding="utf-8")
    assert (
        'version="0.1.0"' not in main_src
        and "version='0.1.0'" not in main_src
        and openapi_schema["info"]["version"] == app.version
    )
    git_bin = shutil.which("git")
    for args in (
        ("init",),
        ("config", "user.email", "test@example.com"),
        ("config", "user.name", "Test User"),
        ("commit", "--allow-empty", "-m", "init"),
        ("tag", "v0.2.99"),
    ):
        subprocess.run([git_bin, *args], cwd=tmp_path, check=True, capture_output=True)
    monkeypatch.delenv("APP_VERSION", raising=False)
    assert _resolve_app_version(tmp_path) == "0.2.99"
    monkeypatch.setenv("APP_VERSION", "v9.8.7")
    assert _resolve_app_version() == "9.8.7"


async def test_AC12_27_1_http_error_has_structured_error_id(client: AsyncClient) -> None:
    resp = await client.patch("/reconciliation/matches/00000000-0000-0000-0000-000000000000", json={"action": "accept"})
    body = resp.json()
    assert resp.status_code == status.HTTP_404_NOT_FOUND and body["error_id"] == "not_found"
    assert isinstance(body["detail"], str) and body["detail"] and body["request_id"] == resp.headers["X-Request-ID"]


@pytest.mark.no_db
def test_AC12_27_2_openapi_declares_error_response_contract(openapi_schema: dict[str, Any]) -> None:
    assert "ErrorResponse" in openapi_schema["components"]["schemas"]
    assert {"error_id", "detail", "request_id"} <= set(
        openapi_schema["components"]["schemas"]["ErrorResponse"]["properties"]
    )
    assert openapi_schema["paths"]["/accounts"]["get"]["responses"]["404"]["content"]["application/json"]["schema"][
        "$ref"
    ].endswith("/ErrorResponse")


@pytest.mark.parametrize(
    ("method", "url", "payload", "expected_status", "expected_body"),
    [
        (
            "PATCH",
            "/reconciliation/matches/not-a-uuid",
            {"action": "accept"},
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            None,
        ),
        (
            "POST",
            "/reconciliation/unmatched/not-a-uuid/reviewed-dispositions",
            {
                "intent": "expense",
                "counter_account_id": "00000000-0000-0000-0000-000000000001",
                "category": "DINING",
                "rationale": "Reviewed.",
            },
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            None,
        ),
        ("POST", "/pricing/price-overrides", {"updates": []}, status.HTTP_200_OK, {"updated_count": 0, "results": []}),
        (
            "PATCH",
            "/portfolio/NOPE",
            {"cost_basis_method": "FIFO"},
            status.HTTP_404_NOT_FOUND,
            {"error_id": "not_found"},
        ),
        (
            "POST",
            "/reconciliation/matches",
            {"action": "accept", "match_ids": []},
            status.HTTP_200_OK,
            {"approved_count": 0, "rejected_count": 0, "journal_entries_reconciled": 0},
        ),
    ],
)
async def test_AC4_12_AC16_35_AC17_31_typed_contract_routes(
    client: AsyncClient, method, url, payload, expected_status, expected_body
) -> None:
    resp = await client.request(method, url, json=payload)
    assert resp.status_code == expected_status
    if expected_body is not None:
        body = resp.json()
        assert all(body[k] == v for k, v in expected_body.items()) and "success" not in body
