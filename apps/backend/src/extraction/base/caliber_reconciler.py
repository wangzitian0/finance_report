"""Pure deterministic V1 verifier reconciling multi-caliber extraction observations (#3302)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from src.audit.base.promotion import STATEMENT_BALANCE_TOLERANCE
from src.extraction.base.brokerage_cash import is_total_of_holdings
from src.extraction.base.run_vocabulary import ExtractionCaliber
from src.extraction.base.validation import (
    _safe_parse_decimal,
    analyze_statement_balance_payload,
    balance_gap_suspect_rows,
    balance_is_evaluable,
    bank_currency_balances,
    detect_balance_chain_break,
    evaluate_statement_balance,
    normalize_amount_direction,
)


@dataclass(frozen=True, slots=True)
class PageCheckpointFact:
    """Printed carry-forward checkpoint observed on a single statement page."""

    page_number: int
    opening_balance: Decimal | None = None
    carried_forward_balance: Decimal | None = None
    row_count: int | None = None

    def __post_init__(self) -> None:
        if isinstance(self.page_number, bool) or not isinstance(self.page_number, int) or self.page_number < 1:
            raise ValueError("page_number must be a 1-based positive integer")


@dataclass(frozen=True, slots=True)
class CaliberObservation:
    """One independent caliber output with page provenance."""

    caliber: ExtractionCaliber
    payload: dict[str, Any]
    page_numbers: tuple[int, ...] = ()
    row_page_numbers: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class DiscrepancyTarget:
    """Pinpointed page set requiring high-DPI re-extraction or human review."""

    page_numbers: tuple[int, ...]
    reason: str
    expected_delta: Decimal | None = None


@dataclass(frozen=True, slots=True)
class CaliberReconciliationVerdict:
    """Deterministic V1 reconciliation outcome across all captured calibers."""

    agreed: bool
    calibers_checked: tuple[ExtractionCaliber, ...]
    header_closing_match: bool | None
    header_vs_rows_meta_match: bool | None
    checkpoint_breaks: tuple[DiscrepancyTarget, ...]
    chain_break_index: int | None
    discrepancy_pages: tuple[int, ...]
    review_reasons: tuple[str, ...]

    @property
    def should_retry_full_extraction(self) -> bool:
        """True only when mathematical evidence contradicts extracted data, never on missing printed totals."""
        return bool(
            self.header_closing_match is False
            or self.header_vs_rows_meta_match is False
            or self.chain_break_index is not None
        )

    def to_metadata_dict(self) -> dict[str, Any]:
        """Serialize verdict into JSON-safe storage metadata."""
        return {
            "agreed": self.agreed,
            "calibers_checked": [c.value for c in self.calibers_checked],
            "header_closing_match": self.header_closing_match,
            "header_vs_rows_meta_match": self.header_vs_rows_meta_match,
            "chain_break_index": self.chain_break_index,
            "discrepancy_pages": list(self.discrepancy_pages),
            "review_reasons": list(self.review_reasons),
            "checkpoint_breaks": [
                {
                    "page_numbers": list(item.page_numbers),
                    "reason": item.reason,
                    "expected_delta": str(item.expected_delta) if item.expected_delta is not None else None,
                }
                for item in self.checkpoint_breaks
            ],
        }


def _dict_rows(payload: dict[str, Any], key: str = "transactions") -> list[dict[str, Any]]:
    raw = payload.get(key)
    return [row for row in raw if isinstance(row, dict)] if isinstance(raw, list) else []


def _parse_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 1 else None


def _parse_optional_count(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _resolve_row_pages(
    rows: Sequence[dict[str, Any]],
    explicit_row_pages: Sequence[int],
    *,
    fallback_pages: Sequence[int],
    total_pages: int,
) -> list[int]:
    resolved: list[int] = []
    default_page = fallback_pages[0] if fallback_pages else 1
    for idx, row in enumerate(rows):
        page_num = explicit_row_pages[idx] if idx < len(explicit_row_pages) else _parse_optional_int(row.get("page"))
        if page_num is None or page_num > max(1, total_pages):
            page_num = default_page
        resolved.append(page_num)
    return resolved


def parse_page_checkpoints(payload: dict[str, Any]) -> list[PageCheckpointFact]:
    """Parse printed per-page checkpoint objects from a PAGE_CHECKPOINTS payload."""
    raw = payload.get("page_checkpoints")
    if not isinstance(raw, list):
        return []
    facts: list[PageCheckpointFact] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        page_num = _checkpoint_page(item)
        if page_num is None:
            continue
        carried = item.get("carried_forward_balance")
        if carried is None:
            carried = item.get("closing_balance")
        facts.append(
            PageCheckpointFact(
                page_number=page_num,
                opening_balance=_safe_parse_decimal(item.get("opening_balance")),
                carried_forward_balance=_safe_parse_decimal(carried),
                row_count=_parse_optional_count(item.get("row_count")),
            )
        )
    facts.sort(key=lambda f: f.page_number)
    return facts


def _signed_delta(row: dict[str, Any]) -> Decimal | None:
    amt = _safe_parse_decimal(row.get("amount"))
    if amt is None or not amt.is_finite():
        return None
    norm_amt, direction = normalize_amount_direction(amt, row.get("direction"))
    return norm_amt if direction == "IN" else -norm_amt


def normalize_caliber_observation_pair(
    header_payload: dict[str, Any],
    rows_payload: dict[str, Any],
    *,
    is_credit_card: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Build a non-mutating combined view and normalize credit-card positive balance-owed signs."""
    combined: dict[str, Any] = {
        **rows_payload,
        "transactions": [dict(row) for row in _dict_rows(rows_payload, "transactions")],
    }
    raw_balances = combined.get("balances")
    if isinstance(raw_balances, list):
        combined["balances"] = [dict(b) if isinstance(b, dict) else b for b in raw_balances]
    for key in ("opening_balance", "closing_balance", "currency", "balances"):
        val = header_payload.get(key)
        if val not in (None, "", []):
            if key == "balances" and isinstance(val, list):
                combined[key] = [dict(b) if isinstance(b, dict) else b for b in val]
            else:
                combined[key] = val

    raw_open = _safe_parse_decimal(combined.get("opening_balance"))
    raw_close = _safe_parse_decimal(combined.get("closing_balance"))
    normalized = analyze_statement_balance_payload(combined, is_credit_card=is_credit_card).payload
    norm_open = _safe_parse_decimal(normalized.get("opening_balance"))
    norm_close = _safe_parse_decimal(normalized.get("closing_balance"))
    inverted_positive_owed = bool(
        (raw_open is not None and norm_open is not None and raw_open > Decimal("0") and norm_open < Decimal("0"))
        or (raw_close is not None and norm_close is not None and raw_close > Decimal("0") and norm_close < Decimal("0"))
    )
    return normalized, inverted_positive_owed


