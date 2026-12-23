"""The invariants that the books of every journey must satisfy after the journey ends.

``journey_violations`` reads what the journey committed and returns each
violation at once. ``tests/integration/conftest.py`` runs it after every
integration test, so a journey gets it without code of its own.

The ledger facts (entry balance, line ownership, the processing account, net
income) are recomputed from the stored rows. The statements are read through
the public API, as each user that posted an entry. The rules are those of
``common/testing/journey_books.py``, which the browser journeys share.

The checks fail when the journey posted no entry: each of them would pass over
an empty ledger.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Sequence
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from uuid import UUID

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from common.testing import journey_books
from src.identity import create_access_token, get_effective_base_currency
from src.ledger import PROCESSING_ACCOUNT_CODE, verify_accounting_equation
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry
from src.reporting import verify_three_statement_articulation

_ORACLES = Path(__file__).resolve().parents[4] / "tests" / "benchmarks" / "oracles.py"


@lru_cache(maxsize=1)
def _oracles() -> ModuleType:
    # By path: ``tests`` is this backend package, so the repository-root ``tests.benchmarks`` has no import name here.
    spec = importlib.util.spec_from_file_location("journey_benchmark_oracles", _ORACLES)
    assert spec is not None and spec.loader is not None, _ORACLES
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def count_posted_entries(engine: AsyncEngine) -> int:
    async with _session_maker(engine)() as db:
        db.info["test_arrange_session"] = True
        return len(
            (await db.execute(select(JournalEntry.id).where(JournalEntry.status.in_(journey_books.POSTED)))).all()
        )


def _session_maker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def journey_violations(engine: AsyncEngine) -> list[str]:
    """Every invariant that the committed books break. Empty means the books are sound."""
    violations: list[str] = []
    async with _session_maker(engine)() as db:
        db.info["test_arrange_session"] = True
        entries = (await db.execute(select(JournalEntry).options(selectinload(JournalEntry.lines)))).scalars().all()
        accounts = {account.id: account for account in (await db.execute(select(Account))).scalars().all()}
        processing = {a.id for a in accounts.values() if a.is_system and a.code == PROCESSING_ACCOUNT_CODE}
        posted = [entry for entry in entries if entry.status in journey_books.POSTED]
        if not posted:
            return [journey_books.NO_POSTED_ENTRY]

        violations += journey_books.ownership_violations(entries, accounts)

        owners = sorted({entry.user_id for entry in posted}, key=str)
        for user_id in owners:
            base = await get_effective_base_currency(db, user_id=user_id)
            own = [e for e in entries if e.user_id == user_id]
            violations += journey_books.balance_violations(own, base)

            active = journey_books.active_entries(own)
            violations += journey_books.processing_violations(active, processing)

            try:
                holds = await verify_accounting_equation(db, user_id, base_currency=base)
            except Exception as error:  # noqa: BLE001 - a check that can not run is a violation, not a pass
                violations.append(f"accounting_equation: user {user_id}: {type(error).__name__}: {error}")
            else:
                if not holds:
                    violations.append(f"accounting_equation: user {user_id}: assets != claims on them")

            if active:
                violations += await _statement_violations(user_id, active, accounts, base)
    return violations


def _product_verdict(**facts) -> list[tuple[str, Decimal | None]]:
    return [(failure.code, failure.delta) for failure in verify_three_statement_articulation(**facts).failures]


async def _statement_violations(
    user_id: UUID, entries: Sequence[JournalEntry], accounts: dict[UUID, Account], base: str
) -> list[str]:
    from src.main import app

    start, end = journey_books.statement_period(entries)
    period = {"start_date": start.isoformat(), "end_date": end.isoformat()}
    token = create_access_token(data={"sub": str(user_id)})
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"Authorization": f"Bearer {token}"}
    ) as api:
        answers = (
            await api.get("/reports/balance-sheet", params={"as_of_date": end.isoformat()}),
            await api.get("/reports/income-statement", params=period),
            await api.get("/reports/cash-flow", params=period),
        )
    return journey_books.statement_violations(
        user_id,
        {
            name: (answer.status_code, answer.json())
            for name, answer in zip(journey_books.STATEMENT_NAMES, answers, strict=True)
        },
        entries,
        accounts,
        base,
        verdict=_product_verdict,
        oracle=_oracles().assert_triple_accounting_articulation,
    )
