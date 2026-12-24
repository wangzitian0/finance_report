"""``counter.extension`` — the ORM model of the ``counter_tally`` table."""

from __future__ import annotations

from src.counter.extension.sql import CounterTally

__all__ = ["CounterTally"]
