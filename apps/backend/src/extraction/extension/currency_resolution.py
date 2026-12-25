"""The currency of a row, at the ingest boundary.

A row takes the currency that the file or its account states. Where neither states one, the row is marked
``currency_unresolved`` and carries ``XXX``: it is never silently given a default.
"""

from __future__ import annotations


from dataclasses import dataclass


from src.audit.money import Currency, InvalidCurrencyError


from src.observability import get_logger


logger = get_logger(__name__)


__all__ = [
    "UNRESOLVED_PLACEHOLDER",
    "ResolvedCurrency",
    "resolve_ingest_currency",
]


@dataclass(frozen=True)
class ResolvedCurrency:
    """Outcome of resolving a transaction's currency at the ingest boundary.



    ``code`` is always a stored placeholder; when ``unresolved`` is True it is a

    fallback that MUST NOT be trusted.

    """

    code: str

    unresolved: bool


# Non-authoritative placeholder stored in the ``currency`` NOT NULL column while a

# row is flagged ``currency_unresolved``. It is never trusted. ``XXX`` is the ISO-4217

# code for "no currency" and is deliberately NOT in this project's active currency

# set, so ``Currency("XXX")`` raises — a placeholder can never masquerade as a

# real, resolved currency.

UNRESOLVED_PLACEHOLDER = "XXX"


def resolve_ingest_currency(
    *candidates: str | None,
) -> ResolvedCurrency:
    """Decide a transaction's currency from ingest-boundary candidates, in priority order.



    Returns the first candidate that is a valid ISO-4217 code (e.g. the parsed

    transaction currency, then the linked statement currency). When no candidate is

    a valid code, returns the ``XXX`` placeholder flagged ``unresolved`` instead of

    silently defaulting to the base currency.

    """

    for candidate in candidates:
        if candidate is None:
            continue

        try:
            return ResolvedCurrency(code=Currency.of(candidate).code, unresolved=False)

        except InvalidCurrencyError:
            continue

    return ResolvedCurrency(code=UNRESOLVED_PLACEHOLDER, unresolved=True)
