"""Validation helpers for statement extraction."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import islice, takewhile
from typing import Any

from src.audit.base.promotion import STATEMENT_BALANCE_TOLERANCE as BALANCE_TOLERANCE
from src.audit.money.adopt import balance_check
from src.extraction.base.normalization_engine import sanitize_account_last4

HIGH_CONFIDENCE_AUTO_APPROVE_THRESHOLD = 85
IN_DIRECTION_ALIASES = {"IN", "CREDIT", "CR", "DEPOSIT", "INFLOW"}
OUT_DIRECTION_ALIASES = {"OUT", "DEBIT", "DR", "WITHDRAWAL", "WITHDRAW", "OUTFLOW", "PAYMENT"}
BROKERAGE_MIN_PLAUSIBLE_TXNS = 2
UNDER_EXTRACTION_SCORE_CAP = 60
UNVERIFIED_SOURCE_SCORE_CAP = 80
MISSING_BALANCE_SCORE_CAP = 59

# Independent channel reliabilities (p_k = 1 - channel error probability) combined as 1 - prod(1 - p_k).
CHANNEL_RELIABILITY_BALANCE_EQUATION = Decimal("0.75")
CHANNEL_RELIABILITY_SOURCE_PROOF = Decimal("0.85")
CHANNEL_RELIABILITY_SPLIT_META = Decimal("0.45")
CHANNEL_RELIABILITY_PROGRESSION = Decimal("0.35")
CHANNEL_RELIABILITY_STRUCTURE = Decimal("0.40")


def normalize_amount_direction(amount: Decimal, direction_value: Any = None) -> tuple[Decimal, str]:
    """Return absolute amount plus canonical IN/OUT direction."""
    direction = str(direction_value or "").strip().upper()
    if direction in IN_DIRECTION_ALIASES:
        return abs(amount), "IN"
    if direction in OUT_DIRECTION_ALIASES:
        return abs(amount), "OUT"
    return abs(amount), ("OUT" if amount < 0 else "IN")


def should_invert_positive_balance_owed(
    opening: Decimal,
    closing: Decimal,
    net: Decimal,
    txn_count: int,
    *,
    tolerance: Decimal = BALANCE_TOLERANCE,
) -> bool:
    """Return True when credit-card positive balance-owed sign inversion reconciles the chain."""
    return (
        (txn_count >= 2 or (opening > Decimal("0") and closing >= Decimal("0")))
        and net != Decimal("0")
        and abs((opening + net) - closing) > tolerance
        and abs((opening - net) - closing) <= Decimal("0.01")
    )


def _safe_parse_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except (ValueError, TypeError, InvalidOperation):
        return None


def repair_directions_from_running_balance(
    transactions: list[dict[str, Any]], *, opening_balance: Decimal | None = None
) -> int:
    """Set each direction that the printed running balance contradicts. Return the number of rows changed.

    A row is proven when the step from the previous balance equals its amount. The repair runs only when fewer
    than half of the proven rows disagree: a card that prints balances owed disagrees on every row, and the
    sign inversion handles it.
    """
    previous = opening_balance
    proven: list[tuple[dict[str, Any], Decimal, str, str]] = []
    for txn in transactions:
        balance = _safe_parse_decimal(txn.get("balance_after"))
        raw_amount = _safe_parse_decimal(txn.get("amount"))
        if balance is None:
            previous = None
            continue
        if raw_amount is not None and previous is not None:
            amount, stated = normalize_amount_direction(raw_amount, txn.get("direction"))
            step = balance - previous
            if step != 0 and abs(abs(step) - amount) <= BALANCE_TOLERANCE:
                proven.append((txn, amount, stated, "IN" if step > 0 else "OUT"))
        previous = balance
    wrong = [row for row in proven if row[2] != row[3]]
    if not wrong or len(wrong) * 2 >= len(proven):
        return 0
    for txn, amount, _stated, direction in wrong:
        txn["amount"] = str(amount)
        txn["direction"] = direction
    return len(wrong)


@dataclass(frozen=True, slots=True)
class BalanceNormalizationResult:
    """Normalized statement payload paired with printed source balance facts."""

    payload: dict[str, Any]
    printed_opening_balance: Decimal | None
    printed_closing_balance: Decimal | None
    printed_balances: tuple[dict[str, str], ...]
    # The number of rows whose direction the printed running balance changed.
    directions_repaired: int = 0


@dataclass(frozen=True, slots=True)
class AccountExtractionSlice:
    """One normalized per-account payload produced by multi-account splitting."""

    payload: dict[str, Any]
    sub_account_key: str
    analysis: BalanceNormalizationResult


def analyze_statement_balance_payload(
    extracted: dict[str, Any], *, is_credit_card: bool = False
) -> BalanceNormalizationResult:
    """Normalize printed balances & middle-row directions without writing derived endpoints back as printed facts."""
    if not isinstance(extracted, dict):
        return BalanceNormalizationResult(
            payload=extracted,
            printed_opening_balance=None,
            printed_closing_balance=None,
            printed_balances=(),
        )

    raw_txns = extracted.get("transactions")
    transactions = [txn for txn in raw_txns if isinstance(txn, dict)] if isinstance(raw_txns, list) else []
    header_ccy = str(extracted.get("currency") or "").strip().upper() or None
    txn_groups: dict[str, list[dict[str, Any]]] = {}
    for txn in transactions:
        ccy = str(txn.get("currency") or header_ccy or "").strip().upper()
        if ccy:
            txn_groups.setdefault(ccy, []).append(txn)

    raw_balances = extracted.get("balances")
    printed_balances_list: list[dict[str, str]] = []
    if isinstance(raw_balances, list) and raw_balances:
        primary_bucket = next(
            (
                b
                for b in raw_balances
                if isinstance(b, dict) and str(b.get("currency") or "").strip().upper() == (header_ccy or "")
            ),
            raw_balances[0] if isinstance(raw_balances[0], dict) else None,
        )
        if isinstance(primary_bucket, dict):
            if extracted.get("currency") is None and primary_bucket.get("currency"):
                extracted["currency"] = str(primary_bucket["currency"]).strip().upper()
            if extracted.get("opening_balance") is None and primary_bucket.get("opening") is not None:
                extracted["opening_balance"] = str(primary_bucket["opening"])
            if extracted.get("closing_balance") is None and primary_bucket.get("closing") is not None:
                extracted["closing_balance"] = str(primary_bucket["closing"])
        for b in raw_balances:
            if (
                isinstance(b, dict)
                and b.get("currency")
                and b.get("opening") is not None
                and b.get("closing") is not None
            ):
                printed_balances_list.append(
                    {
                        "currency": str(b["currency"]).strip().upper(),
                        "opening": str(b["opening"]),
                        "closing": str(b["closing"]),
                    }
                )
        if len(raw_balances) == 1 and len(txn_groups) <= 1:
            # A one-entry list repeats the scalar fields; keeping it would skip the card sign inversion below.
            del extracted["balances"]

    opening_dec = _safe_parse_decimal(extracted.get("opening_balance"))
    closing_dec = _safe_parse_decimal(extracted.get("closing_balance"))
    single_currency = len(txn_groups) <= 1
    directions_repaired = sum(
        repair_directions_from_running_balance(group, opening_balance=opening_dec if single_currency else None)
        for group in ([transactions] if single_currency else txn_groups.values())
    )
    if single_currency and extracted.get("balance_source") != WORKED_OUT_BALANCES:
        movements = _movements(transactions, opening_dec, closing_dec)
        if len(movements) < len(transactions):
            extracted["transactions"] = transactions = movements

    if not extracted.get("balances") and opening_dec is not None and closing_dec is not None and len(transactions) >= 1:
        parsed_amts = [(_safe_parse_decimal(txn.get("amount")), txn.get("direction")) for txn in transactions]
        if all(amt is not None for amt, _ in parsed_amts):
            net = sum(
                (
                    amt if direction == "IN" else -amt
                    for raw_amt, raw_dir in parsed_amts
                    if raw_amt is not None
                    for amt, direction in (normalize_amount_direction(raw_amt, raw_dir),)
                ),
                Decimal("0"),
            )
            if should_invert_positive_balance_owed(opening_dec, closing_dec, net, len(transactions)):
                opening_dec = -opening_dec
                closing_dec = -closing_dec
                extracted["opening_balance"] = str(opening_dec)
                extracted["closing_balance"] = str(closing_dec)
                for txn in transactions:
                    bal = _safe_parse_decimal(txn.get("balance_after"))
                    if bal is not None and bal > Decimal("0"):
                        txn["balance_after"] = str(-bal)
            elif (
                is_credit_card
                and opening_dec >= Decimal("0")
                and closing_dec >= Decimal("0")
                and (opening_dec > Decimal("0") or closing_dec > Decimal("0"))
                and net != Decimal("0")
                and abs((opening_dec + net) - closing_dec) <= Decimal("0.01")
            ):
                opening_dec = -opening_dec
                closing_dec = -closing_dec
                extracted["opening_balance"] = str(opening_dec)
                extracted["closing_balance"] = str(closing_dec)
                for txn in transactions:
                    raw_amt = _safe_parse_decimal(txn.get("amount"))
                    if raw_amt is not None:
                        amt, direction = normalize_amount_direction(raw_amt, txn.get("direction"))
                        txn["amount"] = str(amt)
                        txn["direction"] = "OUT" if direction == "IN" else "IN"
                    bal = _safe_parse_decimal(txn.get("balance_after"))
                    if bal is not None and bal > Decimal("0"):
                        txn["balance_after"] = str(-bal)

    return BalanceNormalizationResult(
        payload=extracted,
        printed_opening_balance=opening_dec,
        printed_closing_balance=closing_dec,
        printed_balances=tuple(printed_balances_list),
        directions_repaired=directions_repaired,
    )


class DuplicateCurrencyError(ValueError):
    """The balances of one statement list the same currency twice (usually two accounts in one PDF)."""

    def __init__(self, currency: str) -> None:
        super().__init__(f"Duplicate currency in balances: {currency}")
        self.currency = currency


def _currency_buckets(extracted: dict[str, Any]) -> list[dict[str, Any]]:
    raw_balances = extracted.get("balances")
    if raw_balances:
        buckets: list[dict[str, Any]] = []
        seen: set[str] = set()
        for entry in raw_balances:
            currency = (entry.get("currency") or "*").strip().upper() or "*"
            if currency in seen:
                raise DuplicateCurrencyError(currency)
            seen.add(currency)
            opening = _safe_parse_decimal(entry.get("opening"))
            closing = _safe_parse_decimal(entry.get("closing"))
            if opening is None or closing is None:
                # A currency without both figures has no balance to check. The others keep theirs.
                continue
            buckets.append(
                {
                    "currency": currency,
                    "opening": opening,
                    "closing": closing,
                }
            )
        return buckets

    header_currency = (extracted.get("currency") or "*").strip().upper() or "*"
    opening = _safe_parse_decimal(extracted.get("opening_balance"))
    closing = _safe_parse_decimal(extracted.get("closing_balance"))
    if opening is None or closing is None:
        raise ValueError("Printed opening and closing balances are required")
    return [
        {
            "currency": header_currency,
            "opening": opening,
            "closing": closing,
        }
    ]


def validate_balance_per_currency(
    extracted: dict[str, Any], *, tolerance: Decimal = BALANCE_TOLERANCE
) -> dict[str, Any]:
    """Validate opening + IN - OUT == closing independently per currency."""
    try:
        buckets = _currency_buckets(extracted)
        if not buckets:
            raise ValueError("Printed opening and closing balances are required")
        single_bucket_ccy = buckets[0]["currency"] if len(buckets) == 1 else None
        nets: dict[str, Decimal] = {b["currency"]: Decimal("0") for b in buckets}
        for txn in extracted.get("transactions", []):
            amount, direction = normalize_amount_direction(Decimal(str(txn["amount"])), txn.get("direction"))
            ccy = (txn.get("currency") or single_bucket_ccy or "*").strip().upper() or "*"
            nets[ccy] = nets.get(ccy, Decimal("0")) + (amount if direction == "IN" else -amount)
    except (ValueError, KeyError, InvalidOperation) as exc:
        return {
            "balance_valid": False,
            "balance_computable": False,
            "per_currency": [],
            "notes": f"Validation error: {exc}",
        }

    declared = {bucket["currency"] for bucket in buckets}
    per_currency: list[dict[str, Any]] = []
    for bucket in buckets:
        ccy = bucket["currency"]
        result = validate_balance_explicit(
            bucket["opening"], bucket["closing"], nets.get(ccy, Decimal("0")), currency=ccy, tolerance=tolerance
        )
        result["currency"] = ccy
        result["declared_balance"] = True
        per_currency.append(result)

    for ccy, net in nets.items():
        if ccy in declared:
            continue
        result = validate_balance_explicit(Decimal("0"), Decimal("0"), net, currency=ccy, tolerance=tolerance)
        result["currency"] = ccy
        result["declared_balance"] = False
        if result["notes"] is None:
            result["notes"] = f"No declared balance for currency {ccy}"
        per_currency.append(result)

    return {
        "balance_valid": all(r["balance_valid"] for r in per_currency),
        "balance_computable": True,
        "per_currency": per_currency,
    }


def bank_currency_balances(extracted: dict[str, Any]) -> list[dict[str, str]] | None:
    """Return the complete per-currency balances of a bank file that lists >= 2 currencies, else None."""
    if not isinstance(extracted, dict) or not extracted.get("balances"):
        return None
    buckets = _currency_buckets(extracted)
    listed = {(entry.get("currency") or "*").strip().upper() for entry in extracted["balances"]}
    if len(listed) < 2 or not buckets:
        return None
    return [
        {"currency": bucket["currency"], "opening": str(bucket["opening"]), "closing": str(bucket["closing"])}
        for bucket in buckets
    ]


def evaluate_statement_balance(
    *,
    opening: Decimal | None,
    closing: Decimal | None,
    currency: str | None,
    currency_balances: list[dict[str, Any]] | None,
    transactions: Sequence[dict[str, Any]],
    tolerance: Decimal = BALANCE_TOLERANCE,
) -> dict[str, Any]:
    """Single canonical balance-equation evaluator shared across parse and approval (#2964)."""
    if currency_balances:
        per_ccy_res = validate_balance_per_currency(
            {"balances": currency_balances, "transactions": list(transactions)}, tolerance=tolerance
        )
        return {
            "balance_valid": per_ccy_res["balance_valid"],
            "balance_computable": per_ccy_res["balance_computable"],
            "balance_proof_available": True,
            "expected_closing": "0",
            "actual_closing": "0",
            "difference": "0.00",
            "per_currency": per_ccy_res.get("per_currency", []),
            "notes": per_ccy_res.get("notes"),
        }
    if opening is None or closing is None:
        return {
            "balance_valid": False,
            "balance_computable": False,
            "balance_proof_available": False,
            "expected_closing": "0",
            "actual_closing": str(closing) if closing is not None else "0",
            "difference": "0",
            "per_currency": [],
            "notes": "Printed opening and closing balances are required",
        }
    net = Decimal("0")
    for txn in transactions:
        raw_amt = _safe_parse_decimal(txn.get("amount"))
        if raw_amt is None:
            return {
                "balance_valid": False,
                "balance_computable": False,
                "balance_proof_available": True,
                "expected_closing": "0",
                "actual_closing": str(closing),
                "difference": "0",
                "per_currency": [],
                "notes": f"Validation error: invalid amount {txn.get('amount')!r}",
            }
        amount, direction = normalize_amount_direction(raw_amt, txn.get("direction"))
        net += amount if direction == "IN" else -amount
    result = validate_balance_explicit(opening, closing, net, currency=currency, tolerance=tolerance)
    result["balance_proof_available"] = True
    result["per_currency"] = []
    return result


def balance_gap_suspect_rows(amounts: Sequence[Decimal], gap: Decimal, limit: int = 5) -> list[int]:
    """Return the indexes of rows whose amount equals the balance gap or half of it.

    A row equal to the gap was dropped. A row equal to half of the gap has a flipped direction.
    """
    return [index for index, amount in enumerate(amounts) if amount in (gap, gap / 2)][:limit]


def balance_is_evaluable(opening: Any, closing: Any, per_currency: list[dict[str, str]] | None) -> bool:
    """Return True when the statement prints the balances that a reconcile check needs.

    A statement is evaluable with a per-currency balance list, or with both a scalar opening
    and a scalar closing balance. A missing balance cannot reconcile in any later pass.
    """
    if per_currency:
        return True
    return opening not in (None, "") and closing not in (None, "")


def validate_balance_explicit(
    opening: Decimal,
    closing: Decimal,
    net_transactions: Decimal,
    currency: str | None = None,
    *,
    tolerance: Decimal = BALANCE_TOLERANCE,
) -> dict[str, Any]:
    expected_closing, diff = balance_check(opening, closing, net_transactions, currency)
    balance_valid = diff <= tolerance
    return {
        "balance_valid": balance_valid,
        "balance_computable": True,
        "expected_closing": str(expected_closing),
        "actual_closing": str(closing),
        "difference": f"{diff:.2f}",
        "raw_difference": str(diff),
        "notes": None if balance_valid else f"Balance mismatch: expected {expected_closing}, got {closing}",
    }


@dataclass(frozen=True)
class ChainBreak:
    """The first printed balance to which the rows do not lead."""

    index: int
    expected_balance: Decimal
    observed_balance: Decimal

    @property
    def delta(self) -> Decimal:
        return self.observed_balance - self.expected_balance


#: A row of the chain: its place in the list, its day, its signed amount and the balance beside it.
_ChainRow = tuple[int, Any, Decimal, Decimal | None]


def _chain_rows(transactions: list[dict[str, Any]]) -> list[_ChainRow]:
    """The rows that have an amount, as the chain reads them."""
    rows: list[_ChainRow] = []
    for index, txn in enumerate(transactions):
        amount = _safe_parse_decimal(txn.get("amount"))
        if amount is not None:
            amount, direction = normalize_amount_direction(amount, txn.get("direction"))
            signed = amount if direction == "IN" else -amount
            rows.append((index, txn.get("date"), signed, _safe_parse_decimal(txn.get("balance_after"))))
    return rows


def _rest_of_day(rows: list[_ChainRow], start: int, day: Any) -> Decimal:
    """What the rows from ``start`` on move on ``day``, up to the next printed balance."""
    unprinted = takewhile(lambda row: row[1] == day and row[3] is None, islice(rows, start, None))
    return sum((row[2] for row in unprinted), Decimal("0"))


def _walk_chain(
    rows: list[_ChainRow], opening: Decimal | None = None, tolerance: Decimal = BALANCE_TOLERANCE
) -> tuple[list[ChainBreak | None], Decimal | None]:
    """Follow the rows from one printed balance to the next.

    A bank may print one balance for a day of several rows. Then the rows without one count towards the next balance,
    and a balance beside the first row of the day may already hold the rest of that day.

    Return one entry for each step to a printed balance (``None``: it adds up), and the balance after the last row.
    """
    steps: list[ChainBreak | None] = []
    running = opening
    for place, (index, day, signed, observed) in enumerate(rows, start=1):
        running = running + signed if running is not None else None
        if observed is None:
            continue
        rest_of_day = Decimal("0")
        if running is not None:
            broken = None
            if abs(observed - running) > tolerance:
                rest_of_day = _rest_of_day(rows, place, day)
                if abs(observed - running - rest_of_day) > tolerance:
                    broken = ChainBreak(index=index, expected_balance=running, observed_balance=observed)
                    rest_of_day = Decimal("0")
            steps.append(broken)
        running = observed - rest_of_day
    return steps, running


def detect_balance_chain_break(
    transactions: list[dict[str, Any]],
    *,
    opening_balance: Decimal | None = None,
    tolerance: Decimal = BALANCE_TOLERANCE,
) -> ChainBreak | None:
    """The first printed balance to which the rows do not lead."""
    steps, _ = _walk_chain(_chain_rows(transactions), opening_balance, tolerance)
    return next((step for step in steps if step is not None), None)


def _movements(
    transactions: list[dict[str, Any]], opening: Decimal | None, closing: Decimal | None
) -> list[dict[str, Any]]:
    """The rows that moved the account.

    When the rows with a balance beside them lead from the printed opening to the printed closing, step by step,
    and all rows together do not, a line without a balance is a figure that the bank sums up, not a movement.
    """
    beside = [txn for txn in transactions if _safe_parse_decimal(txn.get("balance_after")) is not None]
    chain = _chain_rows(beside)
    if opening is None or closing is None or not chain:
        return transactions
    if abs(opening + sum(row[2] for row in _chain_rows(transactions)) - closing) <= BALANCE_TOLERANCE:
        return transactions
    for order in (chain, chain[::-1]):  # A file may list the newest row first.
        steps, end = _walk_chain(order, opening)
        if all(step is None for step in steps) and abs(end - closing) <= BALANCE_TOLERANCE:
            return beside
    return transactions


def _balances_beside(
    transactions: list[dict[str, Any]], *, is_credit_card: bool
) -> tuple[Decimal, Decimal, bool] | None:
    """The balance before the first row and after the last one, from the balances beside the rows.

    The third value says that the file prints what is owed, so that a purchase raises it; the two balances are then
    below zero. ``None``: no row has a balance, fewer than half of the steps between them add up, or a card's
    balances are above zero and the steps do not say that they are owed, or they are all credit.
    """
    listed = _chain_rows(transactions)
    if all(row[3] is None for row in listed):
        return None
    # A file may list the newest row first. The dates say so; on one day only the balances can.
    first, last = str(listed[0][1]), str(listed[-1][1])
    orders = [listed, listed[::-1]] if first == last else [listed[::-1] if first > last else listed]
    # The normal sign comes first, so it wins a tie.
    readings = [(order, False) for order in orders] + [
        ([(*row[:3], None if row[3] is None else -row[3]) for row in order], True) for order in orders
    ]
    rows, owed = max(readings, key=lambda reading: _walk_chain(reading[0])[0].count(None))
    steps = _walk_chain(rows)[0]
    if steps.count(None) * 2 < len(steps):
        return None
    place = next(place for place, row in enumerate(rows, start=1) if row[3] is not None)
    _, day, _, balance = rows[place - 1]
    opening = balance - sum(row[2] for row in rows[:place])
    # The first printed balance may stand beside the first row of its day. Then the next steps say so.
    opening = max(
        (opening, opening - _rest_of_day(rows, place, day)), key=lambda start: _walk_chain(rows, start)[0].count(None)
    )
    closing = _walk_chain(rows, opening)[1]
    # On a card, a balance above zero may be what can still be spent: only the steps can say that it is owed. A pair
    # that is all credit would be read as owed further on, which turns its rows round.
    if is_credit_card and max(opening, closing) > 0 and (not owed or min(opening, closing) >= 0):
        return None
    return opening, closing, owed


#: ``balance_source`` of a reading of which a balance comes from the balances beside its rows.
WORKED_OUT_BALANCES = "worked_out_from_rows"


def _code(item: dict[str, Any]) -> str:
    return str(item.get("currency") or "").strip().upper()


def work_out_balances(reading: dict[str, Any], *, is_credit_card: bool = False) -> None:
    """Give a reading of one account the opening and closing balance that its file does not print, per currency.

    A bank may print the balance beside the rows only. A balance that the file prints is never replaced. A reading
    of several currencies lists each of them in ``balances``.
    """
    rows = [txn for txn in reading.get("transactions") or [] if isinstance(txn, dict)]
    if reading.get("positions") or all(txn.get("balance_after") is None for txn in rows):
        return
    raw = reading.get("balances")
    listed = [entry for entry in raw if isinstance(entry, dict)] if isinstance(raw, list) else []
    main = next(filter(None, map(_code, [reading, *rows, *listed])), "")
    of: dict[str, list[dict[str, Any]]] = {_code(entry) or main: [] for entry in listed}
    for txn in rows:
        of.setdefault(_code(txn) or main, []).append(txn)
    entries = {_code(entry) or main: entry for entry in reversed(listed)}  # The first entry of a currency counts.
    several = len(of) > 1
    if several:
        reading["currency"] = main
        for txn in rows:
            txn["currency"] = _code(txn) or main

    for currency, of_currency in of.items():
        entry = entries.get(currency, {"currency": currency})
        in_header = currency == main or not several
        ends = [entry.get("opening"), entry.get("closing")]
        if in_header:
            scalars = (reading.get("opening_balance"), reading.get("closing_balance"))
            ends = [end if scalar is None else scalar for end, scalar in zip(ends, scalars, strict=True)]
        printed = [_safe_parse_decimal(end) for end in ends]
        if None in printed and (found := _balances_beside(of_currency, is_credit_card=is_credit_card)):
            opening, closing, owed = found
            if owed:
                for txn in of_currency:
                    if (balance := _safe_parse_decimal(txn.get("balance_after"))) is not None:
                        txn["balance_after"] = str(-balance)
            for side, (said, worked) in enumerate(zip(printed, (opening, closing), strict=True)):
                if said is None:
                    ends[side] = str(worked)
                elif owed and abs(worked + said) < abs(worked - said):
                    ends[side] = str(-said)  # Printed as owed, as the rows beside it are.
            reading["balance_source"] = WORKED_OUT_BALANCES
        entry["opening"], entry["closing"] = ends
        if in_header:
            reading["opening_balance"], reading["closing_balance"] = ends
        if several and currency not in entries:
            listed.append(entry)
    if several:
        reading["balances"] = listed


def count_within_document_dedup_collapse(dedup_hashes: list[str]) -> int:
    return len(dedup_hashes) - len(set(dedup_hashes)) if dedup_hashes else 0


def validate_completeness(extracted: dict[str, Any]) -> list[str]:
    required_fields = ("institution", "period_start", "period_end", "opening_balance", "closing_balance")
    return [field for field in required_fields if not extracted.get(field)]


@dataclass(frozen=True, slots=True)
class ConfidenceBreakdown:
    """Auditable multi-channel confidence calculation using 1 - prod(1 - p_k)."""

    score: int
    combined_probability: Decimal
    active_channels: dict[str, Decimal]
    capped_reason: str | None = None


def _balance_progression_ratio(transactions: Sequence[dict[str, Any]]) -> Decimal:
    balances = []
    for txn in transactions:
        bal, amt = txn.get("balance_after"), txn.get("amount")
        if bal is not None and amt is not None:
            try:
                amount, direction = normalize_amount_direction(
                    Decimal(str(amt)), str(txn.get("direction", "IN")).upper()
                )
                balances.append((Decimal(str(bal)), amount, direction))
            except (ValueError, TypeError, InvalidOperation):
                continue

    if len(balances) < 2:
        return Decimal("0")
    consistent = sum(
        1
        for i in range(1, len(balances))
        if abs(balances[i][0] - (balances[i - 1][0] + (balances[i][1] if balances[i][2] == "IN" else -balances[i][1])))
        <= BALANCE_TOLERANCE
    )
    return Decimal(consistent) / Decimal(len(balances) - 1)


def _currency_consistency_ratio(transactions: Sequence[dict[str, Any]], header_currency: str | None) -> Decimal:
    if not transactions:
        return Decimal("0")
    all_currencies = [txn.get("currency") for txn in transactions]
    non_empty = [c for c in all_currencies if c]
    if not non_empty:
        return Decimal("0")
    target = header_currency or Counter(non_empty).most_common(1)[0][0]
    return Decimal(sum(1 for c in all_currencies if c == target)) / Decimal(len(transactions))


def compute_confidence_breakdown(
    extracted: dict[str, Any],
    balance_result: dict[str, Any],
    missing_fields: list[str] | None = None,
    *,
    is_brokerage: bool = False,
    effective_txn_count: int | None = None,
    source_verified: bool | None = None,
    split_meta_agreed: bool | None = None,
    has_source_fact_gaps: bool = False,
    closing_not_in_source: bool = False,
    opening_not_in_source: bool = False,
    has_source_review_reason: bool = False,
) -> ConfidenceBreakdown:
    """Compute auditable confidence (0-100) via 1 - prod(1 - p_k) over independent channels."""
    if missing_fields is None:
        missing_fields = validate_completeness(extracted)

    transactions = extracted.get("transactions", []) or []
    txn_count = len(transactions)

    format_valid = True
    try:
        if extracted.get("period_start"):
            date.fromisoformat(str(extracted["period_start"]))
        if extracted.get("period_end"):
            date.fromisoformat(str(extracted["period_end"]))
        Decimal(str(extracted.get("opening_balance", "0") or "0"))
        Decimal(str(extracted.get("closing_balance", "0") or "0"))
    except (ValueError, TypeError, InvalidOperation):
        format_valid = False

    progression_ratio = _balance_progression_ratio(transactions)
    currency_ratio = _currency_consistency_ratio(transactions, extracted.get("currency"))
    proof_available = balance_result.get("balance_proof_available", True)
    balance_valid = bool(proof_available and balance_result.get("balance_valid"))

    channels: dict[str, Decimal] = {}
    if balance_valid:
        channels["balance_equation"] = CHANNEL_RELIABILITY_BALANCE_EQUATION
    if source_verified is True:
        channels["source_proof"] = CHANNEL_RELIABILITY_SOURCE_PROOF
    if split_meta_agreed is True:
        channels["split_meta"] = CHANNEL_RELIABILITY_SPLIT_META
    if progression_ratio > 0:
        channels["progression"] = CHANNEL_RELIABILITY_PROGRESSION * progression_ratio

    if balance_valid and source_verified is None and format_valid and not missing_fields and txn_count >= 1:
        channels["structure"] = CHANNEL_RELIABILITY_STRUCTURE
    if balance_valid and currency_ratio > 0 and source_verified is None:
        channels["currency"] = Decimal("0.15") * currency_ratio

    error_product = Decimal("1")
    for p_k in channels.values():
        error_product *= Decimal("1") - p_k
    combined = Decimal("1") - error_product

    capped_reason: str | None = None
    if not proof_available:
        raw_score = int((combined * Decimal("100")).quantize(Decimal("1")))
        score = min(raw_score, MISSING_BALANCE_SCORE_CAP)
        capped_reason = "missing_printed_balances"
    elif balance_valid:
        # An account at rest has no rows. Two readings that agree on its equal balances say so.
        is_empty = txn_count == 0 and source_verified is not True
        penalties = len(missing_fields) * 5 + (0 if format_valid else 15) + (15 if is_empty else 0)
        if txn_count > 500:
            penalties += 5
        score = max(0, min(100, int((combined * Decimal("100")).quantize(Decimal("1"))) - penalties))
    else:
        try:
            diff = Decimal(str(balance_result.get("difference", "0") or "0"))
        except (ValueError, TypeError, InvalidOperation):
            diff = Decimal("999999")
        base_mismatch = 70 if diff <= Decimal("1.00") else (62 if diff <= Decimal("10.00") else 35)
        if not format_valid or txn_count == 0:
            base_mismatch = min(base_mismatch, 45)
        penalty = len(missing_fields) * 4
        score = max(0, min(84, base_mismatch - penalty + int(progression_ratio * Decimal("5"))))
        combined = Decimal(score) / Decimal("100")

    if has_source_fact_gaps or closing_not_in_source or opening_not_in_source or not proof_available:
        score = min(score, MISSING_BALANCE_SCORE_CAP)
        capped_reason = capped_reason or (
            "closing_not_in_source"
            if closing_not_in_source
            else ("opening_not_in_source" if opening_not_in_source else "missing_required_source_facts")
        )
    elif source_verified is False or has_source_review_reason:
        score = min(score, UNVERIFIED_SOURCE_SCORE_CAP)
        capped_reason = capped_reason or "unverified_source_modality"

    persisted_count = effective_txn_count if effective_txn_count is not None else txn_count
    if is_brokerage and persisted_count < BROKERAGE_MIN_PLAUSIBLE_TXNS:
        score = min(score, UNDER_EXTRACTION_SCORE_CAP)
        capped_reason = capped_reason or "brokerage_under_extraction"

    return ConfidenceBreakdown(
        score=score,
        combined_probability=combined.quantize(Decimal("0.0001")),
        active_channels=channels,
        capped_reason=capped_reason,
    )


def _sub_account_key(index: int, acct: str | None, currency: str | None, seen: set[str]) -> str:
    """Return '' for primary index 0, and a unique deterministic <=64-char partition key for siblings."""
    if index == 0:
        return ""
    raw = f"{acct or 'acct'}:{(currency or 'multi').upper()}"
    candidate = raw[:64]
    suffix_num = 1
    while candidate in seen:
        tag = f":{index}:{suffix_num}"
        candidate = f"{raw[: 64 - len(tag)]}{tag}"
        suffix_num += 1
    seen.add(candidate)
    return candidate


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
# A bank may book a row of the last days before the period on this statement.
BEFORE_PERIOD = timedelta(days=7)


def parse_iso_date(value: Any) -> date | None:
    """Return a parsed calendar date from a date instance or YYYY-MM-DD prefix, or None."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) < 10 or not _ISO_DATE_RE.match(text):
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _set_years_from_period(readings: list[dict[str, Any]]) -> None:
    """A file may print a day and a month beside a row and no year, and the model then writes any year.

    A date outside the statement period that is inside it with the year of the period's start or end gets that
    year. Not in a file without any row inside its period: there the period may be what was misread.
    """
    dated = [
        (txn, day, start, end)
        for reading in readings
        if (start := parse_iso_date(reading.get("period_start"))) and (end := parse_iso_date(reading.get("period_end")))
        for txn in reading.get("transactions") or []
        if isinstance(txn, dict) and (day := parse_iso_date(txn.get("date")))
    ]
    if not any(start <= day <= end for _, day, start, end in dated):
        return
    for txn, day, start, end in dated:
        if start - BEFORE_PERIOD <= day <= end:
            continue
        for year in (start.year, end.year):
            with suppress(ValueError):  # 29 February is no day of most years.
                if start <= (moved := day.replace(year=year)) <= end:
                    txn["date"] = moved.isoformat()


def split_multi_account_extraction(
    extracted: dict[str, Any], *, is_credit_card: bool = False
) -> list[AccountExtractionSlice]:
    """Split a consolidated multi-account payload into 1..N normalized AccountExtractionSlice values."""
    accounts = extracted.get("accounts")
    subs = [dict(item) for item in accounts if isinstance(item, dict)] if isinstance(accounts, list) else []
    subs = subs or [extracted]
    for sub in subs:
        for inherited in ("institution", "period_start", "period_end"):
            if sub.get(inherited) is None and extracted.get(inherited) is not None:
                sub[inherited] = extracted[inherited]
    _set_years_from_period(subs)
    seen_keys: set[str] = {""}
    slices: list[AccountExtractionSlice] = []
    for idx, sub in enumerate(subs):
        last4 = sanitize_account_last4(sub.get("account_last4"))
        ccy = str(sub.get("currency") or "").strip().upper() or None
        key = _sub_account_key(idx, last4, ccy, seen_keys)
        work_out_balances(sub, is_credit_card=is_credit_card)
        analysis = analyze_statement_balance_payload(sub, is_credit_card=is_credit_card)
        slices.append(AccountExtractionSlice(payload=analysis.payload, sub_account_key=key, analysis=analysis))
    return slices
