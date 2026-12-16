"""Identity request-context binding for structured logging (identity-owned; see #1428).

``bind_authenticated_user_context`` binds the authenticated user id into the
logging context so downstream log lines are attributed to the user. This was
the identity-owned remainder of the former ``src/observability_events.py``, moved
into the package's single home (the module is deleted with zero residue). The
shared structured-logging/redaction helpers live in the ``observability`` package.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

from infra2_sdk.telemetry import bind_log_context


@contextmanager
def bind_authenticated_user_context(user_id: UUID | str) -> Iterator[dict[str, Any]]:
    """Bind the authenticated user id into the scoped SDK log context."""
    with bind_log_context(user_id=str(user_id)) as ctx:
        yield ctx
