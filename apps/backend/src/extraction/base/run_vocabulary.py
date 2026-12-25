"""Vocabulary of a statement run: one attempt to extract, classify or look at one statement (#2994).

The definitions depend only on the standard library. The ORM maps them to PostgreSQL enums.
"""

from __future__ import annotations

from enum import StrEnum

ERROR_MESSAGE_MAX_LENGTH = 500


class RunKind(StrEnum):
    """What the run does."""

    EXTRACT = "extract"
    CLASSIFY = "classify"
    # Looks at the pictures in the file, after the books have it, within the token budget of the user.
    LOOK = "look"


class RunState(StrEnum):
    """Where the run is. A run only moves forward: requested, running, then one terminal state."""

    REQUESTED = "requested"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunActorKind(StrEnum):
    """Who asked for the run. The authenticated principal decides it, never the request body."""

    USER = "user"
    AI = "ai"
    SYSTEM = "system"


class RunTrigger(StrEnum):
    """Why the run exists."""

    UPLOAD = "upload"
    RERUN = "rerun"
    AUTO_CLASSIFY = "auto_classify"
    AUTO_RETRY = "auto_retry"
    BACKFILL = "backfill"


class ExtractionCaliber(StrEnum):
    """Independent observation caliber captured during statement extraction."""

    HEADER_SUMMARY = "header_summary"
    LINE_ITEMS = "line_items"
    PAGE_CHECKPOINTS = "page_checkpoints"
    TARGETED_PAGE = "targeted_page"
    RECONCILED = "reconciled"


ACTIVE_RUN_STATES: frozenset[RunState] = frozenset({RunState.REQUESTED, RunState.RUNNING})
