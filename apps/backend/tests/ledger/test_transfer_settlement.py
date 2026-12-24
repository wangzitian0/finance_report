"""Where the other side of a transfer is. The numbers are invented."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from itertools import permutations
from uuid import UUID, uuid4

import pytest

from src.ledger.base.transfer_settlement import MovedMoney, TransferOutcome, settle_transfers

pytestmark = pytest.mark.no_db

MAY = [(date(2026, 5, 1), date(2026, 5, 31))]


def _row(account: UUID, on: date, amount: str, *, leg: bool = True, named: bool = False, currency: str = "USD"):
    return MovedMoney(uuid4(), account, on, Decimal(amount), currency, leg, named)


def _answers(rows, periods):
    return {s.entry_id: (s.outcome, s.on, s.other_entry_id) for s in settle_transfers(rows, periods)}


def test_a_debit_and_a_credit_that_nobody_named_are_one_transfer_between_own_accounts():
    checking, payroll = uuid4(), uuid4()
    received = _row(payroll, date(2026, 5, 13), "80000.00", leg=False)
    sent = _row(checking, date(2026, 5, 14), "-80000.00", leg=False)
    deposit = _row(checking, date(2026, 5, 13), "1234.50", leg=False)

    assert _answers([received, sent, deposit], {checking: MAY, payroll: MAY}) == {
        received.entry_id: (TransferOutcome.OWN_TRANSFER, received.on, sent.entry_id),
        sent.entry_id: (TransferOutcome.OWN_TRANSFER, sent.on, received.entry_id),
    }


def test_a_wire_that_no_covered_account_received_left_the_books():
    checking, payroll = uuid4(), uuid4()
    wire = _row(payroll, date(2026, 5, 14), "-25000.00")

    assert _answers([wire], {checking: MAY, payroll: MAY}) == {
        wire.entry_id: (TransferOutcome.LEFT_THE_BOOKS, wire.on, None)
    }


def test_a_payment_that_left_the_bank_before_its_statement_is_in_the_opening_balance():
    bank, card, savings = uuid4(), uuid4(), uuid4()
    paid = _row(card, date(2026, 9, 16), "60.00")
    periods = {
        bank: [(date(2026, 9, 17), date(2026, 10, 16))],
        card: [(date(2026, 9, 16), date(2026, 10, 1))],
        savings: [(date(2026, 9, 1), date(2026, 9, 30))],
    }

    assert _answers([paid], periods) == {paid.entry_id: (TransferOutcome.IN_OPENING_BALANCE, date(2026, 9, 17), None)}


def test_money_from_an_account_whose_statement_has_ended_is_still_on_its_way():
    bank, savings = uuid4(), uuid4()
    received = _row(bank, date(2026, 10, 1), "900.00")
    periods = {
        bank: [(date(2026, 9, 17), date(2026, 10, 16))],
        savings: [(date(2026, 9, 1), date(2026, 9, 30))],
    }

    assert _answers([received], periods) == {}


def test_a_transfer_that_someone_named_never_becomes_spending():
    bank, savings = uuid4(), uuid4()
    sent = _row(bank, date(2026, 5, 14), "-500.00", named=True)

    assert _answers([sent], {bank: MAY, savings: MAY}) == {}


def test_a_transfer_waits_until_its_own_statement_is_in_the_books():
    bank, savings = uuid4(), uuid4()
    sent = _row(bank, date(2026, 5, 14), "-500.00")

    assert _answers([sent], {savings: MAY}) == {}


@pytest.mark.parametrize(
    "received",
    [
        {"amount": "500.01"},
        {"on": date(2026, 5, 22)},
        {"currency": "SGD"},
        {"account": "the same account"},
    ],
    ids=["another amount", "eight days later", "another currency", "the same account"],
)
def test_rows_that_are_not_one_movement_do_not_meet(received):
    bank, savings = uuid4(), uuid4()
    sent = _row(bank, date(2026, 5, 14), "-500.00", leg=False)
    other = _row(
        bank if "account" in received else savings,
        received.get("on", date(2026, 5, 15)),
        received.get("amount", "500.00"),
        leg=False,
        currency=received.get("currency", "USD"),
    )

    assert _answers([sent, other], {bank: MAY, savings: MAY}) == {}


def test_a_row_named_as_a_transfer_is_taken_before_one_that_nobody_named():
    bank, savings = uuid4(), uuid4()
    cheque = _row(bank, date(2026, 5, 14), "-500.00", leg=False)
    transfer = _row(bank, date(2026, 5, 12), "-500.00")
    received = _row(savings, date(2026, 5, 14), "500.00")

    assert _answers([cheque, transfer, received], {bank: MAY, savings: MAY}) == {}


@pytest.mark.parametrize("leg", [True, False], ids=["a leg", "a row that nobody named"])
def test_a_payment_that_names_the_card_is_booked_once(leg):
    """The refund has the same amount, and came first. The payment is the closer one."""
    bank, card = uuid4(), uuid4()
    paid = replace(_row(bank, date(2026, 5, 14), "-185.00", leg=False), other_account_id=card)
    refund = _row(card, date(2026, 5, 10), "185.00", leg=False)
    listed = _row(card, date(2026, 5, 15), "185.00", leg=leg)

    assert _answers([refund, paid, listed], {bank: MAY, card: MAY}) == {
        listed.entry_id: (TransferOutcome.BOOKED_TWICE, listed.on, paid.entry_id)
    }


def test_two_entries_that_name_each_other_are_one_movement():
    bank, card, other_card = uuid4(), uuid4(), uuid4()
    paid = replace(_row(bank, date(2026, 5, 14), "-185.00", leg=False), other_account_id=card)
    listed = replace(_row(card, date(2026, 5, 15), "185.00", leg=False), other_account_id=bank)
    elsewhere = replace(_row(other_card, date(2026, 5, 14), "185.00", leg=False), other_account_id=bank)

    assert _answers([paid, listed, elsewhere], {bank: MAY, card: MAY, other_card: MAY}) == {
        listed.entry_id: (TransferOutcome.BOOKED_TWICE, listed.on, paid.entry_id)
    }


def test_the_order_of_the_rows_changes_nothing():
    bank, savings, card = uuid4(), uuid4(), uuid4()
    rows = [
        _row(bank, date(2026, 5, 10), "-100.00"),
        _row(bank, date(2026, 5, 12), "-100.00", leg=False),
        _row(savings, date(2026, 5, 11), "100.00", leg=False),
        _row(card, date(2026, 5, 13), "100.00"),
        _row(bank, date(2026, 5, 20), "-70.00"),
    ]
    periods = {bank: MAY, savings: MAY, card: MAY}
    expected = _answers(rows, periods)

    assert len(expected) == 3
    assert all(_answers(order, periods) == expected for order in permutations(rows))
