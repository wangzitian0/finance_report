# ruff: noqa: E402
from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, Page

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.testing import matrix  # noqa: E402
from tests.e2e._books import (
    check_books,
    record_journey_user,
    refuse_unexplained_markers,
)  # noqa: E402
from tests.e2e._journey_helpers import (  # noqa: E402
    AuthState,
    capture_page_failure_diagnostics,
    open_authenticated_page,
    register_e2e_user,
    release_ephemeral_e2e_user,
    scrub_report_longrepr,
    verify_session_target,
)
from tests.e2e.auth_cookie import build_auth_cookie  # noqa: E402
from tests.e2e.deployment_pin import expected_version_from_env  # noqa: E402
from tests.e2e.critical_skip_gate import (
    critical_skip_failure_message,
    should_convert_skip_to_failure,
)  # noqa: E402
from tests.e2e.e2e_rate_limit import (
    fail_report_for_rate_limits,
    record_rate_limit_response,
)  # noqa: E402

_BENIGN_BROWSER_NOISE = ("cloudflareinsights.com", "static.cloudflareinsights.com")


def discover_readonly_main_routes() -> tuple[str, ...]:
    """Discover every static authenticated page route under ``apps/frontend/src/app/(main)``."""
    app_main_dir = ROOT / "apps" / "frontend" / "src" / "app" / "(main)"
    routes: list[str] = []
    for page_file in sorted(app_main_dir.rglob("page.tsx")):
        rel_parts = page_file.relative_to(app_main_dir).parts[:-1]
        if any("[" in part for part in rel_parts):
            continue
        visible_parts = [
            part
            for part in rel_parts
            if not (part.startswith("(") and part.endswith(")"))
        ]
        routes.append("/" if not visible_parts else "/" + "/".join(visible_parts))
    return tuple(sorted(set(routes)))


def resolve_test_env(
    test_env: str | None = None,
    environment: str | None = None,
) -> str:
    """Resolve effective E2E tier from TEST_ENV or infra2 ENVIRONMENT."""
    explicit = (
        test_env if test_env is not None else os.getenv("TEST_ENV") or ""
    ).strip()
    env_name = (
        environment if environment is not None else os.getenv("ENVIRONMENT") or ""
    ).strip()
    raw = (explicit or env_name or "staging").lower()
    return "production" if raw == "prod" else raw


class TestConfig:
    APP_URL = (
        os.getenv("APP_URL") or os.getenv("FRONTEND_URL") or "http://localhost:3000"
    )
    TEST_ENV = resolve_test_env()
    EXPECTED_VERSION = expected_version_from_env()
    HEADLESS = os.getenv("HEADLESS", "true").lower() == "true"
    TIMEOUT_MS = int(os.getenv("TIMEOUT_MS", "30000"))
    SLOW_MO = int(os.getenv("SLOW_MO", "0"))
    STORAGE_STATE_PATH = ROOT / "tests" / "e2e" / ".auth" / "state.json"


def _strict_e2e_gates_enabled() -> bool:
    return os.getenv("STRICT_E2E_GATES", "").lower() in {"1", "true", "yes"}


def is_strict_or_ci() -> bool:
    return _strict_e2e_gates_enabled() or os.getenv("CI") == "true"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        matrix.REREAD_HEALTH_OPTION,
        action="store_true",
        help="Read an unhealthy health answer again (the Preview wiring check only).",
    )


def pytest_sessionstart(session) -> None:
    if getattr(session.config, "workerinput", None) is not None:
        return
    if is_strict_or_ci() and TestConfig.TEST_ENV != "local":
        verify_session_target(
            session,
            app_url=TestConfig.APP_URL,
            expected_sha=TestConfig.EXPECTED_VERSION,
            reread_degraded=session.config.getoption(matrix.REREAD_HEALTH_OPTION),
        )


def format_ai_ocr_gate_failure(message: str, *, statement: dict | None = None) -> str:
    details: list[str] = []
    if statement:
        details.extend(
            f"{k}={v}"
            for k in (
                "id",
                "status",
                "validation_error",
                "confidence_score",
                "parsing_progress",
                "balance_validated",
            )
            if (v := statement.get(k)) not in (None, "")
        )
    return f"{message}. Details: {'; '.join(details)}" if details else message


