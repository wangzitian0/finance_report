"""Pure command value for reviewed statement-envelope confirmation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from src.audit import canonical_json_digest
from src.extraction.base.result import StatementEvidenceType, StatementExtractionResult, StatementSourceType
from src.extraction.base.validation import HIGH_CONFIDENCE_AUTO_APPROVE_THRESHOLD

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MONEY_QUANTUM = Decimal("0.01")
_ENVELOPE_REVIEWABLE_FACTS = frozenset(
    {"institution", "statement_currency", "transaction_currency", "period", "balances"}
)
_POSITION_SNAPSHOT_REVIEWABLE_FACTS = frozenset({"institution", "period"})
_INSTITUTION_MAX_LENGTH = 100


def supports_reviewed_statement_envelope(
    result: StatementExtractionResult,
    *,
    promoted_authoritative: bool | None = None,
) -> bool:
    """Whether typed human confirmation can resolve this source's review state."""
    if result.evidence_type is StatementEvidenceType.POSITION_SNAPSHOT:
        if result.missing_required_facts:
            return set(result.missing_required_facts) <= _POSITION_SNAPSHOT_REVIEWABLE_FACTS
        requires_promotion_review = (
            not promoted_authoritative
            if promoted_authoritative is not None
            else result.confidence * 100 < HIGH_CONFIDENCE_AUTO_APPROVE_THRESHOLD
        )
        return bool(result.positions) and requires_promotion_review
    if result.evidence_type is not StatementEvidenceType.TRANSACTION_LEDGER:
        return False
    explicit_txn_currencies = {txn.currency for txn in result.transactions if txn.currency is not None}
    if len(explicit_txn_currencies) > 1 or len(result.balances) > 1:
        return False
    declared_currency = result.statement_currency or (
        result.balances[0].currency if len(result.balances) == 1 else None
    )
    if declared_currency is not None and any(c != declared_currency for c in explicit_txn_currencies):
        return False
    if result.missing_required_facts:
        return set(result.missing_required_facts) <= _ENVELOPE_REVIEWABLE_FACTS
    requires_promotion_review = (
        not promoted_authoritative
        if promoted_authoritative is not None
        else result.confidence * 100 < HIGH_CONFIDENCE_AUTO_APPROVE_THRESHOLD
    )
    return (
        result.source_type is StatementSourceType.BANK
        and result.balance_validated is True
        and len(result.balances) == 1
        and requires_promotion_review
    )


@dataclass(frozen=True, slots=True)
class ReviewedStatementEnvelopeCommand:
    """One complete reviewer assertion over an exact raw result identity."""

    source_result_digest: str
    account_id: UUID
    currency: str
    period_start: date
    period_end: date
    opening_balance: Decimal
    closing_balance: Decimal
    rationale: str
    # The reviewer states the institution when the source states none (#3167).
    institution: str | None = None

    def __post_init__(self) -> None:
        if not _SHA256.fullmatch(self.source_result_digest):
            raise ValueError("source_result_digest must be a lowercase sha256")
        if not isinstance(self.account_id, UUID):
            raise TypeError("account_id must be a UUID")
        normalized_currency = self.currency.strip().upper()
        if len(normalized_currency) != 3 or not normalized_currency.isalpha():
            raise ValueError("currency must be an ISO three-letter code")
        object.__setattr__(self, "currency", normalized_currency)
        if not isinstance(self.period_start, date) or not isinstance(self.period_end, date):
            raise TypeError("period bounds must be dates")
        if self.period_start > self.period_end:
            raise ValueError("period_start must not be after period_end")
        for name in ("opening_balance", "closing_balance"):
            value = getattr(self, name)
            if not isinstance(value, Decimal) or not value.is_finite():
                raise TypeError(f"{name} must be a finite Decimal")
            if value.quantize(_MONEY_QUANTUM) != value:
                raise ValueError(f"{name} must have at most two decimal places")
        rationale = self.rationale.strip()
        if not rationale:
            raise ValueError("rationale is required")
        if len(rationale) > 2000:
            raise ValueError("rationale exceeds 2000 characters")
        object.__setattr__(self, "rationale", rationale)
        if self.institution is not None:
            institution = self.institution.strip()
            if not institution:
                raise ValueError("institution must not be blank")
            if len(institution) > _INSTITUTION_MAX_LENGTH:
                raise ValueError(f"institution exceeds {_INSTITUTION_MAX_LENGTH} characters")
            object.__setattr__(self, "institution", institution)

    @property
    def digest(self) -> str:
        payload = {
            "source_result_digest": self.source_result_digest,
            "account_id": str(self.account_id),
            "currency": self.currency,
            "period_start": self.period_start.isoformat(),
            "period_end": self.period_end.isoformat(),
            "opening_balance": str(self.opening_balance),
            "closing_balance": str(self.closing_balance),
            "rationale": self.rationale,
        }
        # A command without an institution keeps the digest of the envelopes stored before #3167.
        if self.institution is not None:
            payload["institution"] = self.institution
        return canonical_json_digest(payload, default=str)
