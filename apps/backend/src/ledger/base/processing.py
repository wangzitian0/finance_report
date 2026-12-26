"""The Processing account (`code="1199"`) that money between two own accounts goes through."""

from __future__ import annotations

from dataclasses import dataclass

from src.ledger.base.vocabulary import AccountType

PROCESSING_ACCOUNT_CODE = "1199"
PROCESSING_ACCOUNT_NAME = "Processing"
PROCESSING_ACCOUNT_TYPE = AccountType.ASSET
PROCESSING_ACCOUNT_DESCRIPTION = "System-managed virtual account for tracking in-transit transfers"

#: Entries of the old path that the reports still read: the ones that no statement rows can work out again.
TRANSFER_SETTLEMENT_EVENT_TYPE = "transfer_settlement"
#: The same for a row of a card or a loan account: its money paid back a debt, or was borrowed.
DEBT_TRANSFER_SETTLEMENT_EVENT_TYPE = "debt_transfer_settlement"
#: A settlement that corrects what an account started with, so it is no movement of the period.
TRANSFER_OPENING_EVENT_TYPE = "transfer_in_opening_balance"
#: On the lines of an entry that took a repeated row back: the event type of the line that it takes back.
TAKEN_BACK_EVENT_TAG = "taken_back_event_type"


@dataclass(frozen=True)
class ProcessingAccount:
    """Fixed identity of the per-user Processing virtual account."""

    code: str = PROCESSING_ACCOUNT_CODE
    name: str = PROCESSING_ACCOUNT_NAME
    type: AccountType = PROCESSING_ACCOUNT_TYPE
    description: str = PROCESSING_ACCOUNT_DESCRIPTION
    is_system: bool = True
