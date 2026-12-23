from __future__ import annotations

from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.pool import QueuePool

from src import database
from src.database import (
    create_app_engine,
    create_session_maker_from_db,
    get_db,
    set_test_session_maker,
    split_postgresql_ddl,
)
from src.identity.extension.sql import User
from src.runtime import DatabaseCheck
from tests.conftest import _DIRTY_TABLES, _cleanup_dirty_tables


async def test_get_db_and_create_session_maker(public_client, db):
    async for s in get_db():
        assert isinstance(s, AsyncSession) and (s.is_active or s.in_transaction())
        break

    called = False

    class _Maker:
        def __call__(self):
            nonlocal called
            called = True
            return AsyncSession(bind=None)

        async def __aenter__(self):
            return self()

        async def __aexit__(self, *_a):
            pass

    orig = database.get_test_session_maker()
    try:
        set_test_session_maker(_Maker())
        async for _ in get_db():
            break
        assert called

        set_test_session_maker(orig)
        maker = create_session_maker_from_db(db)
        assert isinstance(maker, async_sessionmaker)
        async with maker() as ns:
            assert isinstance(ns, AsyncSession)

        mock_s = Mock(spec=AsyncSession, bind=None, get_bind=Mock(return_value=Mock(async_engine="bad")))
        database.set_test_session_maker(None)
        with pytest.raises(RuntimeError, match="Async engine unavailable"):
            create_session_maker_from_db(mock_s)
    finally:
        database.set_test_session_maker(orig)


def test_split_postgresql_ddl_respects_dollar_quotes():
    sql = "CREATE OR REPLACE FUNCTION f() RETURNS trigger AS $$\nBEGIN\n IF NEW.val IS NULL THEN RAISE EXCEPTION 'cannot be null'; END IF;\n RETURN NEW;\nEND;\n$$ LANGUAGE plpgsql;\nDROP TRIGGER IF EXISTS trg_test ON my_table;\nCREATE TRIGGER trg_test BEFORE INSERT ON my_table FOR EACH ROW EXECUTE FUNCTION f();"
    stmts = split_postgresql_ddl(sql)
    assert (
        len(stmts) == 3
        and stmts[0].startswith("CREATE OR REPLACE FUNCTION")
        and "RAISE EXCEPTION 'cannot be null';" in stmts[0]
        and stmts[0].endswith("$$ LANGUAGE plpgsql;")
    )
    assert stmts[1] == "DROP TRIGGER IF EXISTS trg_test ON my_table;" and stmts[2].startswith("CREATE TRIGGER trg_test")


async def _count_users(engine, user_id) -> int:
    async with engine.connect() as conn:
        return (await conn.execute(text("SELECT count(*) FROM users WHERE id = :id"), {"id": user_id})).scalar_one()


@pytest.mark.parametrize("through", ["the engine of the test", "a second engine"])
async def test_test_infra_3176_a_committed_row_is_cleaned_before_the_next_test(
    db_engine, test_database_url, through: str
) -> None:
    """The cleanup knows every table that a test wrote, whichever engine wrote it."""
    user_id = uuid4()
    second = create_app_engine(test_database_url, pool_size=1, max_overflow=0)
    writer = db_engine if through == "the engine of the test" else second
    try:
        async with async_sessionmaker(writer, expire_on_commit=False)() as session:
            session.add(User(id=user_id, email=f"tracking-{user_id}@example.com", hashed_password="hashed"))
            await session.commit()
        assert await _count_users(db_engine, user_id) == 1
        assert "users" in _DIRTY_TABLES

        await _cleanup_dirty_tables(db_engine)

        assert await _count_users(db_engine, user_id) == 0
    finally:
        await second.dispose()


async def test_health_database_check_answers_while_the_request_pool_is_full(
    db_engine, test_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request pool with no free connection does not report the database as down."""
    requests = create_app_engine(test_database_url, pool_size=1, max_overflow=0, pool_timeout=0.2)
    monkeypatch.setattr(database, "engine", requests)
    try:
        async with requests.connect():
            result = await DatabaseCheck(test_database_url).probe()
    finally:
        await requests.dispose()

    assert (result.ok, result.detail) == (True, "Connection successful")


#: One page of the frontend sends about 10 API calls at the same time (measured in #3347).
PAGE_REQUESTS = 10


def test_the_pool_keeps_each_connection_that_one_page_opens() -> None:
    """A second page load opens no database connection (#3347).

    A `QueuePool` closes each connection above `pool_size` when its request ends, and the next
    burst opens it again. On Staging, 30 requests in bursts of 10 opened 20 database sessions
    and used 2 to 5 times the CPU of the same 30 requests in bursts of 5.
    """
    from src.database import pool_options

    options = pool_options("postgresql+asyncpg://user:secret@db.invalid/app")
    opened: list[Mock] = []

    def _open() -> Mock:
        opened.append(Mock())
        return opened[-1]

    pool = QueuePool(_open, pool_size=options["pool_size"], max_overflow=options["max_overflow"], timeout=1)

    def _load_one_page() -> None:
        held = [pool.connect() for _ in range(PAGE_REQUESTS)]
        for connection in held:
            connection.close()

    _load_one_page()
    assert len(opened) == PAGE_REQUESTS
    _load_one_page()
    assert len(opened) == PAGE_REQUESTS
    assert options["connect_args"] == {
        "command_timeout": 30,
        "server_settings": {
            "statement_timeout": "30000",
            "lock_timeout": "15000",
            "idle_in_transaction_session_timeout": "60000",
        },
    }
    assert pool_options("sqlite+aiosqlite:///:memory:") == {"pool_pre_ping": True}
