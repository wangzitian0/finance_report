from __future__ import annotations

import datetime
import io
import json
import logging
from uuid import UUID

from infra2_sdk.telemetry import Telemetry, bind_log_context, current_request_id
from opentelemetry.exporter.otlp.proto.common._internal import _encode_value

from src import observability
from src.observability import bind_log_context_vars, clear_log_context_vars, detect_pii, get_logger
from tests._support.log_capture import capture_structured_logs


def test_sdk_init_worker_json_formatter_and_log_context(monkeypatch, capsys) -> None:
    for k, v in (
        ("ENVIRONMENT", "local_dev"),
        ("SERVICE_VERSION", "abc1234"),
    ):
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    root.handlers.clear()
    try:
        with Telemetry.init("finance-report-backend"):
            assert current_request_id() is None
            with bind_log_context(audit_event="statement.parse", request_id="req-42"):
                logging.getLogger("test.logger").info("Account S1234567A failed")
            lines = [line for line in capsys.readouterr().out.splitlines() if line.strip().startswith("{")]
            payload = json.loads(lines[-1])
            assert payload["service.name"] == "finance-report-backend"
            assert payload["deployment.environment.name"] == "local_dev"
            assert payload["service.version"] == "abc1234"
            assert payload["audit_event"] == "statement.parse"
            assert payload["request_id"] == "req-42"
    finally:
        root.handlers[:] = saved_handlers


def test_configure_logging_sanitization_and_contextvars(monkeypatch) -> None:
    today = datetime.date(2025, 4, 30)
    assert (
        observability._sanitize_value(today) == "2025-04-30"
        and _encode_value(observability._sanitize_value(today)).string_value == "2025-04-30"
    )
    proc = observability._sanitize_fields(
        {
            "event": "Account 1234567890 failed for holder S1234567A",
            "raw_response": '{"account_number": "1234567890"}',
            "Authorization": "Bearer secret-jwt-token",
            "nested": {"provider_response": "raw provider secret", "note": "Contact S1234567A on 1234567890"},
            "items": ["Account 1234567890", "S1234567A"],
        }
    )
    assert (
        "1234567890" not in str(proc)
        and "S1234567A" not in str(proc)
        and (proc["raw_response"], proc["Authorization"]) == ("[REDACTED]", "[REDACTED]")
    )
    assert proc["nested"] == {"provider_response": "[REDACTED]", "note": "Contact [NRIC] on [BANK_ACCOUNT]"} and proc[
        "items"
    ] == ["Account [BANK_ACCOUNT]", "[NRIC]"]
    assert (
        detect_pii(
            "run_id=d2bb00b4-d59f-4e2a-809e-ea6b81234567 stmt=81234567-0123-4123-8123-123456789012 token=ea6b81234567"
        )
        == []
    )
    assert observability._sanitize_fields(
        {
            "run_id": UUID("d2bb00b4-d59f-4e2a-809e-ea6b81234567"),
            "stmt_id": "81234567-0123-4123-8123-123456789012",
            "phone": "+65 81234567",
        }
    ) == {
        "run_id": "d2bb00b4-d59f-4e2a-809e-ea6b81234567",
        "stmt_id": "81234567-0123-4123-8123-123456789012",
        "phone": "[PHONE]",
    }

    root, stream = logging.getLogger(), io.StringIO()
    saved_handlers, saved_level = list(root.handlers), root.level
    monkeypatch.setattr("sys.stdout", stream)
    monkeypatch.setattr(observability.settings, "debug", False)
    captured: list[logging.LogRecord] = []

    class _Cap(logging.Handler):
        emit = lambda self, r: captured.append(r)

    try:
        logging.getLogger().handlers.clear()
        monkeypatch.setenv("ENVIRONMENT", observability.settings.environment)
        monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
        Telemetry.init(observability.settings.otel_service_name, log_level=logging.INFO)
        get_logger("test.sdk.logging").info("statement.logged", amount_count=2)
        pl = json.loads(stream.getvalue().strip().splitlines()[-1])
        assert (pl["message"], pl["amount_count"], pl["service.name"]) == (
            "statement.logged",
            2,
            observability.settings.otel_service_name,
        )

        root.addHandler(_Cap())
        root.setLevel(logging.INFO)
        bind_log_context_vars(user_id="user-42", authorization="Bearer secret-token")
        get_logger("test.ctx").info("Contact S1234567A")
        assert (captured[-1].user_id, captured[-1].authorization, captured[-1].getMessage()) == (
            "user-42",
            "[REDACTED]",
            "Contact [NRIC]",
        )
        with capture_structured_logs() as logs:
            get_logger("test.ctx").info("Contact S1234567A", token="raw-secret")
        assert (logs[-1]["event"], logs[-1]["token"], logs[-1]["user_id"]) == (
            "Contact [NRIC]",
            "[REDACTED]",
            "user-42",
        )
        # Single SDK ContextVar: audit.py delegates to infra2_sdk.telemetry rather than infra2_sdk._core or owning a duplicate ContextVar.
        from pathlib import Path
        from src.observability import audit as audit_mod

        assert not hasattr(audit_mod, "_LOG_CONTEXT_VAR")
        assert "infra2_sdk._core" not in Path(audit_mod.__file__).read_text(encoding="utf-8")
        with bind_log_context(request_id="req-sdk-1", statement_id="stmt-sdk-1"):
            ctx_vars = audit_mod.get_log_context_vars()
            assert (ctx_vars["user_id"], ctx_vars["statement_id"], ctx_vars["request_id"]) == (
                "user-42",
                "stmt-sdk-1",
                "req-sdk-1",
            )
    finally:
        clear_log_context_vars()
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


