#!/usr/bin/env python3
"""Run every scenario benchmark case against the CI image stack and require each to pass.

The exit code of the runner is not enough here: its ratchet
(``tests/fixtures/benchmarks/ratchet_policy.json``) accepts a full suite with six
passes, so a seventh case could fail or be skipped. This step requires one PASS of
each of ``REQUIRED_CASES``, and also a zero exit code, which carries the runner's
accounting invariants.

The cases read two exchange rates that a deployed environment fetches from a market
data provider. The CI stack fetches none, so this step stores them first.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from tests.benchmarks import run_financial_scenario_benchmark as runner

REQUIRED_CASES = (
    "case_1",
    "case_2",
    "case_3",
    "case_4",
    "case_5",
    "case_6",
    "case_ui",
)
#: Dated before every statement of the cases. Both pairs have USD, the bridge currency, so
#: every other pair of SGD, USD and HKD derives from them. ZWL stays without a rate: case 6
#: needs that gap.
FX_RATE_DATE = date(2025, 1, 1)
FX_RATES = (
    ("USD", "SGD", Decimal("1.350000")),
    ("USD", "HKD", Decimal("7.800000")),
)


async def seed_fx_rates(database_url: str) -> None:
    """Store ``FX_RATES`` in the database of a local stack."""
    url = make_url(database_url)
    # A query parameter such as "?host=" replaces the host that the URL names.
    if url.host not in ("127.0.0.1", "localhost") or url.query:
        raise ValueError(
            f"Refusing to seed exchange rates on a non-local host: {url.host}"
        )
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO fx_rates "
                    "(id, base_currency, quote_currency, rate, rate_date, source, created_at) "
                    "VALUES (gen_random_uuid(), :base, :quote, :rate, :day, 'ci-scenarios', now()) "
                    "ON CONFLICT (base_currency, quote_currency, rate_date) DO NOTHING"
                ),
                [
                    {"base": base, "quote": quote, "rate": rate, "day": FX_RATE_DATE}
                    for base, quote, rate in FX_RATES
                ],
            )
    finally:
        await engine.dispose()


def problems_of(results: Sequence[Mapping[str, Any]]) -> list[str]:
    """Return why ``results`` is not one PASS of each required case."""
    problems: list[str] = []
    ran = sorted(str(result.get("case_id")) for result in results)
    if ran != sorted(REQUIRED_CASES):
        problems.append(f"ran {ran}, required {sorted(REQUIRED_CASES)}")
    for result in results:
        if result.get("status") != "PASS":
            reason = result.get("error_message") or result.get("details")
            problems.append(
                f"{result.get('case_id')}: {result.get('status')}: {reason}"
            )
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-url", required=True)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--json-report", type=Path, required=True)
    args = parser.parse_args(argv)

    asyncio.run(seed_fx_rates(args.database_url))
    # A report that an earlier run left must not stand in for this one.
    args.json_report.unlink(missing_ok=True)
    exit_code = runner.main(
        [
            "--app-url",
            args.app_url,
            "--case",
            "all",
            "--max-workers",
            "2",
            "--json-report",
            str(args.json_report),
        ]
    )
    results = (
        json.loads(args.json_report.read_text(encoding="utf-8"))["results"]
        if args.json_report.is_file()
        else []
    )
    problems = problems_of(results)
    if exit_code and not problems:
        problems.append(f"every case passed and the runner exited {exit_code}")
    for problem in problems:
        print(f"::error::scenario benchmark: {problem}")
    if not problems:
        print(
            f"Scenario benchmark: {len(results)} of {len(REQUIRED_CASES)} cases passed"
        )
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
