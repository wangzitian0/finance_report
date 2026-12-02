"""PostgreSQL integration tests for counter SQL store and atomic outbox emission."""

from __future__ import annotations

from uuid import uuid4

import sqlalchemy as sa

from src.counter import CounterKey, get_count, increment, read_count, record_increment
from src.counter.base.types.events import EVENT_TYPE
from src.counter.extension.sql import SqlCounterRepository
from src.platform.extension import STATUS_PENDING
from src.platform.extension.sql import OutboxRecord

from ._fake import InMemoryCounterRepository

KEY = CounterKey("report.generated")


async def _outbox_rows(db):
    return (await db.execute(sa.select(OutboxRecord).order_by(OutboxRecord.id))).scalars().all()


async def test_sql_bump_global_per_user_and_sync_parity(db) -> None:
    repo, u1, u2 = SqlCounterRepository(db), uuid4(), uuid4()
    assert [await repo.bump(u1, KEY), await repo.bump(u1, KEY), await repo.bump(u2, KEY)] == [1, 2, 1]
    assert (await repo.total(KEY), await repo.for_user(u1, KEY), await repo.for_user(u2, KEY)) == (3, 2, 1)
    assert (
        int(await read_count(db, key=KEY)),
        int(await read_count(db, key=KEY, user_id=u1)),
        int(await read_count(db, key=KEY, user_id=uuid4())),
    ) == (3, 2, 0)

    fake = InMemoryCounterRepository()
    await increment(fake, user_id=u1, key=KEY)
    await increment(fake, user_id=u1, key=KEY)
    assert int(await get_count(fake, key=KEY, user_id=u1)) == await repo.for_user(u1, KEY)


async def test_record_increment_writes_incremented_atomically(db) -> None:
    user_id = uuid4()
    count = await record_increment(db, user_id=user_id, key=KEY)
    await db.commit()
    assert int(count) == 1 and int(await read_count(db, key=KEY, user_id=user_id)) == 1
    rows = await _outbox_rows(db)
    assert len(rows) == 1
    row = rows[0]
    assert (
        row.event_type,
        row.source_pkg,
        row.status,
        row.payload["user_id"],
        row.payload["key"],
        row.payload["count"],
    ) == (
        EVENT_TYPE,
        "counter",
        STATUS_PENDING,
        str(user_id),
        KEY.value,
        1,
    )


async def test_rollback_leaves_neither_tally_nor_event(db) -> None:
    user_id = uuid4()
    await record_increment(db, user_id=user_id, key=KEY)
    await db.flush()
    await db.rollback()
    assert int(await read_count(db, key=KEY, user_id=user_id)) == 0 and await _outbox_rows(db) == []
