"""Typed reconciliation domain failures and review actions."""

from __future__ import annotations

from enum import StrEnum

from src.platform.base.errors import ConflictError, DomainError, ResourceNotFoundError


class ReconciliationError(DomainError):
    """Base class for expected reconciliation failures."""


class MatchNotFoundError(ResourceNotFoundError, ReconciliationError):
    """The requested reconciliation match is not visible to the caller."""


class AmountMismatchError(ReconciliationError):
    """A match cannot be accepted because its ledger amounts disagree."""


class EntryCreationError(ReconciliationError):
    """A match cannot be accepted because its journal entry cannot be created."""


class ReviewedDispositionError(ReconciliationError):
    """A reviewed source-posting command fails policy or posting validation."""


class EntryTakenBackError(ConflictError, ReconciliationError):
    """The entry counts for nothing: another statement lists its row too, and the books took it back."""


class ConsistencyCheckNotFoundError(ResourceNotFoundError, ReconciliationError):
    """The requested consistency check is not visible to the caller."""


class InvalidCheckActionError(ReconciliationError):
    """A consistency-check resolution action is unsupported."""


class UnresolvedConsistencyChecksError(ConflictError, ReconciliationError):
    """Batch approval is blocked while unresolved consistency checks remain."""


class SharedEntryCorrectionError(ConflictError, ReconciliationError):
    """One category cannot replace a journal entry that is split, or that records more than the corrected row."""


class AdjustmentValidationError(ReconciliationError):
    """A reconciliation rounding adjustment fails threshold or FX preconditions."""


class CheckResolutionAction(StrEnum):
    """Supported consistency-check resolution actions."""

    APPROVE = "approve"
    REJECT = "reject"
    FLAG = "flag"