def test_structured_logger_redacts_pii_in_tracebacks_for_json(monkeypatch) -> None:
    root, stream = logging.getLogger(), io.StringIO()
    saved_handlers, saved_level = list(root.handlers), root.level
    monkeypatch.setattr("sys.stdout", stream)
    try:
        root.handlers.clear()
        monkeypatch.setenv("ENVIRONMENT", observability.settings.environment)
        monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
        Telemetry.init(observability.settings.otel_service_name, log_level=logging.INFO)
        root.setLevel(logging.INFO)
        get_logger("test.tb").error("boom", exc_info=ValueError("jane@example.com 1234567890"))
        try:
            raise ValueError("jane@example.com 1234567890")
        except ValueError:
            get_logger("test.tb").exception("boom")

        json_lines = [json.loads(line) for line in stream.getvalue().splitlines() if line.strip().startswith("{")]
        assert len(json_lines) >= 2
        for payload in json_lines[-2:]:
            raw = json.dumps(payload)
            assert "jane@example.com" not in raw and "1234567890" not in raw
            assert "[EMAIL]" in payload["exception"] and "[BANK_ACCOUNT]" in payload["exception"]

        with capture_structured_logs() as logs:
            get_logger("test.tb").error("boom", exc_info=ValueError("jane@example.com 1234567890"))
            try:
                raise ValueError("jane@example.com 1234567890")
            except ValueError:
                get_logger("test.tb").exception("boom")
        assert len(logs) == 2
        for entry in logs:
            raw = repr(entry)
            assert "jane@example.com" not in raw and "1234567890" not in raw
            assert "[EMAIL]" in entry["exception"] and "[BANK_ACCOUNT]" in entry["exception"]
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