def _check_header_vs_rows_meta(
    header: dict[str, Any],
    rows_payload: dict[str, Any],
    *,
    allow_sign_inversion: bool = False,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    for field_name, label in (("opening_balance", "opening balance"), ("closing_balance", "closing balance")):
        h_val = _safe_parse_decimal(header.get(field_name))
        r_val = _safe_parse_decimal(rows_payload.get(field_name))
        if h_val is not None and r_val is not None and abs(h_val - r_val) > STATEMENT_BALANCE_TOLERANCE:
            if (
                allow_sign_inversion
                and (h_val > Decimal("0")) != (r_val > Decimal("0"))
                and abs(abs(h_val) - abs(r_val)) <= STATEMENT_BALANCE_TOLERANCE
            ):
                continue
            reasons.append(f"Header caliber {label} ({h_val}) disagrees with line-item caliber ({r_val})")
    h_ccy = str(header.get("currency") or "").strip().upper()
    r_ccy = str(rows_payload.get("currency") or "").strip().upper()
    if h_ccy and r_ccy and h_ccy != r_ccy:
        reasons.append(f"Header caliber currency ({h_ccy}) disagrees with line-item caliber ({r_ccy})")
    return not reasons, reasons


def _check_checkpoints(
    *,
    checkpoints: Sequence[PageCheckpointFact],
    rows: Sequence[dict[str, Any]],
    row_pages: Sequence[int],
    opening_balance: Decimal | None,
    inverted_positive_owed: bool = False,
    statement_closing_balance: Decimal | None = None,
) -> tuple[list[DiscrepancyTarget], list[int]]:
    breaks: list[DiscrepancyTarget] = []
    target_pages: list[int] = []
    if not checkpoints:
        return breaks, target_pages

    by_page: dict[int, list[dict[str, Any]]] = {}
    for row, p in zip(rows, row_pages):
        by_page.setdefault(p, []).append(row)

    running = opening_balance
    prev_carried: Decimal | None = None
    prev_page: int | None = None
    max_cp_page = max(cp.page_number for cp in checkpoints)
    cp_map = {cp.page_number: cp for cp in checkpoints}
    has_page_attribution = (
        not rows or all(_parse_optional_int(r.get("page")) is not None for r in rows) or max(row_pages, default=1) > 1
    )

    for page_num in range(1, max_cp_page + 1):
        cp = cp_map.get(page_num)
        page_rows = by_page.get(page_num, [])
        cp_open = cp.opening_balance if cp is not None else None
        cp_carried = cp.carried_forward_balance if cp is not None else None
        if inverted_positive_owed:
            if cp_open is not None and cp_open > Decimal("0"):
                cp_open = -cp_open
            if cp_carried is not None and cp_carried > Decimal("0"):
                cp_carried = -cp_carried

        # A cover/summary page with 0 transactions often prints the whole statement New Balance;
        # avoid treating it as an intermediate carry-forward balance when later pages hold rows.
        has_later_rows = any(p > page_num and by_page.get(p) for p in by_page)
        if (
            cp is not None
            and len(page_rows) == 0
            and has_later_rows
            and statement_closing_balance is not None
            and cp_carried is not None
            and abs(cp_carried - statement_closing_balance) <= STATEMENT_BALANCE_TOLERANCE
        ):
            if cp.row_count is not None and has_page_attribution and len(page_rows) != cp.row_count:
                breaks.append(
                    DiscrepancyTarget(
                        page_numbers=(page_num,),
                        reason=f"Page {page_num} extracted {len(page_rows)} rows vs checkpoint {cp.row_count}",
                    )
                )
            continue

        if cp is not None and prev_carried is not None and cp_open is not None:
            continuity_delta = cp_open - prev_carried
            if abs(continuity_delta) > STATEMENT_BALANCE_TOLERANCE:
                pages = tuple(sorted({prev_page or page_num, page_num}))
                breaks.append(
                    DiscrepancyTarget(
                        page_numbers=pages,
                        reason=f"Page {page_num} opening balance ({cp_open}) differs from page {prev_page} carried forward ({prev_carried})",
                        expected_delta=continuity_delta,
                    )
                )
                target_pages.extend(pages)

        if running is not None:
            for row in page_rows:
                delta = _signed_delta(row)
                if delta is None:
                    running = None
                    break
                running += delta

        if cp is not None:
            if running is not None and cp_carried is not None:
                diff = cp_carried - running
                if abs(diff) > STATEMENT_BALANCE_TOLERANCE:
                    breaks.append(
                        DiscrepancyTarget(
                            page_numbers=(page_num,),
                            reason=f"Page {page_num} cumulative net ({running}) disagrees with carried-forward balance ({cp_carried})",
                            expected_delta=diff,
                        )
                    )
                    target_pages.append(page_num)
                    # Re-anchor cumulative math to printed page checkpoint so downstream pages stay isolated.
                    running = cp_carried
            elif cp_carried is not None:
                running = cp_carried

            if cp.row_count is not None and has_page_attribution and len(page_rows) != cp.row_count:
                breaks.append(
                    DiscrepancyTarget(
                        page_numbers=(page_num,),
                        reason=f"Page {page_num} extracted {len(page_rows)} rows vs checkpoint {cp.row_count}",
                    )
                )

            prev_carried = cp_carried
            prev_page = page_num

    return breaks, target_pages


def _nav_value(payload: dict[str, Any]) -> Decimal | None:
    for key in ("total_nav", "closing_nav", "total_market_value", "net_asset_value"):
        parsed = _safe_parse_decimal(payload.get(key))
        if parsed is not None:
            return parsed
    return None


def check_brokerage_positions(
    positions: Sequence[dict[str, Any]],
    header_payload: dict[str, Any],
    rows_payload: dict[str, Any],
    *,
    total_pages: int,
    fallback_pages: Sequence[int],
) -> tuple[bool, list[str], list[int]]:
    reasons: list[str] = []
    pages: list[int] = []
    default_page = fallback_pages[0] if fallback_pages else 1

    def _row_page(row: dict[str, Any]) -> int:
        p = _parse_optional_int(row.get("page"))
        if p is not None and 1 <= p <= max(1, total_pages):
            return p
        return default_page

    header_nav = _nav_value(header_payload)
    rows_nav = _nav_value(rows_payload)
    if header_nav is not None and rows_nav is not None and abs(header_nav - rows_nav) > STATEMENT_BALANCE_TOLERANCE:
        reasons.append(f"Header caliber total_nav ({header_nav}) disagrees with line-item caliber ({rows_nav})")

    for idx, pos in enumerate(positions):
        label = str(pos.get("symbol") or pos.get("asset_identifier") or pos.get("isin") or f"row {idx + 1}").strip()
        qty = _safe_parse_decimal(pos.get("quantity"))
        mv = _safe_parse_decimal(pos.get("market_value") or pos.get("value") or pos.get("marketValue"))
        unit_price = _safe_parse_decimal(pos.get("unit_price") or pos.get("price") or pos.get("closing_price"))
        if qty is None or mv is None or not qty.is_finite() or not mv.is_finite():
            reasons.append(f"Brokerage position {label} is missing finite quantity or market_value")
            pages.append(_row_page(pos))
            continue
        if unit_price is not None and unit_price.is_finite():
            expected_mv = qty * unit_price
            tol = max(STATEMENT_BALANCE_TOLERANCE, abs(qty) * Decimal("0.01"), abs(mv) * Decimal("0.005"))
            asset_type = str(pos.get("asset_type") or "").strip().lower()
            bond_expected = (qty * unit_price) / Decimal("100") if asset_type == "bond" else None
            if abs(expected_mv - mv) > tol and (bond_expected is None or abs(bond_expected - mv) > tol):
                reasons.append(
                    f"Brokerage position {label} arithmetic mismatch: {qty} * {unit_price} != market_value {mv}"
                )
                pages.append(_row_page(pos))

    expected_nav = header_nav if header_nav is not None else rows_nav
    if expected_nav is not None:
        pos_currencies = {
            str(p.get("currency") or "").strip().upper() for p in positions if str(p.get("currency") or "").strip()
        }
        if len(pos_currencies) <= 1:
            total_mv = sum(
                (
                    _safe_parse_decimal(p.get("market_value") or p.get("value") or p.get("marketValue")) or Decimal("0")
                    for p in positions
                ),
                Decimal("0"),
            )
            nav_tol = max(STATEMENT_BALANCE_TOLERANCE, Decimal("0.05"), abs(expected_nav) * Decimal("0.005"))
            if abs(total_mv - expected_nav) > nav_tol:
                reasons.append(
                    f"Brokerage positions sum ({total_mv}) disagrees with printed total NAV ({expected_nav})"
                )
                for p in positions:
                    pages.append(_row_page(p))

    return not reasons, reasons, pages


def _account_match_key(acct: dict[str, Any]) -> tuple[str, str]:
    last4 = str(acct.get("account_last4") or acct.get("account_number") or "").strip().upper()
    if len(last4) > 4:
        last4 = last4[-4:]
    ccy = str(acct.get("currency") or "").strip().upper()
    return (last4, ccy)


def _check_multi_account_observations(
    header_accounts: Sequence[dict[str, Any]],
    rows_accounts: Sequence[dict[str, Any]],
    *,
    is_brokerage: bool,
    is_credit_card: bool = False,
    total_pages: int,
    fallback_pages: Sequence[int],
) -> tuple[bool | None, bool | None, int | None, list[str], list[int], list[int]]:
    accounts = rows_accounts or header_accounts
    meta_agreed: bool | None = None
    header_closing_match: bool | None = None
    chain_break_index: int | None = None
    reasons: list[str] = []
    localized_pages: list[int] = []
    heuristic_pages: list[int] = []

    header_by_key = {_account_match_key(acct): acct for acct in header_accounts if any(_account_match_key(acct))}

    evaluable_count = 0
    all_evaluable_ok = True
    position_account_count = 0
    all_positions_ok = True

    for idx, acct in enumerate(accounts):
        key = _account_match_key(acct)
        h_acct = header_by_key.get(key)
        if h_acct is None and len(header_accounts) == len(rows_accounts) and header_accounts:
            h_acct = header_accounts[idx]
        label = key[0] or key[1] or f"#{idx + 1}"
        norm_sub, sub_inverted = normalize_caliber_observation_pair(h_acct or {}, acct, is_credit_card=is_credit_card)
        if h_acct is not None and rows_accounts:
            sub_meta_ok, sub_meta_reasons = _check_header_vs_rows_meta(
                h_acct, acct, allow_sign_inversion=(is_credit_card or sub_inverted)
            )
            meta_agreed = sub_meta_ok if meta_agreed is None else (meta_agreed and sub_meta_ok)
            reasons.extend(sub_meta_reasons)

        sub_per_ccy = bank_currency_balances(norm_sub)
        sub_open = _safe_parse_decimal(norm_sub.get("opening_balance"))
        sub_close = _safe_parse_decimal(norm_sub.get("closing_balance"))
        sub_ccy = str(norm_sub.get("currency") or "").strip().upper() or None
        sub_txns = _dict_rows(norm_sub, "transactions")
        sub_positions = _dict_rows(acct, "positions") or _dict_rows(h_acct or {}, "positions")
        sub_row_pages = _resolve_row_pages(sub_txns, (), fallback_pages=fallback_pages, total_pages=total_pages)

        if balance_is_evaluable(sub_open, sub_close, sub_per_ccy):
            evaluable_count += 1
            bal_res = evaluate_statement_balance(
                opening=sub_open,
                closing=sub_close,
                currency=sub_ccy,
                currency_balances=sub_per_ccy,
                transactions=sub_txns,
                tolerance=STATEMENT_BALANCE_TOLERANCE,
            )
            if not bal_res.get("balance_valid"):
                all_evaluable_ok = False
                reasons.append(
                    f"Account {label}: {bal_res.get('notes') or 'balances do not reconcile with line items'}"
                )
                gap = _safe_parse_decimal(bal_res.get("raw_difference") or bal_res.get("difference"))
                if gap is not None and gap > Decimal("0"):
                    amounts = [_safe_parse_decimal(t.get("amount")) or Decimal("0") for t in sub_txns]
                    for suspect_idx in balance_gap_suspect_rows(amounts, gap):
                        if suspect_idx < len(sub_row_pages):
                            heuristic_pages.append(sub_row_pages[suspect_idx])
                acct_page = _parse_optional_int(acct.get("page"))
                if acct_page is not None and 1 <= acct_page <= max(1, total_pages):
                    heuristic_pages.append(acct_page)

        sub_chain = detect_balance_chain_break(
            sub_txns,
            opening_balance=sub_open,
            tolerance=STATEMENT_BALANCE_TOLERANCE,
        )
        if sub_chain is not None:
            if chain_break_index is None:
                chain_break_index = sub_chain.index
            break_page = sub_row_pages[sub_chain.index] if sub_chain.index < len(sub_row_pages) else 1
            localized_pages.append(break_page)
            reasons.append(
                f"Account {label} running-balance discontinuity at row {sub_chain.index + 1} (page {break_page}): "
                f"expected {sub_chain.expected_balance}, observed {sub_chain.observed_balance}"
            )

        if sub_positions and (is_brokerage or not balance_is_evaluable(sub_open, sub_close, sub_per_ccy)):
            position_account_count += 1
            pos_ok, pos_reasons, pos_pages = check_brokerage_positions(
                sub_positions,
                h_acct or {},
                acct,
                total_pages=total_pages,
                fallback_pages=fallback_pages,
            )
            if not pos_ok:
                all_positions_ok = False
                reasons.extend(f"Account {label}: {r}" for r in pos_reasons)
                localized_pages.extend(pos_pages)

    if evaluable_count > 0:
        header_closing_match = all_evaluable_ok and (all_positions_ok if position_account_count > 0 else True)
    elif position_account_count > 0:
        header_closing_match = all_positions_ok
    else:
        reasons.append("Printed opening and closing balances are missing across multi-account calibers")

    return header_closing_match, meta_agreed, chain_break_index, reasons, localized_pages, heuristic_pages


def _checkpoint_page(item: dict[str, Any]) -> int | None:
    return _parse_optional_int(item.get("page") or item.get("page_number"))


def scoped_page_checkpoints(payload: dict[str, Any], first_page: int, last_page: int) -> dict[str, Any]:
    """The checkpoints of one call, for the pages that it received: a call also reports pages that it never saw.

    A reply whose entries name none of those pages is recorded as an unread page range, which is not agreement.
    """
    entries = _dict_rows(payload, "page_checkpoints")
    kept = [item for item in entries if first_page <= (_checkpoint_page(item) or 0) <= last_page]
    unread = [[first_page, last_page]] if entries and not kept else []
    return {"page_checkpoints": kept, "unread_page_ranges": unread}


def reconcile_caliber_observations(
    observations: Sequence[CaliberObservation],
    *,
    total_pages: int = 1,
    is_brokerage: bool = False,
    is_credit_card: bool = False,
    max_targeted_pages: int = 5,
    confirmed_count_pages: frozenset[int] = frozenset(),
) -> CaliberReconciliationVerdict:
    """Deterministically reconcile independent extraction calibers and pinpoint discrepant pages.

    ``confirmed_count_pages`` are pages on which two row-by-row reads found the same number of rows. The
    checkpoint row count of such a page is outvoted. Its printed balances are still checked.
    """
    if not observations:
        return CaliberReconciliationVerdict(
            agreed=False,
            calibers_checked=(),
            header_closing_match=None,
            header_vs_rows_meta_match=None,
            checkpoint_breaks=(),
            chain_break_index=None,
            discrepancy_pages=(),
            review_reasons=("No extraction caliber observations captured",),
        )

    by_caliber: dict[ExtractionCaliber, CaliberObservation] = {}
    for obs in observations:
        by_caliber[obs.caliber] = obs

    calibers_checked = tuple(by_caliber.keys())
    header_obs = by_caliber.get(ExtractionCaliber.HEADER_SUMMARY)
    rows_obs = by_caliber.get(ExtractionCaliber.LINE_ITEMS)
    checkpoint_obs = by_caliber.get(ExtractionCaliber.PAGE_CHECKPOINTS)

    header_payload = header_obs.payload if header_obs is not None else {}
    rows_payload = rows_obs.payload if rows_obs is not None else header_payload
    fallback_pages = rows_obs.page_numbers if rows_obs is not None else ()
    header_accounts = _dict_rows(header_payload, "accounts")
    rows_accounts = _dict_rows(rows_payload, "accounts")

    if header_accounts or rows_accounts:
        (
            header_closing_match,
            meta_agreed,
            chain_break_index,
            review_reasons,
            localized_pages,
            heuristic_pages,
        ) = _check_multi_account_observations(
            header_accounts,
            rows_accounts,
            is_brokerage=is_brokerage,
            is_credit_card=is_credit_card,
            total_pages=total_pages,
            fallback_pages=fallback_pages,
        )
        checkpoint_breaks: list[DiscrepancyTarget] = []
        agreed = bool((header_closing_match is True) and (meta_agreed is not False) and chain_break_index is None)
        candidate_pages = localized_pages or heuristic_pages
        if ((header_closing_match is False) or (meta_agreed is False)) and not candidate_pages and total_pages >= 1:
            candidate_pages = list(range(1, min(total_pages, max_targeted_pages) + 1))
        deduped_pages = tuple(
            sorted({p for p in candidate_pages if 1 <= p <= max(1, total_pages)})[:max_targeted_pages]
        )
        deduped_reasons = tuple(dict.fromkeys(reason for reason in review_reasons if reason))
        return CaliberReconciliationVerdict(
            agreed=agreed,
            calibers_checked=calibers_checked,
            header_closing_match=header_closing_match,
            header_vs_rows_meta_match=meta_agreed,
            checkpoint_breaks=tuple(checkpoint_breaks),
            chain_break_index=chain_break_index,
            discrepancy_pages=deduped_pages,
            review_reasons=deduped_reasons,
        )

    listed = _dict_rows(rows_payload, "transactions")
    listed_pages = _resolve_row_pages(
        listed,
        rows_obs.row_page_numbers if rows_obs is not None else (),
        fallback_pages=fallback_pages,
        total_pages=total_pages,
    )
    # The page goes with its row: the view leaves out a line that is no movement.
    paged = [{**row, "page": page} for row, page in zip(listed, listed_pages, strict=True)]
    norm_view, inverted_positive_owed = normalize_caliber_observation_pair(
        header_payload, {**rows_payload, "transactions": paged}, is_credit_card=is_credit_card
    )
    transactions = _dict_rows(norm_view, "transactions")
    positions = _dict_rows(rows_payload, "positions") or _dict_rows(header_payload, "positions")
    row_pages = [row["page"] for row in transactions]

    review_reasons = []
    localized_pages = []
    heuristic_pages = []

    meta_agreed = None
    if header_obs is not None and rows_obs is not None:
        meta_agreed, meta_reasons = _check_header_vs_rows_meta(
            header_payload, rows_payload, allow_sign_inversion=(is_credit_card or inverted_positive_owed)
        )
        review_reasons.extend(meta_reasons)

    per_currency = bank_currency_balances(norm_view)
    opening_val = _safe_parse_decimal(norm_view.get("opening_balance"))
    closing_val = _safe_parse_decimal(norm_view.get("closing_balance"))
    currency = str(norm_view.get("currency") or "").strip().upper() or None

    evaluable = balance_is_evaluable(opening_val, closing_val, per_currency)
    # A file that lists holdings may print their total where a bank prints its balance. No row explains that figure.
    if is_brokerage and per_currency is None and positions:
        values = [_safe_parse_decimal(position.get("market_value")) for position in positions]
        if is_total_of_holdings(closing_val, [value for value in values if value is not None]):
            evaluable, closing_val = False, None
    header_closing_match = None
    chain_break_index = None

    pos_match = True
    if positions and (is_brokerage or not evaluable):
        pos_match, pos_reasons, pos_pages = check_brokerage_positions(
            positions,
            header_payload,
            rows_payload,
            total_pages=total_pages,
            fallback_pages=fallback_pages,
        )
        review_reasons.extend(pos_reasons)
        localized_pages.extend(pos_pages)

    if is_brokerage and positions and not evaluable:
        header_closing_match = pos_match
    elif evaluable:
        bal_res = evaluate_statement_balance(
            opening=opening_val,
            closing=closing_val,
            currency=currency,
            currency_balances=per_currency,
            transactions=transactions,
            tolerance=STATEMENT_BALANCE_TOLERANCE,
        )
        header_closing_match = bool(bal_res.get("balance_valid")) and pos_match
        if not bal_res.get("balance_valid"):
            review_reasons.append(str(bal_res.get("notes") or "Header balances do not reconcile with line items"))
            gap = _safe_parse_decimal(bal_res.get("raw_difference") or bal_res.get("difference"))
            if gap is not None and gap > Decimal("0"):
                amounts = [_safe_parse_decimal(t.get("amount")) or Decimal("0") for t in transactions]
                for suspect_idx in balance_gap_suspect_rows(amounts, gap):
                    if suspect_idx < len(row_pages):
                        heuristic_pages.append(row_pages[suspect_idx])
    elif not (is_brokerage and positions):
        review_reasons.append("Printed opening and closing balances are missing across extraction calibers")

    chain_break = detect_balance_chain_break(
        transactions,
        opening_balance=opening_val,
        tolerance=STATEMENT_BALANCE_TOLERANCE,
    )
    if chain_break is not None:
        chain_break_index = chain_break.index
        break_page = row_pages[chain_break.index] if chain_break.index < len(row_pages) else 1
        localized_pages.append(break_page)
        review_reasons.append(
            f"Running-balance discontinuity at row {chain_break.index + 1} (page {break_page}): "
            f"expected {chain_break.expected_balance}, observed {chain_break.observed_balance}"
        )

    checkpoint_breaks: list[DiscrepancyTarget] = []
    outvoted: list[int] = []
    unread_ranges: list[list[int]] = []
    if checkpoint_obs is not None:
        checkpoints = []
        for cp in parse_page_checkpoints(checkpoint_obs.payload):
            if cp.page_number in confirmed_count_pages:
                if cp.row_count is not None and cp.row_count != row_pages.count(cp.page_number):
                    outvoted.append(cp.page_number)
                cp = replace(cp, row_count=None)
            checkpoints.append(cp)
        unread_ranges = checkpoint_obs.payload.get("unread_page_ranges") or []
        review_reasons.extend(
            f"Page checkpoints for pages {first}-{last} name none of those pages" for first, last in unread_ranges
        )
        review_reasons.extend(f"Page {page}: two row reads outvoted the checkpoint row count" for page in outvoted)
        cp_breaks, cp_pages = _check_checkpoints(
            checkpoints=checkpoints,
            rows=transactions,
            row_pages=row_pages,
            opening_balance=opening_val,
            inverted_positive_owed=inverted_positive_owed,
            statement_closing_balance=closing_val,
        )
        checkpoint_breaks.extend(cp_breaks)
        localized_pages.extend(cp_pages)
        review_reasons.extend(item.reason for item in cp_breaks)

    agreed = bool(
        (header_closing_match is True)
        and (meta_agreed is not False)
        and chain_break_index is None
        and not checkpoint_breaks
        and not unread_ranges
        and not (is_brokerage and positions and len(transactions) == 0 and header_closing_match is False)
    )

    candidate_pages = localized_pages or heuristic_pages
    if (
        ((header_closing_match is False) or (meta_agreed is False))
        and not candidate_pages
        and total_pages >= 1
        and not (is_brokerage and positions)
    ):
        candidate_pages = list(range(1, min(total_pages, max_targeted_pages) + 1))

    # A row count does not say where money is wrong: its page joins the reread and never narrows it. Over the page
    # limit, located money errors stay first, then miscounted pages, then the guesses.
    count_pages = [b.page_numbers[0] for b in checkpoint_breaks if b.expected_delta is None]
    ranked = dict.fromkeys(
        p for p in [*localized_pages, *count_pages, *candidate_pages] if 1 <= p <= max(1, total_pages)
    )
    deduped_pages = tuple(sorted(list(ranked)[:max_targeted_pages]))
    deduped_reasons = tuple(dict.fromkeys(reason for reason in review_reasons if reason))
    return CaliberReconciliationVerdict(
        agreed=agreed,
        calibers_checked=calibers_checked,
        header_closing_match=header_closing_match,
        header_vs_rows_meta_match=meta_agreed,
        checkpoint_breaks=tuple(checkpoint_breaks),
        chain_break_index=chain_break_index,
        discrepancy_pages=deduped_pages,
        review_reasons=deduped_reasons,
    )


def splice_targeted_page_rows(
    base_rows_payload: dict[str, Any],
    base_row_pages: Sequence[int],
    *,
    targeted_payload: dict[str, Any],
    targeted_pages: Sequence[int],
) -> tuple[dict[str, Any], tuple[int, ...]]:
    """Replace rows on ``targeted_pages`` with high-DPI targeted re-extraction rows in page order."""
    target_set = set(targeted_pages)
    if not target_set:
        return dict(base_rows_payload), tuple(base_row_pages)

    base_txns = _dict_rows(base_rows_payload, "transactions")
    default_target_page = min(target_set)
    resolved_base_pages = [
        base_row_pages[idx]
        if idx < len(base_row_pages)
        else (_parse_optional_int(row.get("page")) or default_target_page)
        for idx, row in enumerate(base_txns)
    ]

    targeted_txns = _dict_rows(targeted_payload, "transactions")
    replacement_by_page: dict[int, list[dict[str, Any]]] = {}
    for row in targeted_txns:
        p = _parse_optional_int(row.get("page")) or default_target_page
        if p in target_set:
            replacement_by_page.setdefault(p, []).append(row)
        elif len(target_set) == 1:
            replacement_by_page.setdefault(default_target_page, []).append({**row, "page": default_target_page})

    merged_pairs: list[tuple[int, dict[str, Any]]] = []
    emitted_pages: set[int] = set()
    sorted_targets = sorted(target_set)
    for page_num, row in zip(resolved_base_pages, base_txns):
        for tp in sorted_targets:
            if tp not in emitted_pages and page_num >= tp:
                for rep_row in replacement_by_page.get(tp, ()):
                    merged_pairs.append((tp, rep_row))
                emitted_pages.add(tp)
        if page_num in target_set:
            continue
        merged_pairs.append((page_num, row))
    for tp in sorted_targets:
        if tp not in emitted_pages:
            for rep_row in replacement_by_page.get(tp, ()):
                merged_pairs.append((tp, rep_row))
            emitted_pages.add(tp)

    updated_payload = dict(base_rows_payload)
    updated_payload["transactions"] = [row for _, row in merged_pairs]
    for key in ("opening_balance", "closing_balance", "currency", "institution", "period_start", "period_end"):
        if not updated_payload.get(key) and targeted_payload.get(key):
            updated_payload[key] = targeted_payload[key]
    return updated_payload, tuple(page_num for page_num, _ in merged_pairs)
