"""Write-side domain services: recording manual valuations and market-data overrides.

Both dissolve ``ManualValuationSnapshot``/``MarketDataOverride`` into the
unified observation model as they're written (#1610 rulings 2 and 4 apply
symmetrically to the write path); reading them back out uniformly alongside
the crawler sources is ``SqlObservationRepository``'s job
(``extension/repository.py``).

Presentation classification (``liquidity_class``, notes, reminders) is an
asset-lifecycle/UI concern pricing does not own — callers supply it; pricing
only persists the observation fact and its versioning.

Both also publish ``PriceObserved`` through the platform outbox, in the same
``db`` session as the write (the ``counter.record_increment`` pattern): the
outbox row is enqueued, never dispatched, here — the caller's own commit is
what makes the event atomic with the state change, and the relay delivers it
post-commit.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import re
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.audit.money import to_money
from src.audit.money.currency import normalize_currency_code
from src.ledger import (
    Account,
    AccountType,
    BalancedPostingCommand,
    account_service,
    submit_balanced_posting_command,
)
from src.platform import OutboxEventBus, ValidationFailedError, require_base_currency
from src.pricing.base.events import ManualValuationRecorded, PriceObserved
from src.pricing.base.manual_valuation import (
    ManualValuationBasis,
    ManualValuationComponentType,
    ManualValuationLiquidityClass,
)
from src.pricing.base.observation import Authority, ObservationSource, PriceObservation, pricing_valuation_lineage_id
from src.pricing.base.subject import PriceableSubject
from src.pricing.extension.valuation_contribution import (
    emit_manual_valuation_decision,
)
from src.pricing.orm.manual_valuation import ManualValuationSnapshot
from src.pricing.orm.market_data_override import MarketDataOverride, PriceSource

#: The ``source_pkg`` tag every pricing event carries in the shared outbox.
SOURCE_PKG = "pricing"
_EVIDENCE_SHA256_RE = re.compile(r"\[evidence_sha256:([0-9a-f]{64})\]")


def extract_evidence_sha256(notes: str | None) -> str | None:
    """Parse an attached appraisal SHA-256 hex digest from manual valuation notes."""
    if not notes:
        return None
    match = _EVIDENCE_SHA256_RE.search(notes)
    return match.group(1) if match else None


def _attach_evidence_sha256(notes: str | None, evidence_sha256: str | None) -> tuple[str | None, str | None]:
    if evidence_sha256 is None:
        return notes, extract_evidence_sha256(notes)
    normalized = evidence_sha256.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", normalized):
        raise ValidationFailedError("evidence_sha256 must be a 64-character lowercase SHA-256 hex digest")
    tag = f"[evidence_sha256:{normalized}]"
    cleaned = (notes or "").strip()
    if tag in cleaned:
        return cleaned, normalized
    merged = f"{cleaned} {tag}".strip() if cleaned else tag
    return merged, normalized


async def _post_manual_valuation_delta(
    db: AsyncSession,
    *,
    user_id: UUID,
    snapshot: ManualValuationSnapshot,
    previous_value: Decimal,
    target_account_id: UUID,
    base_currency: str | None,
) -> None:
    delta = to_money(snapshot.value) - to_money(previous_value)
    if delta == Decimal("0.00"):
        return
    resolved_base = require_base_currency(base_currency or snapshot.currency)
    target = (
        await db.execute(
            select(Account)
            .where(Account.id == target_account_id, Account.user_id == user_id)
            .with_for_update(read=True, key_share=True)
        )
    ).scalar_one_or_none()
    if target is None or not target.is_active:
        raise ValidationFailedError("Valuation target account not found or inactive")
    if target.currency.upper() != snapshot.currency.upper():
        raise ValidationFailedError("Valuation target account currency must match snapshot currency")

    async def _find_reserve(session: AsyncSession) -> Account | None:
        return (
            await session.execute(
                select(Account)
                .where(
                    Account.user_id == user_id,
                    Account.name == "Valuation Adjustment Reserve",
                    Account.type == AccountType.EQUITY,
                    Account.currency == snapshot.currency,
                )
                .order_by(Account.created_at, Account.id)
                .limit(1)
            )
        ).scalar_one_or_none()

    reserve = await account_service.find_or_create_account(
        db,
        user_id=user_id,
        find=_find_reserve,
        build=lambda: Account(
            user_id=user_id,
            name="Valuation Adjustment Reserve",
            type=AccountType.EQUITY,
            currency=snapshot.currency,
            is_active=True,
        ),
    )

    fx_rate: Decimal | None = None
    if snapshot.currency.upper() != resolved_base:
        from src.pricing.extension.fx import get_exchange_rate

        fx_rate = await get_exchange_rate(
            db,
            from_currency=snapshot.currency,
            to_currency=resolved_base,
            rate_date=snapshot.as_of_date,
        )

    abs_delta = to_money(abs(delta))
    is_liability = snapshot.liquidity_class == ManualValuationLiquidityClass.LIABILITY
    if (delta > 0 and not is_liability) or (delta < 0 and is_liability):
        target_dir, reserve_dir = "DEBIT", "CREDIT"
    else:
        target_dir, reserve_dir = "CREDIT", "DEBIT"

    command = BalancedPostingCommand.from_mappings(
        entry_date=snapshot.as_of_date,
        memo=f"Manual valuation delta: {snapshot.source} ({snapshot.as_of_date.isoformat()})",
        lines_data=[
            {
                "account_id": target.id,
                "direction": target_dir,
                "amount": abs_delta,
                "currency": snapshot.currency,
                "fx_rate": fx_rate,
            },
            {
                "account_id": reserve.id,
                "direction": reserve_dir,
                "amount": abs_delta,
                "currency": snapshot.currency,
                "fx_rate": fx_rate,
            },
        ],
        base_currency=resolved_base,
        source_type=JournalEntrySourceType.SYSTEM,
        operation="manual_valuation_adjustment",
        source_id=snapshot.id,
        post_immediately=True,
    )
    await submit_balanced_posting_command(db, user_id=user_id, command=command)


async def record_manual_valuation(
    db: AsyncSession,
    user_id: UUID,
    *,
    component_type: ManualValuationComponentType,
    liquidity_class: ManualValuationLiquidityClass,
    as_of: date,
    value: Decimal,
    currency: str,
    source: str,
    valuation_basis: ManualValuationBasis | None = None,
    notes: str | None = None,
    recurrence_days: int | None = None,
    reminder_date: date | None = None,
    evidence_sha256: str | None = None,
    target_account_id: UUID | None = None,
    base_currency: str | None = None,
) -> PriceObservation:
    """Record a manual valuation as an append-only versioned fact (Axiom A).

    If a current version already exists for
    ``(user_id, component_type, source, as_of)``, this appends a new version
    and supersedes the prior one instead of overwriting it. The ordered
    three-flush hand-off keeps the self-referencing FK and partial unique
    index valid at every statement boundary (never two current heads at once).
    """
    normalized_currency = normalize_currency_code(currency)
    merged_notes, normalized_sha256 = _attach_evidence_sha256(notes, evidence_sha256)
    head = (
        await db.execute(
            select(ManualValuationSnapshot)
            .where(ManualValuationSnapshot.user_id == user_id)
            .where(ManualValuationSnapshot.component_type == component_type)
            .where(ManualValuationSnapshot.source == source)
            .where(ManualValuationSnapshot.as_of_date == as_of)
            .where(ManualValuationSnapshot.superseded_by_id.is_(None))
            .with_for_update()
        )
    ).scalar_one_or_none()
    previous_value = to_money(head.value) if head is not None else Decimal("0.00")

    snapshot = ManualValuationSnapshot(
        id=uuid4(),
        user_id=user_id,
        component_type=component_type,
        liquidity_class=liquidity_class,
        as_of_date=as_of,
        value=to_money(value),
        currency=normalized_currency,
        source=source,
        valuation_basis=valuation_basis,
        notes=merged_notes,
        recurrence_days=recurrence_days,
        reminder_date=reminder_date,
        version=(head.version + 1) if head is not None else 1,
        # Park under the prior head so there is never a moment with two
        # current heads for the same key (checked per statement).
        superseded_by_id=head.id if head is not None else None,
    )
    db.add(snapshot)
    await db.flush()
    if head is not None:
        head.superseded_by_id = snapshot.id
        await db.flush()
        snapshot.superseded_by_id = None
        await db.flush()
    await db.refresh(snapshot)

    subject = PriceableSubject.component(component_type)
    bus = OutboxEventBus(db, source_pkg=SOURCE_PKG)
    bus.publish(
        PriceObserved.create(
            observation_id=snapshot.id,
            subject=subject,
            as_of=snapshot.as_of_date,
            source=ObservationSource.MANUAL,
            value=snapshot.value,
            currency=snapshot.currency,
            user_id=user_id,
            occurred_at=snapshot.created_at,
        )
    )
    bus.publish(
        ManualValuationRecorded.create(
            snapshot_id=snapshot.id,
            user_id=user_id,
            component_type=component_type.value if hasattr(component_type, "value") else str(component_type),
            liquidity_class=liquidity_class.value if hasattr(liquidity_class, "value") else str(liquidity_class),
            as_of=snapshot.as_of_date,
            value=snapshot.value,
            previous_value=previous_value,
            currency=snapshot.currency,
            source=source,
            evidence_sha256=normalized_sha256,
            occurred_at=snapshot.created_at,
        )
    )

    if target_account_id is not None:
        await _post_manual_valuation_delta(
            db,
            user_id=user_id,
            snapshot=snapshot,
            previous_value=previous_value,
            target_account_id=target_account_id,
            base_currency=base_currency,
        )

    observation = PriceObservation(
        id=snapshot.id,
        subject=subject,
        value=snapshot.value,
        as_of=snapshot.as_of_date,
        observed_at=snapshot.created_at,
        source=ObservationSource.MANUAL,
        authority=Authority.MANUAL,
        currency=snapshot.currency,
        lineage_id=pricing_valuation_lineage_id(
            subject=subject,
            source=source,
            as_of=snapshot.as_of_date,
        ),
    )
    await emit_manual_valuation_decision(db, user_id=user_id, observation=observation)
    return observation


async def record_override(
    db: AsyncSession,
    user_id: UUID,
    *,
    asset_identifier: str,
    as_of: date,
    price: Decimal,
    currency: str,
) -> PriceObservation:
    """Record a market-data override — a standalone high-authority observation.

    Per #1610 ruling 2, ``MarketDataOverride`` carries no version chain of
    its own (unlike ``ManualValuationSnapshot``): every override is simply a
    new row, and ``resolve()``'s ``(authority, as_of, observed_at)``
    tie-break already picks the most recently recorded override for a given
    ``as_of`` — "last write wins" falls out of ``resolve()``, not a second
    supersede mechanism.
    """
    normalized_currency = normalize_currency_code(currency)
    override = MarketDataOverride(
        user_id=user_id,
        asset_identifier=asset_identifier,
        price_date=as_of,
        price=to_money(price),
        currency=normalized_currency,
        source=PriceSource.MANUAL,
    )
    db.add(override)
    await db.flush()
    await db.refresh(override)

    subject = PriceableSubject.security(asset_identifier)
    bus = OutboxEventBus(db, source_pkg=SOURCE_PKG)
    bus.publish(
        PriceObserved.create(
            observation_id=override.id,
            subject=subject,
            as_of=override.price_date,
            source=ObservationSource.OVERRIDE,
            value=override.price,
            currency=override.currency,
            user_id=user_id,
            occurred_at=override.created_at,
        )
    )

    observation = PriceObservation(
        id=override.id,
        subject=subject,
        value=override.price,
        as_of=override.price_date,
        observed_at=override.created_at,
        source=ObservationSource.OVERRIDE,
        authority=Authority.OVERRIDE,
        currency=override.currency,
        lineage_id=pricing_valuation_lineage_id(
            subject=subject,
            source="override",
            as_of=override.price_date,
        ),
    )
    await emit_manual_valuation_decision(db, user_id=user_id, observation=observation)
    return observation
