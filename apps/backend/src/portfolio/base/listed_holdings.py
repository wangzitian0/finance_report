"""The holdings that the broker files of a user show.

A broker file lists all that one account holds at the broker on its date.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from itertools import groupby


@dataclass(frozen=True, slots=True)
class ListedHolding:
    asset: str
    quantity: Decimal
    market_value: Decimal
    currency: str
    asset_type: str | None = None
    sector: str | None = None
    geography: str | None = None
    cost_basis: Decimal | None = None
    unit_cost: Decimal | None = None


@dataclass(frozen=True, slots=True)
class HoldingsList:
    """What one file lists."""

    broker: str
    # The number that the file prints. None: the broker has one account that no file numbers.
    account: str | None
    on: date
    uploaded_at: datetime
    document_id: str
    holdings: tuple[ListedHolding, ...]


@dataclass(frozen=True, slots=True)
class HeldOn:
    """What the user holds of one asset at one broker from one date on."""

    broker: str
    on: date
    holding: ListedHolding
    document_ids: tuple[str, ...]


def _together(first: ListedHolding, second: ListedHolding) -> ListedHolding:
    costs = (first.cost_basis, second.cost_basis)
    return replace(
        first,
        quantity=first.quantity + second.quantity,
        market_value=first.market_value + second.market_value,
        cost_basis=None if None in costs else sum(costs, Decimal("0")),
        unit_cost=None,
    )


def held_by_date(lists: Iterable[HoldingsList]) -> list[HeldOn]:
    """For each broker and each date with a list: the latest list of each account up to then, summed per asset.

    Of two lists of one account and date, the one uploaded last counts. An asset that the date before held and this
    one does not gets a quantity of 0.
    """
    by_broker: dict[str, list[HoldingsList]] = defaultdict(list)
    for listed in lists:
        by_broker[listed.broker].append(listed)

    held: list[HeldOn] = []
    for broker, of_broker in by_broker.items():
        latest: dict[str | None, HoldingsList] = {}
        before: dict[str, ListedHolding] = {}
        ordered = sorted(of_broker, key=lambda listed: (listed.on, listed.uploaded_at, listed.document_id))
        for on, same_day in groupby(ordered, key=lambda listed: listed.on):
            latest.update({listed.account: listed for listed in same_day})
            now: dict[str, ListedHolding] = {}
            sources: dict[str, set[str]] = defaultdict(set)
            for listed in latest.values():
                for holding in listed.holdings:
                    seen = now.get(holding.asset)
                    now[holding.asset] = holding if seen is None else _together(seen, holding)
                    sources[holding.asset].add(listed.document_id)
            now = {asset: holding for asset, holding in now.items() if holding.quantity}
            every = tuple(sorted(listed.document_id for listed in latest.values()))
            held += [HeldOn(broker, on, holding, tuple(sorted(sources[asset]))) for asset, holding in now.items()]
            for asset in before.keys() - now.keys():
                gone = replace(before[asset], quantity=Decimal("0"), market_value=Decimal("0"), cost_basis=None)
                held.append(HeldOn(broker, on, replace(gone, unit_cost=None), every))
            before = now
    return held
