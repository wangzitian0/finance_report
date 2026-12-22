"""Fixtures of the integration journeys."""

from __future__ import annotations

import re

import pytest
import pytest_asyncio

from tests._support.journey_invariants import count_posted_entries, journey_violations

_OWNER_PREFIX = re.compile(r"\buser [0-9a-f]{8}-[0-9a-f-]{27}: ")
_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@pytest_asyncio.fixture(autouse=True)
async def journey_invariants(request: pytest.FixtureRequest, db_engine, patch_database_connection, db):
    """After each integration test, check the books that the test left (``tests/_support/journey_invariants.py``).

    Two markers change what the check expects, and both are refused when they
    stop being true:

    - ``no_ledger_journey(reason="...")``: the test is not a journey over the
      ledger. It fails if the test posted an entry.
    - ``known_invariant_gap("violation", ..., reason="...")``: the books of this
      journey break these invariants today. The test fails if it breaks another
      one, or stops breaking one of these.
    """
    opt_out = request.node.get_closest_marker("no_ledger_journey")
    gap = request.node.get_closest_marker("known_invariant_gap")
    for marker in (opt_out, gap):
        assert marker is None or marker.kwargs.get("reason"), f"{marker.name} needs reason=..."
    yield
    # A journey that only flushed its rows leaves them in its own session: commit them, so that the check and the
    # public API read the same books the journey ended with.
    await db.commit()
    try:
        if opt_out is not None:
            posted = await count_posted_entries(db_engine)
            assert posted == 0, f"no_ledger_journey is false: the test posted {posted} entries"
            return
        found = await journey_violations(db_engine)
        violations = sorted(_ID.sub("<id>", _OWNER_PREFIX.sub("", violation)) for violation in found)
        expected = sorted(gap.args) if gap is not None else []
        assert violations == expected, (
            "Invariants broken after the journey:\n"
            + "\n".join(violations or ["(none)"])
            + ("" if gap is None else "\nDeclared by known_invariant_gap:\n" + "\n".join(expected))
        )
    except AssertionError:
        # The verdict of the books check, not a broken fixture: ``common/testing/mutation_probe.py`` reads this.
        # Any other error means the check did not reach a verdict.
        request.node.user_properties.append(("books_check", "failed"))
        raise
