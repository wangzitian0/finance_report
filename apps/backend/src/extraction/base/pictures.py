"""What the pictures in a file say, and which row each one is of. The model reads; code matches."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Protocol
from uuid import UUID

# A bank prints beside a cheque the day it cleared. A day that is only written on it may be some days before.
_NEAR_DAYS = 3


class _Row(Protocol):
    id: UUID
    on: date
    money_in: bool
    amount: Decimal
    text: str


@dataclass(frozen=True, slots=True)
class Picture:
    """One cheque, slip or receipt that a page shows."""

    page: int
    number: str
    amount: Decimal
    on: date | None
    payee: str
    payer: str
    memo: str


def pictures_of(reply: str, page: int) -> list[Picture]:
    """The pictures of one reply. An object without an amount cannot be matched and is left out."""
    found, at, decoder = [], 0, json.JSONDecoder()
    while (at := reply.find("{", at)) >= 0:
        try:
            said, at = decoder.raw_decode(reply, at)
        except ValueError:
            at += 1
            continue
        words = {key: str(said.get(key) or "").strip()[:100] for key in ("number", "date", "payee", "payer", "memo")}
        try:
            amount = abs(Decimal(re.sub(r"[^\d.\-]", "", str(said.get("amount") or ""))))
        except InvalidOperation:
            continue
        try:
            on = date.fromisoformat(words.pop("date"))
        except ValueError:
            on = None
        found.append(Picture(page=page, amount=amount, on=on, **words))
    return found


def match(readings: Sequence[Sequence[Picture]], rows: Sequence[_Row]) -> dict[UUID, tuple[str, str, int]]:
    """What the readings of the pictures say of the rows, as ``row id -> (the other side, memo, page)``.

    The first reading that names a row gives the name. A memo that another one reads otherwise is kept beside it.
    """
    named: dict[UUID, tuple[str, str, int]] = {}
    for reading in readings:
        for row, (party, memo, page) in _match(reading, rows).items():
            first, read, on = named.get(row, (party, memo, page))
            other = [memo] if memo and memo.upper() != read.upper() else []
            named[row] = (first or party, " / ".join([*filter(None, [read]), *other]), on)
    return named


def _match(pictures: Sequence[Picture], rows: Sequence[_Row]) -> dict[UUID, tuple[str, str, int]]:
    """Which row each picture of one reading is of.

    A picture is of the row with its amount and its number, else of the only row with its amount near its day. One that
    fits no row, or two, is dropped, and so is a row that two pictures name differently. The other side is the payee of
    money out and the payer of money in: a deposit slip that names only the holder of the account says nothing.
    """
    said: dict[UUID, set[tuple[str, str, int]]] = defaultdict(set)
    for picture in pictures:
        same = [row for row in rows if row.amount == picture.amount]
        number = picture.number.lstrip("#0")
        fits = [row for row in same if number and number in (n.lstrip("0") for n in re.findall(r"\d+", row.text))]
        fits = fits or [row for row in same if picture.on and abs((row.on - picture.on).days) <= _NEAR_DAYS]
        if len(fits) != 1:
            continue
        party = picture.payer if fits[0].money_in else picture.payee
        if party or (picture.memo and not fits[0].money_in):
            said[fits[0].id].add((party, picture.memo, picture.page))
    return {row: next(iter(of)) for row, of in said.items() if len({party.upper() for party, _, _ in of}) == 1}
