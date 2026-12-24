"""What the system books when nothing says where a row's money came from or went to.

A row can be posted before anything names the other side: the default-category fill books it on General Income or
General Expense, and a named transfer waits in Processing. An entry whose other side is one of these, chosen by the
system, is a stand-in. When the other account's own row later says where the money went, the stand-in gives way to it.
A booking that a person chose never does.
"""

from __future__ import annotations

from uuid import UUID

from src.audit import canonical_json_digest
from src.extraction import EconomicIntent, TransactionDirection
from src.ledger import PROCESSING_ACCOUNT_CODE, AccountLike
from src.reconciliation.base.reviewed_disposition import ReviewedDispositionCommand

#: The category of a row that the model could not place.
UNCLASSIFIED = "UNCLASSIFIED"
_FALLBACK_NAMES = ("general expense", "general income")
_FALLBACK_CODES = frozenset({"GENERAL-EXPENSE", "GENERAL-INCOME", "UNCLASSIFIED"})


def is_fallback_account(account: AccountLike | None) -> bool:
    """Say whether ``account`` takes rows that no one has placed."""
    if account is None:
        return False
    normalized = account.name.strip().casefold()
    return (
        any(normalized == name or normalized.startswith(f"{name} (") for name in _FALLBACK_NAMES)
        or account.code in _FALLBACK_CODES
    )


def is_transit_account(account: AccountLike | None) -> bool:
    """Say whether ``account`` is Processing, where money waits for its other side."""
    return account is not None and account.is_system and account.code == PROCESSING_ACCOUNT_CODE


def is_stand_in_account(account: AccountLike | None) -> bool:
    """Say whether money booked against ``account`` still waits for its real other side."""
    return is_fallback_account(account) or is_transit_account(account)


def default_fill_terms(direction: str) -> tuple[EconomicIntent, str, str]:
    """The intent, category and rationale of a row that the default-category fill places by itself."""
    if direction == TransactionDirection.OUT:
        return EconomicIntent.EXPENSE, "General Expense", "Auto-filled default expense"
    return EconomicIntent.INCOME, "General Income", "Auto-filled default income"


def accepted_suggestion_rationale(category: str, confidence: int) -> str:
    """The rationale of a row that the default-category fill booked as its suggestion says."""
    return f"Accepted AI suggestion {category} (score {confidence})"


def command_digest(command: ReviewedDispositionCommand) -> str:
    """The identity of what a single-account disposition command says."""
    return canonical_json_digest(
        {
            "schema_version": "1",
            "intent": command.intent.value,
            "counter_account_id": str(command.counter_account_id),
            "category": command.category.strip() if command.category else None,
            "rationale": command.rationale.strip(),
        }
    )


def disposition_execution_id(txn_id: UUID, command: ReviewedDispositionCommand) -> str:
    """The execution that the decision record of that command for the row names."""
    return f"reviewed-disposition:{txn_id}:{command_digest(command)}"


def is_default_fill(execution_id: str, *, txn_id: UUID, direction: str, counter_account_id: UUID) -> bool:
    """Say whether the decision record ``execution_id`` is the default-category fill's own choice for the row.

    The fill records its choice in the same form as a person's reviewed disposition. It is told apart by what it
    chose, on the account that the entry moved: the default terms for the row's direction, or the general account
    that the classification gave a row it could not place.
    """
    intent, category, rationale = default_fill_terms(direction)
    unplaced = (UNCLASSIFIED, accepted_suggestion_rationale(UNCLASSIFIED, 0))
    return any(
        execution_id
        == disposition_execution_id(
            txn_id,
            ReviewedDispositionCommand(
                intent=intent, counter_account_id=counter_account_id, category=name, rationale=reason
            ),
        )
        for name, reason in ((category, rationale), unplaced)
    )


__all__ = [
    "UNCLASSIFIED",
    "accepted_suggestion_rationale",
    "command_digest",
    "default_fill_terms",
    "disposition_execution_id",
    "is_default_fill",
    "is_fallback_account",
    "is_stand_in_account",
    "is_transit_account",
]
