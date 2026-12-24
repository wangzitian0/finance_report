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


def _row(
    account: UUID,
    on: date,
    amount: str,
    *,
    leg: bool = True,
    named: bool = False,
    guess: bool = False,
    currency: str = "USD",
):
    return MovedMoney(uuid4(), account, on, Decimal(amount), currency, leg, abs(Decimal(amount)), named, guess)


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


def test_a_guess_does_not_take_the_other_side_of_a_sure_transfer():
    bank, savings, wallet = uuid4(), uuid4(), uuid4()
    sent = _row(bank, date(2026, 5, 5), "-500.00")
    received = _row(savings, date(2026, 5, 7), "500.00")
    deposit = _row(wallet, date(2026, 5, 5), "500.00", guess=True)

    assert _answers([sent, received, deposit], dict.fromkeys((bank, savings, wallet), MAY)) == {
        deposit.entry_id: (TransferOutcome.LEFT_THE_BOOKS, deposit.on, None)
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

    guess = _row(card, date(2026, 9, 16), "60.00", guess=True)
    assert _answers([guess], periods) == {guess.entry_id: (TransferOutcome.LEFT_THE_BOOKS, guess.on, None)}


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


def test_a_payment_that_names_the_card_waits_in_transit_until_the_card_lists_it():
    """So the card owes what its own statement says on every day. The refund has the same amount, and came first."""
    bank, card = uuid4(), uuid4()
    paid = replace(_row(bank, date(2026, 5, 14), "-185.00", leg=False), other_account_id=card)
    refund = _row(card, date(2026, 5, 12), "185.00", leg=False)
    listed = _row(card, date(2026, 5, 16), "185.00", leg=False)

    assert _answers([refund, paid, listed], {bank: MAY, card: MAY}) == {
        paid.entry_id: (TransferOutcome.OWN_TRANSFER, paid.on, listed.entry_id),
        listed.entry_id: (TransferOutcome.OWN_TRANSFER, listed.on, paid.entry_id),
    }
    leg = replace(listed, is_leg=True)
    assert _answers([paid, leg], {bank: MAY, card: MAY}) == {
        paid.entry_id: (TransferOutcome.OWN_TRANSFER, paid.on, leg.entry_id)
    }


def test_two_entries_that_name_each_other_are_one_movement():
    bank, card, other_card = uuid4(), uuid4(), uuid4()
    paid = replace(_row(bank, date(2026, 5, 14), "-185.00", leg=False), other_account_id=card)
    listed = replace(_row(card, date(2026, 5, 15), "185.00", leg=False), other_account_id=bank)
    elsewhere = replace(_row(other_card, date(2026, 5, 14), "185.00", leg=False), other_account_id=bank)

    assert _answers([paid, listed, elsewhere], {bank: MAY, card: MAY, other_card: MAY}).keys() == {
        paid.entry_id,
        listed.entry_id,
    }


@pytest.mark.parametrize(("day", "meets"), [(11, True), (10, False)], ids=["over a weekend", "long before"])
def test_a_card_may_show_the_payment_before_the_bank_does(day, meets):
    bank, card = uuid4(), uuid4()
    paid = _row(bank, date(2026, 5, 14), "-185.00", leg=False)
    listed = _row(card, date(2026, 5, day), "185.00", leg=False)

    assert bool(_answers([paid, listed], {bank: MAY, card: MAY})) is meets


@pytest.mark.parametrize(
    ("other_account", "answer"),
    [
        ([(date(2026, 5, 1), date(2026, 5, 31))], (TransferOutcome.LEFT_THE_BOOKS, date(2026, 5, 2), None)),
        ([(date(2026, 8, 1), date(2026, 8, 31))], (TransferOutcome.LEFT_THE_BOOKS, date(2026, 5, 2), None)),
        ([(date(2026, 5, 9), date(2026, 5, 31))], (TransferOutcome.IN_OPENING_BALANCE, date(2026, 5, 9), None)),
        (
            [(date(2026, 3, 1), date(2026, 3, 31)), (date(2026, 7, 1), date(2026, 7, 31))],
            (TransferOutcome.IN_OPENING_BALANCE, date(2026, 7, 1), None),
        ),
        ([(date(2026, 3, 1), date(2026, 3, 31))], None),
    ],
    ids=["covers those days", "starts months later", "starts within the week", "has a gap there", "ended before"],
)
def test_where_a_wire_went_depends_on_what_the_other_account_shows(other_account, answer):
    bank, savings = uuid4(), uuid4()
    wire = _row(bank, date(2026, 5, 2), "-700.00")

    assert _answers([wire], {bank: MAY, savings: other_account}).get(wire.entry_id) == answer


def test_a_leg_that_someone_placed_leaves_transit_only_by_meeting_its_other_side():
    bank, savings = uuid4(), uuid4()
    loan = _row(bank, date(2026, 5, 2), "-700.00", named=True)

    for starts in (date(2026, 5, 1), date(2026, 5, 9), date(2026, 8, 1)):
        assert _answers([loan], {bank: MAY, savings: [(starts, date(2026, 8, 31))]}) == {}


def test_two_legs_of_an_exchange_wait_for_the_exchange_rate():
    bank, wise = uuid4(), uuid4()
    sent = _row(bank, date(2026, 5, 14), "-1000.00", currency="SGD")
    received = replace(_row(wise, date(2026, 5, 15), "740.00"), in_transit=Decimal("995.00"))
    unrelated = replace(received, in_transit=Decimal("900.00"))

    assert _answers([sent, received], {bank: MAY, wise: MAY}) == {}
    assert len(_answers([sent, unrelated], {bank: MAY, wise: MAY})) == 2


def test_rows_that_tie_are_decided_by_their_day_and_not_by_their_ids():
    """The same statements uploaded again get new ids, and must give the same months again."""
    bank, savings = uuid4(), uuid4()
    for _ in range(20):
        sent = _row(bank, date(2026, 5, 14), "-100.00", leg=False)
        before = _row(savings, date(2026, 5, 13), "100.00", leg=False)
        after = _row(savings, date(2026, 5, 15), "100.00", leg=False)
        assert after.entry_id in _answers([before, sent, after], {bank: MAY, savings: MAY})


def test_of_two_equal_legs_the_one_that_a_person_named_takes_the_receipt():
    bank, savings = uuid4(), uuid4()
    day = date(2026, 5, 14)
    for _ in range(20):
        named, guessed = _row(bank, day, "-100.00", named=True), _row(bank, day, "-100.00")
        received = _row(savings, day, "100.00")

        assert _answers([guessed, named, received], {bank: MAY, savings: MAY}) == {
            guessed.entry_id: (TransferOutcome.LEFT_THE_BOOKS, day, None)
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
