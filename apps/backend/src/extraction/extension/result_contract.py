"""Adapter from provider payloads into the extraction package result contract."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from src.audit import canonical_json_digest
from src.audit.money.currency import normalize_currency_code
from src.extraction.base.caliber_reconciler import CaliberObservation
from src.extraction.base.normalization_engine import sanitize_account_last4
from src.extraction.base.result import (
    ExtractedPositionFact,
    ExtractedTransactionFact,
    ExtractionCaliber,
    ExtractionMethod,
    SourceProvenance,
    StatementBalanceFact,
    StatementEvidenceType,
    StatementExtractionResult,
    StatementSourceType,
)
from src.extraction.base.types import DocumentSource, ExtractedTransactionRow
from src.extraction.base.validation import normalize_amount_direction
from src.extraction.extension._base import _tolerant_parse_date
from src.extraction.extension.brokerage_positions import BrokeragePositionSnapshot
from src.extraction.orm.statement_summary import StatementSummary


def _position_id(position: BrokeragePositionSnapshot) -> str:
    payload = {
        "date": position.snapshot_date.isoformat() if position.snapshot_date is not None else None,
        "symbol": position.asset_identifier,
        "broker": position.broker,
        "currency": position.currency,
        "quantity": str(position.quantity),
        "market_value": str(position.market_value),
        **({"cost_basis": str(position.cost_basis)} if position.cost_basis is not None else {}),
        **({"unit_cost": str(position.unit_cost)} if position.unit_cost is not None else {}),
    }
    return canonical_json_digest(payload)


def _period(
    statement: StatementSummary,
    positions: list[BrokeragePositionSnapshot],
) -> tuple[date | None, date | None]:
    if statement.period_start is not None and statement.period_end is not None:
        return statement.period_start, statement.period_end
    snapshot_dates = {position.snapshot_date for position in positions if position.snapshot_date is not None}
    if len(snapshot_dates) == 1:
        snapshot_date = next(iter(snapshot_dates))
        return snapshot_date, snapshot_date
    return None, None


def _has_non_empty_list(mapping: dict, keys: tuple[str, ...]) -> bool:
    return any(isinstance(mapping.get(key), list) and len(mapping.get(key) or ()) > 0 for key in keys)


def statement_evidence_type(
    *,
    is_brokerage: bool,
    provider_payload: dict,
    positions: list[BrokeragePositionSnapshot],
) -> StatementEvidenceType:
    """Classify the source shape once, after the brokerage payload is normalized."""
    if not is_brokerage:
        return StatementEvidenceType.TRANSACTION_LEDGER
    statement = provider_payload.get("statement")
    position_keys = ("positions", "holdings", "securities")
    has_declared_positions = _has_non_empty_list(provider_payload, position_keys)
    has_declared_transactions = _has_non_empty_list(provider_payload, ("transactions",))
    if isinstance(statement, dict):
        has_declared_positions = has_declared_positions or _has_non_empty_list(statement, position_keys)
        has_declared_transactions = has_declared_transactions or _has_non_empty_list(statement, ("transactions",))
    if positions or has_declared_positions:
        return StatementEvidenceType.POSITION_SNAPSHOT
    if has_declared_transactions:
        return StatementEvidenceType.TRANSACTION_LEDGER
    declared_position_key = any(key in provider_payload for key in position_keys) or (
        isinstance(statement, dict) and any(key in statement for key in position_keys)
    )
    return (
        StatementEvidenceType.POSITION_SNAPSHOT if declared_position_key else StatementEvidenceType.TRANSACTION_LEDGER
    )


def _balances(statement: StatementSummary) -> tuple[StatementBalanceFact, ...]:
    if statement.currency_balances:
        return tuple(
            StatementBalanceFact(
                currency=item["currency"],
                opening=Decimal(str(item["opening"])),
                closing=Decimal(str(item["closing"])),
            )
            for item in statement.currency_balances
        )
    if not statement.currency or statement.opening_balance is None or statement.closing_balance is None:
        return ()
    return (
        StatementBalanceFact(
            currency=statement.currency,
            opening=statement.opening_balance,
            closing=statement.closing_balance,
        ),
    )


def build_statement_extraction_result(
    *,
    source: DocumentSource,
    file_type: str,
    statement: StatementSummary,
    transactions: list[ExtractedTransactionRow],
    provider_payload: dict,
    model: str,
    provider: str,
    method: ExtractionMethod,
    is_brokerage: bool,
    evidence_type: StatementEvidenceType,
    positions: list[BrokeragePositionSnapshot],
) -> StatementExtractionResult:
    """Close every provider path over one strict, digest-addressed result."""
    period_start, period_end = _period(statement, positions)
    validation_reason = (statement.validation_error or "").strip()
    raw_warnings = provider_payload.get("warnings")
    warnings = tuple(str(value) for value in raw_warnings) if isinstance(raw_warnings, list) else ()
    return StatementExtractionResult.create(
        producer_version=f"extractor:{model}",
        source_content_digest=source.content_hash,
        source_type=StatementSourceType.BROKERAGE if is_brokerage else StatementSourceType.BANK,
        evidence_type=evidence_type,
        institution=statement.institution,
        account_last4=statement.account_last4,
        period_start=period_start,
        period_end=period_end,
        balances=_balances(statement),
        transactions=tuple(
            ExtractedTransactionFact(
                fact_id=row.dedup_hash,
                transaction_date=row.txn_date,
                description=row.description,
                amount=row.amount,
                direction=row.direction,
                currency=None if row.currency_unresolved else row.currency,
                balance_after=row.balance_after,
                confidence=None,
            )
            for row in transactions
        ),
        positions=tuple(
            ExtractedPositionFact(
                fact_id=_position_id(position),
                symbol=position.asset_identifier,
                quantity=position.quantity,
                market_value=position.market_value,
                currency=position.currency,
                confidence=None,
                asset_type=position.asset_type.value if position.asset_type else None,
                sector=position.sector,
                geography=position.geography,
                cost_basis=position.cost_basis,
                unit_cost=position.unit_cost,
            )
            for position in positions
        ),
        confidence=Decimal(statement.confidence_score or 0) / Decimal("100"),
        balance_validated=statement.balance_validated,
        warnings=warnings,
        review_reasons=(validation_reason,) if validation_reason else (),
        provenance=SourceProvenance(
            intake_mode=file_type,
            method=method,
            provider=provider,
            model=model,
        ),
        statement_currency=statement.currency,
        caliber=ExtractionCaliber.RECONCILED,
        page_numbers=(),
    )


def _caliber_balances(payload: dict, fallback_currency: str | None) -> tuple[StatementBalanceFact, ...]:
    raw_balances = payload.get("balances")
    facts: dict[str, StatementBalanceFact] = {}
    if isinstance(raw_balances, list):
        for item in raw_balances:
            if not isinstance(item, dict):
                continue
            ccy = normalize_currency_code(item.get("currency"))
            if not ccy or item.get("opening") is None or item.get("closing") is None:
                continue
            try:
                facts[ccy] = StatementBalanceFact(
                    currency=ccy,
                    opening=Decimal(str(item["opening"])),
                    closing=Decimal(str(item["closing"])),
                )
            except (ArithmeticError, ValueError, TypeError):
                continue
    if facts:
        return tuple(facts.values())
    ccy = normalize_currency_code(payload.get("currency")) or fallback_currency
    if not ccy or payload.get("opening_balance") is None or payload.get("closing_balance") is None:
        return ()
    try:
        return (
            StatementBalanceFact(
                currency=ccy,
                opening=Decimal(str(payload["opening_balance"])),
                closing=Decimal(str(payload["closing_balance"])),
            ),
        )
    except (ArithmeticError, ValueError, TypeError):
        return ()


def _caliber_transactions(
    observation: CaliberObservation,
    fallback_currency: str | None,
) -> tuple[ExtractedTransactionFact, ...]:
    raw = observation.payload.get("transactions")
    if not isinstance(raw, list):
        return ()
    items: list[ExtractedTransactionFact] = []
    for idx, row in enumerate(raw):
        if not isinstance(row, dict):
            continue
        desc = str(row.get("description") or "").strip()
        if not desc:
            continue
        txn_date = _tolerant_parse_date(row.get("date"))
        if txn_date is None:
            continue
        try:
            raw_amt = Decimal(str(row.get("amount")))
        except (ArithmeticError, ValueError, TypeError):
            continue
        norm_amt, direction = normalize_amount_direction(raw_amt, row.get("direction"))
        if norm_amt <= 0:
            continue
        bal_after: Decimal | None = None
        if row.get("balance_after") is not None:
            try:
                bal_after = Decimal(str(row.get("balance_after")))
            except (ArithmeticError, ValueError, TypeError):
                bal_after = None
        ccy = normalize_currency_code(row.get("currency")) or fallback_currency
        fact_digest = canonical_json_digest(
            {
                "caliber": observation.caliber.value,
                "idx": idx,
                "date": txn_date.isoformat(),
                "description": desc,
                "amount": str(norm_amt),
                "direction": direction,
                "balance_after": str(bal_after) if bal_after is not None else None,
            }
        )
        items.append(
            ExtractedTransactionFact(
                fact_id=fact_digest,
                transaction_date=txn_date,
                description=desc,
                amount=norm_amt,
                direction=direction,
                currency=ccy,
                balance_after=bal_after,
                confidence=None,
            )
        )
    return tuple(items)


def build_caliber_observation_result(
    *,
    source: DocumentSource,
    file_type: str,
    observation: CaliberObservation,
    statement: StatementSummary,
    model: str,
    provider: str,
    method: ExtractionMethod,
    is_brokerage: bool,
    evidence_type: StatementEvidenceType,
    positions: list[BrokeragePositionSnapshot] = (),
) -> StatementExtractionResult:
    """Build a typed, digest-addressed StatementExtractionResult for a single raw caliber."""
    payload = observation.payload
    raw_inst = str(payload.get("institution") or "").strip() or statement.institution
    raw_last4 = sanitize_account_last4(payload.get("account_last4")) or statement.account_last4
    statement_ccy = normalize_currency_code(payload.get("currency")) or statement.currency
    p_start = _tolerant_parse_date(payload.get("period_start"))
    p_end = _tolerant_parse_date(payload.get("period_end"))
    if (p_start is None) != (p_end is None) or (p_start is not None and p_end is not None and p_start > p_end):
        p_start, p_end = statement.period_start, statement.period_end
    if (p_start is None) != (p_end is None) or (p_start is not None and p_end is not None and p_start > p_end):
        p_start = p_end = None

    warnings: list[str] = []
    if observation.caliber is ExtractionCaliber.PAGE_CHECKPOINTS:
        checkpoints = payload.get("page_checkpoints") or []
        warnings.append(f"page_checkpoints:{canonical_json_digest(checkpoints)}")

    obs_positions: tuple[ExtractedPositionFact, ...] = ()
    if observation.caliber in (ExtractionCaliber.LINE_ITEMS, ExtractionCaliber.TARGETED_PAGE) and positions:
        obs_positions = tuple(
            ExtractedPositionFact(
                fact_id=_position_id(position),
                symbol=position.asset_identifier,
                quantity=position.quantity,
                market_value=position.market_value,
                currency=position.currency,
                confidence=None,
                asset_type=position.asset_type.value if position.asset_type else None,
                sector=position.sector,
                geography=position.geography,
                cost_basis=position.cost_basis,
                unit_cost=position.unit_cost,
            )
            for position in positions
        )

    return StatementExtractionResult.create(
        producer_version=f"extractor:{model}:{observation.caliber.value}",
        source_content_digest=source.content_hash,
        source_type=StatementSourceType.BROKERAGE if is_brokerage else StatementSourceType.BANK,
        evidence_type=evidence_type,
        institution=raw_inst,
        account_last4=raw_last4,
        period_start=p_start,
        period_end=p_end,
        balances=_caliber_balances(payload, statement_ccy),
        transactions=_caliber_transactions(observation, statement_ccy),
        positions=obs_positions,
        confidence=Decimal(statement.confidence_score or 0) / Decimal("100"),
        balance_validated=statement.balance_validated,
        warnings=tuple(warnings),
        review_reasons=(),
        provenance=SourceProvenance(
            intake_mode=file_type,
            method=method,
            provider=provider,
            model=model,
        ),
        statement_currency=statement_ccy,
        caliber=observation.caliber,
        page_numbers=observation.page_numbers,
    )
