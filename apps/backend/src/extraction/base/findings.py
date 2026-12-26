"""The typed result of the checks of one statement reading, and the feedback that a model gets from it (#2964).

A reading is the JSON answer of the model for one account. Each failed check gives one finding. The findings of
a pass become one block of the next prompt, so the model reads the document again with the errors in view.
``PassScore`` and ``replaces`` decide which of two passes is kept.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any

from src.extraction.base.caliber_reconciler import check_brokerage_positions
from src.extraction.base.validation import (
    WORKED_OUT_BALANCES,
    _safe_parse_decimal,
    balance_is_evaluable,
    bank_currency_balances,
    evaluate_statement_balance,
)

# A feedback line names at most this many rows.
MAX_ROWS_NAMED_IN_FEEDBACK = 20
# A value of the reading is cut to this length before it enters the feedback.
MAX_FEEDBACK_VALUE_LENGTH = 40
# One feedback line is cut to this length.
MAX_FEEDBACK_LINE_LENGTH = 5000
# The feedback block holds at most this many findings.
MAX_FEEDBACK_FINDINGS = 30

_FEEDBACK_HEADER = """

Check results of your previous answer:
Code compared your previous answer for this document with the document. Each line below is one check that failed.
Read the document again and correct the answer. Copy only what the document prints.
Never change a value only to make a check pass.
"""
_FEEDBACK_END = "End of check results. Every rule above stays in force.\n"


class FindingCode(StrEnum):
    """The check that failed."""

    NO_ROWS = "no_rows"
    MISSING_FACT = "missing_fact"
    ROW_INVALID = "row_invalid"
    BALANCE_MISMATCH = "balance_mismatch"


@dataclass(frozen=True, slots=True)
class Finding:
    """One failed check of a reading. ``feedback`` is the sentence that the model gets."""

    code: FindingCode
    feedback: str
    rows: tuple[int, ...] = ()


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def _parse_iso_date(value: Any) -> date | None:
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


def _number(value: Any) -> Decimal | None:
    """Return a finite Decimal, or None. ``NaN`` and ``Infinity`` are not amounts."""
    number = _safe_parse_decimal(value)
    return number if number is not None and number.is_finite() else None


def _quoted(value: Any) -> str:
    """Return a value of the reading as a JSON string of bounded length.

    The reading comes from a document that a user uploaded. Each character that is not printable ASCII
    becomes "?", so a value cannot end the feedback block or add a line to it, and its length stays bounded.
    """
    text = "".join(char if " " <= char <= "~" else "?" for char in str(value)[:MAX_FEEDBACK_VALUE_LENGTH])
    return json.dumps(text)


def _rows_of(reading: dict[str, Any]) -> list[dict[str, Any]]:
    raw_rows = reading.get("transactions")
    return [txn for txn in raw_rows if isinstance(txn, dict)] if isinstance(raw_rows, list) else []


def _positions_of(reading: dict[str, Any]) -> list[dict[str, Any]]:
    raw_positions = reading.get("positions")
    return [pos for pos in raw_positions if isinstance(pos, dict)] if isinstance(raw_positions, list) else []


def _name_rows(transactions: list[dict[str, Any]], numbers: list[int]) -> str:
    named = [
        f"row {number} ({_quoted(transactions[number - 1].get('date'))}, "
        f"{_quoted(transactions[number - 1].get('amount'))})"
        for number in numbers[:MAX_ROWS_NAMED_IN_FEEDBACK]
    ]
    more = len(numbers) - MAX_ROWS_NAMED_IN_FEEDBACK
    return ", ".join(named) + (f" and {more} more" if more > 0 else "")


def _missing_fact_names(reading: dict[str, Any], *, institution_given: bool) -> list[str]:
    statement = reading.get("statement")
    nested_currency = statement.get("currency") if isinstance(statement, dict) else None
    present = {
        "institution": institution_given or bool(str(reading.get("institution") or "").strip()),
        "period_start": bool(reading.get("period_start")),
        "period_end": bool(reading.get("period_end")),
        "currency": bool(reading.get("currency") or nested_currency or reading.get("balances")),
    }
    return [name for name, has_value in present.items() if not has_value]


def _balance_result(reading: dict[str, Any]) -> dict[str, Any] | None:
    """Return the balance evaluation of a reading, or None when the reading has no balances to evaluate."""
    if _positions_of(reading):
        return None
    per_currency = bank_currency_balances(reading)
    opening, closing = reading.get("opening_balance"), reading.get("closing_balance")
    if not balance_is_evaluable(opening, closing, per_currency):
        return None
    result = evaluate_statement_balance(
        opening=_number(opening),
        closing=_number(closing),
        currency=reading.get("currency"),
        currency_balances=per_currency,
        transactions=_rows_of(reading),
    )
    # A balance worked out from the rows cannot prove them. It can only show a step that does not add up.
    if result.get("balance_valid") and reading.get("balance_source") == WORKED_OUT_BALANCES:
        return None
    return result


def _balance_finding(reading: dict[str, Any], transactions: list[dict[str, Any]]) -> Finding | None:
    result = _balance_result(reading)
    if result is None or result.get("balance_valid"):
        return None
    if bank_currency_balances(reading) or not result.get("balance_computable", True) or "raw_difference" not in result:
        return Finding(
            FindingCode.BALANCE_MISMATCH,
            "The opening balance plus the rows does not give the closing balance for each currency. "
            "Look for a missing row, a row read twice, or a wrong direction.",
        )
    gap = Decimal(str(result["raw_difference"]))
    amounts = [_number(txn.get("amount")) for txn in transactions]
    same = [number for number, amount in enumerate(amounts, start=1) if amount is not None and abs(amount) == gap]
    half = [number for number, amount in enumerate(amounts, start=1) if amount is not None and abs(amount) * 2 == gap]
    feedback = (
        f"The opening balance {_quoted(reading.get('opening_balance'))} plus the rows gives "
        f"{_quoted(result['expected_closing'])}. The closing balance of the answer is "
        f"{_quoted(reading.get('closing_balance'))}. The difference is {_quoted(result['difference'])}. "
        "Look for a missing row, a row read twice, or a wrong direction. "
        "If the document prints separate sub-accounts (distinct account numbers with their own opening and closing balances), "
        'return a top-level "accounts" list with one {account_last4, currency, opening_balance, closing_balance, transactions} object per account; '
        "include cleared checks from any CHECKS table as OUT transactions, and exclude DAILY BALANCE SUMMARY rows."
    )
    if same:
        feedback += f" An amount equal to the difference: {_name_rows(transactions, same)}."
    if half:
        feedback += f" An amount equal to half of the difference (a wrong direction): {_name_rows(transactions, half)}."
    return Finding(FindingCode.BALANCE_MISMATCH, feedback, rows=tuple(same + half))


def reading_findings(reading: dict[str, Any], *, institution_given: bool = False) -> list[Finding]:
    """Return one finding for each check that the reading of one bank account fails.

    ``institution_given`` is True when the caller supplied the institution, so
    the reading does not have to state it. An account without rows is not a
    finding here: ``document_findings`` judges the rows of the whole document.
    """
    transactions = _rows_of(reading)
    findings: list[Finding] = []

    missing = _missing_fact_names(reading, institution_given=institution_given)
    if missing:
        guidance = "Return each of them when the document prints it. Keep null when the document does not print it."
        if "institution" in missing:
            guidance += " For institution, inspect page headers, footers, legal disclaimers, URLs, and logo text."
        findings.append(
            Finding(
                FindingCode.MISSING_FACT,
                f"The answer has no value for: {', '.join(missing)}. {guidance}",
            )
        )

    invalid = [
        number
        for number, txn in enumerate(transactions, start=1)
        if not txn.get("date") or _number(txn.get("amount")) is None
    ]
    if invalid:
        findings.append(
            Finding(
                FindingCode.ROW_INVALID,
                f"These rows have no date, or an amount that is not a number: {_name_rows(transactions, invalid)}. "
                "Return the printed date as YYYY-MM-DD and the printed amount as a number.",
                rows=tuple(invalid),
            )
        )

    period_start = _parse_iso_date(reading.get("period_start"))
    period_end = _parse_iso_date(reading.get("period_end"))
    if period_start is not None and period_end is not None and period_start <= period_end:
        earliest_allowed = period_start - timedelta(days=7)
        out_of_period = [
            number
            for number, txn in enumerate(transactions, start=1)
            if (dt := _parse_iso_date(txn.get("date"))) is not None and (dt < earliest_allowed or dt > period_end)
        ]
        if out_of_period:
            findings.append(
                Finding(
                    FindingCode.ROW_INVALID,
                    f"These rows have dates outside the statement period {period_start.isoformat()} to "
                    f"{period_end.isoformat()}: {_name_rows(transactions, out_of_period)}. "
                    "Re-read the printed date (day, month, and year) on the document; do not swap day and month.",
                    rows=tuple(out_of_period),
                )
            )

    positions = _positions_of(reading)
    if positions:
        pos_ok, pos_reasons, _ = check_brokerage_positions(
            positions,
            reading,
            reading,
            total_pages=1,
            fallback_pages=(1,),
        )
        if not pos_ok:
            findings.append(
                Finding(
                    FindingCode.BALANCE_MISMATCH,
                    "; ".join(pos_reasons)
                    or "Brokerage positions arithmetic or total NAV validation failed. Re-check quantities, prices, market values, and total NAV.",
                )
            )
    else:
        balance = _balance_finding(reading, transactions)
        if balance is not None:
            findings.append(balance)

    return findings


def _balance_holds(reading: dict[str, Any]) -> bool:
    result = _balance_result(reading)
    return result is not None and bool(result.get("balance_valid"))


def document_findings(readings: list[dict[str, Any]], *, institution_given: bool = False) -> list[Finding]:
    """Return the findings of each account of one document, and ``no_rows`` when the document gave no row.

    An account without activity is correct when its printed balances are equal, so a balance equation
    that holds is the proof that a document without rows is complete.
    """
    findings: list[Finding] = []
    for reading in readings:
        of_account = reading_findings(reading, institution_given=institution_given)
        if len(readings) > 1:
            # Row numbers start again in each account, so each line names its account.
            name = f"Account {_quoted(reading.get('account_last4'))}: "
            of_account = [Finding(f.code, name + f.feedback, f.rows) for f in of_account]
        findings.extend(of_account)
    if not any(_rows_of(reading) or _positions_of(reading) for reading in readings) and not any(
        _balance_holds(r) for r in readings
    ):
        findings.insert(
            0,
            Finding(
                FindingCode.NO_ROWS,
                "The answer has no transaction row. Return each transaction row that the document prints.",
            ),
        )
    return findings


def check_feedback_block(findings: list[Finding]) -> str:
    """Return the findings as one block of a prompt, or "" when there is no finding."""
    if not findings:
        return ""
    # A balance gap comes first, so the limit of the block never hides it.
    ordered = sorted(findings, key=lambda finding: finding.code is not FindingCode.BALANCE_MISMATCH)
    lines = [
        f"{number}. {finding.feedback[:MAX_FEEDBACK_LINE_LENGTH]}\n"
        for number, finding in enumerate(ordered[:MAX_FEEDBACK_FINDINGS], start=1)
    ]
    more = len(ordered) - MAX_FEEDBACK_FINDINGS
    if more > 0:
        lines.append(f"And {more} more failed checks of the same kinds.\n")
    return "".join([_FEEDBACK_HEADER, *lines, _FEEDBACK_END])


@dataclass(frozen=True, slots=True)
class PassScore:
    """What decides whether one pass replaces another."""

    rows: int
    codes: frozenset[FindingCode]
    finding_count: int
    # True when one account or more has balances that the equation can judge.
    evaluable: bool
    # The sum of the balance differences. A balance that cannot be computed is the largest gap.
    gap: Decimal
    # The number of accounts that state the balance.
    opening_count: int
    closing_count: int
    # The rows of the accounts whose balance equation holds on balances that the text prints (or, for a
    # source without a text layer, on the stated balances).
    proven_rows: int
    # The number of accounts that have rows.
    accounts_with_rows: int

    @property
    def balance_fails(self) -> bool:
        return FindingCode.BALANCE_MISMATCH in self.codes

    @property
    def balance_proven(self) -> bool:
        """True when each account with rows holds its balance equation, on balances that no text check questions."""
        return self.rows > 0 and self.proven_rows == self.rows and not self.balance_fails

    @property
    def unusable(self) -> bool:
        """True when the persist step cannot store the reading: it has no row, or a row is invalid."""
        return bool(self.codes & {FindingCode.NO_ROWS, FindingCode.ROW_INVALID})

    @property
    def rank(self) -> tuple[int, int, Decimal, int, int]:
        """Lower is better: usable, no balance gap, the smaller gap, more proven rows, the fewer findings."""
        return (int(self.unusable), int(self.balance_fails), self.gap, -self.proven_rows, self.finding_count)


def _states_balance(reading: dict[str, Any], field: str, bucket_field: str) -> bool:
    if reading.get("balance_source") == WORKED_OUT_BALANCES:
        return False
    if _number(reading.get(field)) is not None:
        return True
    balances = reading.get("balances")
    return isinstance(balances, list) and any(
        isinstance(bucket, dict) and _number(bucket.get(bucket_field)) is not None for bucket in balances
    )


def _gap_of(result: dict[str, Any]) -> Decimal:
    """Return the balance difference of one account. A balance that cannot be computed is the largest gap."""
    if result.get("balance_valid"):
        # A difference inside the tolerance is no gap: it must not outrank the proof of another pass.
        return Decimal("0")
    if not result.get("balance_computable", True):
        return Decimal("Infinity")
    try:
        per_currency = result.get("per_currency") or []
        if per_currency:
            return sum((abs(Decimal(str(row.get("difference", "0") or "0"))) for row in per_currency), Decimal("0"))
        return abs(Decimal(str(result.get("difference", "0") or "0")))
    except ArithmeticError:
        return Decimal("Infinity")


def score_pass(readings: list[dict[str, Any]], findings: list[Finding]) -> PassScore:
    """Return the score of one pass from its account readings and its findings."""
    gap = Decimal("0")
    evaluable = False
    for reading in readings:
        result = _balance_result(reading)
        if result is None:
            continue
        evaluable = True
        gap += _gap_of(result)

    def _proven_count(reading: dict[str, Any]) -> int:
        count = len(_rows_of(reading)) if _balance_holds(reading) else 0
        positions = _positions_of(reading)
        if positions and check_brokerage_positions(positions, reading, reading, total_pages=1, fallback_pages=(1,))[0]:
            count += len(positions)
        return count

    return PassScore(
        rows=sum(len(_rows_of(reading)) + len(_positions_of(reading)) for reading in readings),
        codes=frozenset(finding.code for finding in findings),
        finding_count=len(findings),
        evaluable=evaluable,
        gap=gap,
        opening_count=sum(_states_balance(reading, "opening_balance", "opening") for reading in readings),
        closing_count=sum(_states_balance(reading, "closing_balance", "closing") for reading in readings),
        proven_rows=sum(_proven_count(reading) for reading in readings),
        accounts_with_rows=sum(1 for reading in readings if _rows_of(reading) or _positions_of(reading)),
    )


def replaces(candidate: PassScore, kept: PassScore) -> bool:
    """Return True when a later pass replaces the kept pass."""
    if candidate.rows == 0 and kept.rows > 0:
        return False
    if candidate.unusable:
        return kept.unusable and candidate.rank < kept.rank
    if kept.unusable:
        return True
    smaller_gap = kept.balance_fails and candidate.evaluable and candidate.gap < kept.gap
    if not smaller_gap:
        if candidate.accounts_with_rows < kept.accounts_with_rows:
            return False
        if candidate.opening_count < kept.opening_count:
            return False
        if candidate.closing_count < kept.closing_count:
            return False
        more_proof = candidate.balance_proven and candidate.proven_rows > kept.proven_rows
        if candidate.rows < kept.rows and not more_proof:
            return False
    return candidate.rank < kept.rank