def fail_or_skip_ai_ocr_gate(message: str, *, statement: dict | None = None) -> None:
    failure_message = format_ai_ocr_gate_failure(message, statement=statement)
    if _strict_e2e_gates_enabled():
        pytest.fail(failure_message)
    pytest.skip(
        f"{failure_message} STRICT_E2E_GATES is not enabled for this environment."
    )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if should_convert_skip_to_failure(
        strict_gates_enabled=_strict_e2e_gates_enabled(),
        skipped=report.skipped,
        when=report.when,
    ):
        report.outcome, report.longrepr = (
            "failed",
            critical_skip_failure_message(item.nodeid),
        )
    hits = getattr(item, "_e2e_rate_limit_hits", [])
    if (
        report.when in {"call", "teardown"}
        and hits
        and not getattr(item, "_e2e_rate_limit_reported", False)
        and fail_report_for_rate_limits(report, hits)
    ):
        setattr(item, "_e2e_rate_limit_reported", True)
    scrub_report_longrepr(report)
    if getattr(report, "failed", False) or getattr(report, "outcome", "") == "failed":
        setattr(item, "_e2e_test_failed", True)
        if not getattr(item, "_e2e_diagnostics_captured", False) and getattr(
            item, "_e2e_pages", None
        ):
            try:
                loop = asyncio.get_event_loop()
                if not loop.is_running() and not loop.is_closed():
                    loop.run_until_complete(capture_page_failure_diagnostics(item))
            except Exception:
                pass


def auth_cookie(access_token: str) -> dict[str, object]:
    try:
        return build_auth_cookie(TestConfig.APP_URL, access_token)
    except ValueError as exc:
        pytest.fail(str(exc))


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return ROOT


@pytest.fixture(scope="session")
def config() -> TestConfig:
    return TestConfig()


@pytest.fixture(scope="session")
async def shared_auth_state() -> AsyncGenerator[AuthState, None]:
    # Shared by deterministic page tests only (no `llm` test uses it): AI flags off (finance_report#3454).
    state = await register_e2e_user(
        TestConfig.APP_URL, "e2e-session", disable_auto_accept=True
    )
    yield state
    release_ephemeral_e2e_user(state)


@pytest.fixture(scope="session")
async def browser() -> AsyncGenerator[Browser, None]:
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=TestConfig.HEADLESS, slow_mo=TestConfig.SLOW_MO
        )
        yield browser
        await browser.close()


@pytest.fixture(autouse=True)
async def books_check(request: pytest.FixtureRequest) -> AsyncGenerator[None, None]:
    """After each browser journey of PR CI, check the books it left (``tests/e2e/_books.py``)."""
    if (
        request.node.path.relative_to(ROOT).as_posix()
        not in matrix.ci_browser_smoke_selection()
    ):
        yield
        return
    refuse_unexplained_markers(request.node)
    request.node._journey_tokens = []
    yield
    await check_books(request.node, request.node._journey_tokens)


PIXEL_7_MOBILE_CONTEXT_OPTIONS: dict[str, object] = {
    "viewport": {"width": 412, "height": 915},
    "is_mobile": True,
    "has_touch": True,
    "device_scale_factor": 2.625,
    "user_agent": (
        "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
    ),
}


@asynccontextmanager
async def _instrumented_context(
    browser: Browser,
    request: pytest.FixtureRequest,
    **context_kwargs: object,
) -> AsyncGenerator[BrowserContext, None]:
    context = await browser.new_context(
        ignore_https_errors=True,
        base_url=TestConfig.APP_URL,
        **context_kwargs,
    )
    csp_violations, page_errors, diagnostic_errors, rate_limit_hits = [], [], [], []
    (
        request.node._e2e_rate_limit_hits,
        request.node._e2e_diagnostic_errors,
        request.node._e2e_pages,
    ) = rate_limit_hits, diagnostic_errors, []

    def _on_console(msg) -> None:
        if (
            msg.type()
            if callable(getattr(msg, "type", None))
            else getattr(msg, "type", None)
        ) == "error":
            text = str(
                msg.text()
                if callable(getattr(msg, "text", None))
                else getattr(msg, "text", "")
            )
            if not any(n in text for n in _BENIGN_BROWSER_NOISE):
                diagnostic_errors.append(f"console.error: {text}")
                if (
                    "content security policy" in text.lower()
                    or "content-security-policy" in text.lower()
                ):
                    csp_violations.append(text)

    def _on_weberror(err) -> None:
        text = str(getattr(err, "error", err))
        if not any(n in text for n in _BENIGN_BROWSER_NOISE):
            page_errors.append(text)
            diagnostic_errors.append(f"pageerror: {text}")

    context.on("console", _on_console)
    context.on("weberror", _on_weberror)
    context.on(
        "response", lambda resp: record_rate_limit_response(resp, rate_limit_hits)
    )
    context.on("page", lambda p: request.node._e2e_pages.append(p))
    yield context
    allow_errors = request.node.get_closest_marker("allow_browser_errors") is not None
    if (
        (not allow_errors and (csp_violations or page_errors))
        or sys.exc_info()[0] is not None
        or getattr(request.node, "_e2e_test_failed", False)
    ):
        await capture_page_failure_diagnostics(request.node)
    # The user the browser is signed in as at the end, however the journey signed in.
    for cookie in await context.cookies():
        if cookie["name"] == "finance_access_token":
            record_journey_user(request.node, cookie["value"])
    await context.close()
    if not allow_errors:
        assert not csp_violations, "CSP violation(s):\n  " + "\n  ".join(
            csp_violations[:5]
        )
        assert not page_errors, "Uncaught JS error(s):\n  " + "\n  ".join(
            page_errors[:5]
        )


