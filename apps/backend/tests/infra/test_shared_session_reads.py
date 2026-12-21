"""One statement per distinct SELECT inside a ``shared_session_reads`` block (#3479)."""

from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.database import shared_session_reads
from src.identity.extension.sql import User
from src.ledger import AccountType
from src.ledger.orm.account import Account
from tests.query_budget import capture_sql

pytestmark = pytest.mark.asyncio


def _account(user_id, code: str) -> Account:
    return Account(id=uuid4(), user_id=user_id, name=f"A{code}", code=code, type=AccountType.ASSET, currency="SGD")


async def _codes(db: AsyncSession, user_id, *, code: str | None = None) -> list[str]:
    query = select(Account.code).where(Account.user_id == user_id).order_by(Account.code)
    if code is not None:
        query = query.where(Account.code == code)
    return list((await db.scalars(query)).all())


async def test_identical_selects_run_once_and_other_values_run_again(db: AsyncSession, db_engine, test_user: User):
    db.add(_account(test_user.id, "1001"))
    await db.commit()
    with capture_sql(db_engine) as outside:
        assert await _codes(db, test_user.id) == await _codes(db, test_user.id) == ["1001"]
    assert len(outside) == 2
    with capture_sql(db_engine) as inside:
        async with shared_session_reads(db):
            first = await _codes(db, test_user.id)
            assert await _codes(db, test_user.id) == first == ["1001"]
            assert await _codes(db, test_user.id, code="9999") == []
    assert len(inside) == 2


async def test_a_write_in_the_block_drops_the_stored_reads(db: AsyncSession, db_engine, test_user: User):
    db.add(_account(test_user.id, "1001"))
    await db.commit()
    async with shared_session_reads(db):
        assert await _codes(db, test_user.id) == ["1001"]
        db.add(_account(test_user.id, "1002"))
        assert await _codes(db, test_user.id) == ["1001", "1002"]
        await db.flush()
        assert await _codes(db, test_user.id) == ["1001", "1002"]


async def test_nested_block_reuses_outer_reads_and_leaves_no_state(db: AsyncSession, db_engine, test_user: User):
    db.add(_account(test_user.id, "1001"))
    await db.commit()
    with capture_sql(db_engine) as statements:
        async with shared_session_reads(db):
            await _codes(db, test_user.id)
            async with shared_session_reads(db):
                await _codes(db, test_user.id)
            await _codes(db, test_user.id)
    assert len(statements) == 1
    with capture_sql(db_engine) as after:
        await _codes(db, test_user.id)
        await _codes(db, test_user.id)
    assert len(after) == 2