async def test_create_app_engine_hides_insert_parameters_on_constraint_error() -> None:
    import pytest
    from sqlalchemy import Column, Integer, MetaData, String, Table
    from sqlalchemy.exc import IntegrityError

    from src.database import create_app_engine

    engine = create_app_engine("sqlite+aiosqlite:///:memory:")
    meta = MetaData()
    tbl = Table(
        "t",
        meta,
        Column("id", Integer, primary_key=True),
        Column("required", String, nullable=False),
        Column("merchant", String, nullable=False),
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
        async with engine.begin() as conn:
            with pytest.raises(IntegrityError) as raised:
                await conn.execute(tbl.insert().values(required=None, merchant="SECRET-MERCHANT"))
        assert "SECRET-MERCHANT" not in str(raised.value)
    finally:
        await engine.dispose()


async def test_xirr_failure_logs_no_cash_flows_and_traceback_redacts_credentials(monkeypatch) -> None:
    """#3296: XIRR convergence errors, LLM failures, and tracebacks must redact credentials & cash flows."""
    from datetime import date
    from decimal import Decimal
    from uuid import uuid4

    import pytest

    from src.llm import ModelCallFailed
    from src.llm.extension import agent as llm_agent
    from src.portfolio import InvestmentTransactionType
    from src.portfolio.orm.portfolio import InvestmentTransaction
    from src.portfolio.extension import performance as perf_mod

    sentinel_amount = Decimal("987654.32")
    monkeypatch.setattr(
        perf_mod,
        "_xirr_newton",
        lambda *_a, **_kw: (_ for _ in ()).throw(ValueError("synthetic convergence failure")),
    )
    monkeypatch.setattr(perf_mod, "convert_amount", lambda *_a, **_kw: _async_ret(sentinel_amount))
    monkeypatch.setattr(perf_mod, "_get_portfolio_value", lambda *_a, **_kw: _async_ret(Decimal("1000.00")))

    uid = uuid4()
    fake_txn = InvestmentTransaction(
        user_id=uid,
        position_id=uid,
        transaction_date=date(2026, 1, 1),
        transaction_type=InvestmentTransactionType.BUY,
        asset_identifier="SENTINEL",
        quantity=Decimal("1"),
        unit_price=sentinel_amount,
        gross_amount=sentinel_amount,
        fees=Decimal("0.00"),
        currency="SGD",
    )

    class _Scalars:
        def all(self):
            return [fake_txn]

    class _Res:
        def scalars(self):
            return _Scalars()

    class _FakeDb:
        async def execute(self, *_a, **_kw):
            return _Res()

    with capture_structured_logs() as xirr_logs:
        with pytest.raises(perf_mod.XIRRCalculationError):
            await perf_mod.calculate_xirr(
                _FakeDb(),  # type: ignore[arg-type]
                uid,
                as_of_date=date(2026, 6, 1),
                base_currency="SGD",
            )
    assert xirr_logs
    assert "987654" not in str(xirr_logs)
    assert "cash_flows" not in str(xirr_logs)

    jwt_tok = "eyJhbGciOiJIUzI1NiJ9" + ".supersecret.sig"
    api_tok = "sk-live" + "-secret987654321"
    pwd_tok = "Hunter2" + "Secret!"
    leaked_secrets = (
        jwt_tok,
        api_tok,
        "4821",
        "482913",
        pwd_tok,
    )
    exc = RuntimeError(f"upstream failed Bearer {jwt_tok} key={api_tok} PIN is 4821 OTP 482913 password={pwd_tok}")
    with capture_structured_logs() as llm_logs:
        wrapped = llm_agent._wrap(llm_agent.CallSite.EXTRACTION_STATEMENT, exc)
        assert isinstance(wrapped, ModelCallFailed)
        try:
            raise exc
        except RuntimeError:
            get_logger("test.cred.tb").exception("provider crash")

    combined = f"{wrapped} {llm_logs}"
    for secret in leaked_secrets:
        assert secret not in combined
    sk_tok = "sk_live_" + "secret987654321"
    redacted_extra = observability.redact_log_text(f"{sk_tok} passcode=MyPass123 passphrase=Phrase99")
    assert sk_tok not in redacted_extra and "MyPass123" not in redacted_extra
    assert "Phrase99" not in redacted_extra


async def _async_ret(val):
    return val