@pytest.fixture
async def context(
    browser: Browser, request: pytest.FixtureRequest
) -> AsyncGenerator[BrowserContext, None]:
    async with _instrumented_context(
        browser, request, viewport={"width": 1280, "height": 720}
    ) as ctx:
        yield ctx


@pytest.fixture
async def mobile_context(
    browser: Browser, request: pytest.FixtureRequest
) -> AsyncGenerator[BrowserContext, None]:
    async with _instrumented_context(
        browser, request, **PIXEL_7_MOBILE_CONTEXT_OPTIONS
    ) as ctx:
        yield ctx


async def _teardown_page(
    request: pytest.FixtureRequest, page: Page, state: AuthState | None = None
) -> None:
    if sys.exc_info()[0] is not None or getattr(
        request.node, "_e2e_test_failed", False
    ):
        await capture_page_failure_diagnostics(request.node, page)
    await page.close()
    if state is not None:
        release_ephemeral_e2e_user(state)


@pytest.fixture
async def page(
    context: BrowserContext, request: pytest.FixtureRequest
) -> AsyncGenerator[Page, None]:
    page = await context.new_page()
    page.set_default_timeout(TestConfig.TIMEOUT_MS)
    try:
        yield page
    finally:
        await _teardown_page(request, page)


@pytest.fixture
async def authenticated_page(
    context: BrowserContext,
    shared_auth_state: AuthState,
    request: pytest.FixtureRequest,
) -> AsyncGenerator[Page, None]:
    page = await open_authenticated_page(
        context,
        request,
        shared_auth_state,
        base_url=TestConfig.APP_URL,
        timeout_ms=TestConfig.TIMEOUT_MS,
    )
    try:
        yield page
    finally:
        await _teardown_page(request, page)


@pytest.fixture
async def mobile_authenticated_page(
    mobile_context: BrowserContext,
    shared_auth_state: AuthState,
    request: pytest.FixtureRequest,
) -> AsyncGenerator[Page, None]:
    """Open an authenticated Pixel 7 mobile browser page against the real live stack."""
    page = await open_authenticated_page(
        mobile_context,
        request,
        shared_auth_state,
        base_url=TestConfig.APP_URL,
        timeout_ms=TestConfig.TIMEOUT_MS,
    )
    try:
        yield page
    finally:
        await _teardown_page(request, page)


@pytest.fixture
async def auth_headers_unique(
    request: pytest.FixtureRequest,
) -> AsyncGenerator[dict[str, str], None]:
    """Register an isolated ephemeral E2E user via HTTP without launching Chromium."""
    is_product_defaults = (
        request.node.get_closest_marker("product_defaults") is not None
    )
    is_llm = request.node.get_closest_marker("llm") is not None
    state = await register_e2e_user(
        TestConfig.APP_URL,
        "e2e-unique",
        disable_auto_accept=not is_product_defaults,
        disable_ai_classification=(not is_product_defaults) and (not is_llm),
    )
    record_journey_user(request.node, state.access_token)
    try:
        yield {"Authorization": f"Bearer {state.access_token}"}
    finally:
        release_ephemeral_e2e_user(state)


@pytest.fixture
async def authenticated_page_unique(
    context: BrowserContext, request: pytest.FixtureRequest
) -> AsyncGenerator[Page, None]:
    is_product_defaults = (
        request.node.get_closest_marker("product_defaults") is not None
    )
    is_llm = request.node.get_closest_marker("llm") is not None
    state = await register_e2e_user(
        TestConfig.APP_URL,
        "e2e-unique",
        disable_auto_accept=not is_product_defaults,
        disable_ai_classification=(not is_product_defaults) and (not is_llm),
    )
    record_journey_user(request.node, state.access_token)
    page = await open_authenticated_page(
        context,
        request,
        state,
        base_url=TestConfig.APP_URL,
        timeout_ms=TestConfig.TIMEOUT_MS,
    )
    try:
        yield page
    finally:
        await _teardown_page(request, page, state)


@pytest.fixture
async def mobile_authenticated_page_unique(
    mobile_context: BrowserContext, request: pytest.FixtureRequest
) -> AsyncGenerator[Page, None]:
    """A fresh user on the review path, in the Pixel 7 context."""
    state = await register_e2e_user(
        TestConfig.APP_URL, "e2e-mobile", disable_auto_accept=True
    )
    record_journey_user(request.node, state.access_token)
    page = await open_authenticated_page(
        mobile_context,
        request,
        state,
        base_url=TestConfig.APP_URL,
        timeout_ms=TestConfig.TIMEOUT_MS,
    )
    try:
        yield page
    finally:
        await _teardown_page(request, page, state)
