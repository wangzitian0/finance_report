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


@pytest.mark.parametrize("bad", [-1, True])
def test_count_rejects_negative(bad) -> None:
    with pytest.raises(NegativeCountError):
        Count(bad)
