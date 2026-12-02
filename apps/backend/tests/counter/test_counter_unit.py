"""Pure unit tests for counter value objects and in-memory operations."""

from __future__ import annotations

from uuid import uuid4

import pytest

from src.counter import (
    Count,
    CounterKey,
    InvalidCounterKeyError,
    NegativeCountError,
    get_count,
    increment,
)
from src.counter.base.types.events import EVENT_TYPE
from src.platform import RecordingEventBus

from ._fake import InMemoryCounterRepository

pytestmark = pytest.mark.no_db

KEY = CounterKey("report.generated")
OTHER = CounterKey("statement.uploaded")


def test_count_accepts_zero_and_positive() -> None:
    assert (int(Count(0)), int(Count(7)), Count(5)) == (0, 7, Count(5)) and Count(3) < Count(4)


@pytest.mark.parametrize("bad", [-1, True])
def test_count_rejects_negative(bad) -> None:
    with pytest.raises(NegativeCountError):
        Count(bad)


def test_counter_key_accepts_valid() -> None:
    assert all(
        (
            str(CounterKey(value)) == value
            for value in ("report.generated", "statement.uploaded", "a.b.c", "user.signed_in")
        )
    )


def test_counter_key_rejects_invalid() -> None:
    invalid = [
        "",
        "report",
        "Report.Generated",
        "report..generated",
        ".report",
        "report.",
        "report generated",
        "report-generated",
        "1report.generated",
    ]
    for value in invalid:
        with pytest.raises(InvalidCounterKeyError):
            CounterKey(value)


def test_counter_key_is_frozen_value_object() -> None:
    a, b = (CounterKey("report.generated"), CounterKey("report.generated"))
    assert a == b
    assert hash(a) == hash(b)
    assert len({a, b}) == 1
    with pytest.raises(Exception):
        a.value = "other.key"  # type: ignore[misc]


async def test_increment_per_user_and_emits_event() -> None:
    repo, bus, u1, u2 = InMemoryCounterRepository(), RecordingEventBus(), uuid4(), uuid4()
    assert await increment(repo, user_id=u1, key=KEY, bus=bus) == Count(1)
    assert await increment(repo, user_id=u1, key=KEY) == Count(2)
    assert await increment(repo, user_id=u2, key=KEY) == Count(1)
    assert await increment(repo, user_id=u1, key=OTHER) == Count(1)
    assert (await repo.for_user(u1, KEY), await repo.for_user(u2, KEY), await repo.for_user(u1, OTHER)) == (2, 1, 1)

    assert len(bus.published) == 1
    ev = bus.published[0]
    assert (ev.user_id, ev.key, ev.count, ev.event_type, ev.payload()["count"]) == (
        u1,
        KEY,
        1,
        EVENT_TYPE,
        1,
    ) and ev.occurred_at is not None


async def test_global_vs_per_user_and_unknown_count() -> None:
    repo, u1, u2 = InMemoryCounterRepository(), uuid4(), uuid4()
    assert (await get_count(repo, key=KEY), await get_count(repo, key=KEY, user_id=uuid4())) == (Count(0), Count(0))
    await increment(repo, user_id=u1, key=KEY)
    await increment(repo, user_id=u1, key=KEY)
    await increment(repo, user_id=u2, key=KEY)
    assert (
        await get_count(repo, key=KEY, user_id=u1),
        await get_count(repo, key=KEY, user_id=u2),
        await get_count(repo, key=KEY),
        await get_count(repo, key=KEY, user_id=None),
    ) == (
        Count(2),
        Count(1),
        Count(3),
        Count(3),
    )
