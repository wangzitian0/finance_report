"""Pure paged-extraction helpers: part prompts and multi-part payload merge (#1832).

Vision extraction renders PDF pages to images. Provider request limits bound how
many page images fit in one call, so documents longer than one batch are
extracted through several calls — one per page batch — and merged here. Silent
truncation (the pre-#1832 behavior: drop every page past the cap) is never
acceptable: it guarantees a running-balance-chain failure for any statement
longer than the cap and quarantines a perfectly good document.

This module is pure (no I/O, no model calls) so the merge semantics are
unit-testable in isolation:

- scalar metadata (institution, period, currency, ...): first non-empty part wins;
- ``opening_balance``: first non-empty part wins (statement header lives on page 1);
- ``closing_balance``: LAST non-empty part wins (the statement-level closing
  balance lives on the final transaction page; earlier parts are instructed to
  emit null rather than page carried-forward balances, this is the second line
  of defense);
- ``transactions`` / ``positions``: concatenated in part (= page) order.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from src.extraction.base.normalization_engine import sanitize_account_last4

_LIST_FIELDS = ("transactions", "positions")
_LAST_WINS_FIELDS = ("closing_balance",)


def _is_empty(value: Any) -> bool:
    return value is None or value == "" or value == []


def build_meta_prompt(base_prompt: str, *, hints_block: str = "") -> str:
    """Build Request A prompt for single-batch Vision: header & printed balances only (no rows)."""
    return (
        f"{base_prompt}\n\n"
        "IMPORTANT — HEADER & BALANCES CHECK ONLY:\n"
        "- Extract ONLY document-level metadata: institution, account_last4, currency, "
        "period_start, period_end, opening_balance, closing_balance, balances, and snapshot_date (when present).\n"
        "- Return an empty array [] for transactions and positions.\n"
        "- Report opening_balance and closing_balance ONLY when explicitly printed on the document; otherwise null."
        f"{hints_block}"
    )


def build_rows_prompt(base_prompt: str, *, hints_block: str = "") -> str:
    """Build Request B prompt for single-batch Vision: transaction/position rows without balance fabrication."""
    return (
        f"{base_prompt}\n\n"
        "IMPORTANT — TRANSACTION ROWS EXTRACTION:\n"
        "- Focus on extracting EVERY visible transaction (or position) row accurately with its printed amount, direction, and balance_after.\n"
        '- When multiple page images are provided, include optional integer "page" (1-based index of the image/page) on each transaction row.\n'
        "- NEVER derive, invent, or adjust opening_balance or closing_balance to force rows to balance; return null if not explicitly printed."
        f"{hints_block}"
    )


def build_paged_meta_prompt(
    base_prompt: str,
    *,
    page_numbers: list[int],
    total_pages: int,
    hints_block: str = "",
) -> str:
    """Build the Stage 1 metadata extraction prompt for multi-page PDFs (#2813).

    Receives the deduplicated head + tail pages (first 5 pages and last 5 pages)
    of a multi-page PDF so the model sees both the cover/opening summary and the
    final closing summary on a single call.

    ``hints_block`` is the reviewer guidance of the run. It comes last, after the stage rules, so the
    guidance never outranks them.
    """
    pages_label = ", ".join(str(p) for p in page_numbers)
    return (
        f"{base_prompt}\n\n"
        f"IMPORTANT — STAGE 1 — DOCUMENT METADATA (pages {pages_label} of a {total_pages}-page statement):\n"
        "- The pages below are the head (opening) and tail (closing) pages of the document.\n"
        "- Extract ONLY document-level metadata in this stage: institution, account_last4, "
        "currency, period_start, period_end, opening_balance, closing_balance, balances, "
        "and snapshot_date (when present).\n"
        "- Return an empty array [] for transactions and positions in this stage (rows are "
        "extracted in Stage 2).\n"
        "- opening_balance: extract the statement opening balance / Balance Brought Forward "
        "from the opening pages.\n"
        "- closing_balance: extract the final statement ending / closing balance from the "
        "closing summary pages. When a bank statement prints the final period ending balance "
        "on the last transaction or summary page as 'Balance Carried Forward' or 'Ending Balance', "
        "use that final-page summary figure as closing_balance.\n"
        "- Extract both period_start and period_end (converting single-date headers such as "
        "'As at 30 Nov 2024' to the statement month's start and end dates when the rows span "
        "that month)."
        f"{hints_block}"
    )


def build_paged_prompt(
    base_prompt: str,
    *,
    part_index: int,
    part_count: int,
    page_start: int,
    page_end: int,
    total_pages: int,
    has_context_page: bool = False,
    hints_block: str = "",
) -> str:
    """Append the multi-part extraction rules to the base parsing prompt.

    ``hints_block`` is the reviewer guidance of the run. It comes last, after the part rules.

    ``part_index`` is 1-based. The rules keep each part honest about what it can
    see: transactions only from its own pages, statement-level balances only when
    explicitly stated as such (page carried-forward subtotals must not be
    reported as the statement closing balance).

    ``has_context_page``: non-first parts carry the document's FIRST page as a
    leading context page — scanned statements and some brokers do not repeat
    table headers on continuation pages, so without it a part cannot tell which
    column is withdrawal vs deposit or which currency applies. The context page
    is for reading headers/metadata only; its transactions belong to part 1 and
    re-extracting them here would double-count (the dedup-conservation and
    balance-chain gates fail closed on that, but the instruction keeps the happy
    path happy).
    """
    if part_count <= 1:
        return f"{base_prompt}{hints_block}"
    if has_context_page:
        header = (
            f"IMPORTANT — PARTIAL DOCUMENT ({part_index}/{part_count}): the FIRST page below is "
            f"page 1 of the document, included only as context; the pages that follow it are pages "
            f"{page_start}-{page_end} of a {total_pages}-page statement.\n"
        )
        context_rule = (
            "- The FIRST page is page 1 of the document, included ONLY as context for "
            "table headers, column meanings, account metadata, and currency. Do NOT "
            "extract transactions from this context page — extract transactions "
            f"exclusively from pages {page_start}-{page_end}, which follow it.\n"
        )
    else:
        header = (
            f"IMPORTANT — PARTIAL DOCUMENT ({part_index}/{part_count}): this request contains "
            f"only pages {page_start}-{page_end} of a {total_pages}-page statement.\n"
        )
        context_rule = ""
    return (
        f"{base_prompt}\n\n"
        f"{header}"
        f"{context_rule}"
        "- Extract EVERY transaction visible on these pages, in order.\n"
        f'- For every transaction on pages {page_start}-{page_end}, include integer "page" (1-based document page number).\n'
        "- opening_balance: report it only if the statement-level opening balance is "
        "explicitly stated on these pages; otherwise use null.\n"
        "- closing_balance: report it only if the statement-level closing/ending balance "
        "is explicitly stated on these pages; page subtotals or balance-carried-forward "
        "lines are NOT the closing balance — use null for those.\n"
        "- Other metadata (institution, account digits, period, currency): report what is "
        "visible on these pages, otherwise use null.\n"
        "- Do not invent transactions from pages you cannot see."
        f"{hints_block}"
    )


class MultipleAccountsError(ValueError):
    """Page batches of one document report different accounts; `parts_by_account` maps suffix to part indexes."""

    def __init__(self, parts_by_account: dict[str, list[int]]) -> None:
        super().__init__("Multiple accounts in one extraction require separate source review")
        self.parts_by_account = parts_by_account


def build_page_checkpoints_prompt(
    base_prompt: str,
    *,
    page_numbers: Sequence[int],
    total_pages: int,
    hints_block: str = "",
) -> str:
    """Build the PAGE_CHECKPOINTS caliber prompt for multi-page documents (>3 pages)."""
    pages_label = ", ".join(str(p) for p in page_numbers)
    return (
        f"{base_prompt}\n\n"
        f"IMPORTANT — PAGE CHECKPOINTS CALIBER ONLY (pages {pages_label} of a {total_pages}-page statement):\n"
        "- Do NOT list full transactions; return empty array [] for transactions and positions.\n"
        '- Return a top-level "page_checkpoints" array with one JSON object per visible page:\n'
        '  {"page": <1-based page integer>, "opening_balance": "<printed or null>", '
        '"carried_forward_balance": "<printed page end/carried-forward balance or null>", '
        '"row_count": <integer count of transaction rows on that page>}\n'
        "- Report only balances explicitly printed on that page; return null when omitted."
        f"{hints_block}"
    )


def build_targeted_page_prompt(
    base_prompt: str,
    *,
    page_numbers: Sequence[int],
    total_pages: int,
    discrepancy_reason: str = "",
    has_context_page: bool = False,
    hints_block: str = "",
) -> str:
    """Build the high-DPI TARGETED_PAGE re-extraction prompt for discrepant pages."""
    pages_label = ", ".join(str(p) for p in page_numbers)
    context_rule = (
        "- The FIRST image is page 1 for column/currency context ONLY. Extract transactions exclusively from the "
        f"discrepant high-resolution pages ({pages_label}).\n"
        if has_context_page
        else ""
    )
    reason_line = f"- V1 verifier detected a discrepancy: {discrepancy_reason}\n" if discrepancy_reason else ""
    return (
        f"{base_prompt}\n\n"
        f"IMPORTANT — HIGH-RESOLUTION TARGETED PAGE VERIFICATION (pages {pages_label} of {total_pages}):\n"
        f"{reason_line}"
        f"{context_rule}"
        "- Re-read EVERY transaction on the target page(s) carefully from the high-DPI image.\n"
        '- Include integer "page" (the 1-based page number) on each extracted transaction row.\n'
        "- Verify digit accuracy, sign/direction column placement, and printed balance_after on every row."
        f"{hints_block}"
    )


def _expand_nested_account_parts(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Expand any batch part carrying a nested ``accounts`` array into per-account parts."""
    expanded: list[dict[str, Any]] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        is_paged_meta = bool(part.get("_is_paged_meta"))
        nested = part.get("accounts")
        if isinstance(nested, list) and any(isinstance(item, dict) for item in nested):
            for item in nested:
                if not isinstance(item, dict):
                    continue
                account_part = dict(item)
                if is_paged_meta:
                    account_part["_is_paged_meta"] = True
                for shared_key in ("institution", "period_start", "period_end"):
                    if _is_empty(account_part.get(shared_key)) and not _is_empty(part.get(shared_key)):
                        account_part[shared_key] = part[shared_key]
                expanded.append(account_part)
        else:
            expanded.append(part)
    return expanded


def merge_paged_extractions(
    parts: list[dict[str, Any]],
    *,
    allow_multiple_accounts: bool = False,
) -> dict[str, Any]:
    """Merge per-batch extraction payloads into one whole-document payload."""
    dict_parts = _expand_nested_account_parts(parts)
    if not dict_parts:
        raise ValueError("merge_paged_extractions needs at least one dict payload")
    if len(dict_parts) == 1:
        return dict_parts[0]

    parts_by_account: dict[str, list[int]] = {}
    for index, part in enumerate(dict_parts):
        suffix = sanitize_account_last4(str(part["account_last4"])) if part.get("account_last4") else None
        if suffix:
            parts_by_account.setdefault(suffix, []).append(index)
    if len(parts_by_account) > 1 and not allow_multiple_accounts:
        raise MultipleAccountsError(parts_by_account)
    merged: dict[str, Any] = dict(dict_parts[0])

    # Scalar metadata: first non-empty part wins.
    for part in dict_parts[1:]:
        for key, value in part.items():
            if key in _LIST_FIELDS or key in _LAST_WINS_FIELDS:
                continue
            if _is_empty(merged.get(key)) and not _is_empty(value):
                merged[key] = value

    # closing_balance: the last part that saw a statement-level closing balance wins.
    for part in dict_parts:
        if not _is_empty(part.get("closing_balance")):
            merged["closing_balance"] = part["closing_balance"]

    # Ordered concatenation for row lists (pages arrive in document order).
    for key in _LIST_FIELDS:
        if any(key in part for part in dict_parts):
            merged[key] = [row for part in dict_parts for row in (part.get(key) or [])]

    # Balances are keyed financial facts, not first-part scalar metadata.
    balances: dict[str, dict[str, Any]] = {}
    for part in dict_parts:
        for bucket in part.get("balances") or []:
            currency = str(bucket.get("currency") or "").strip().upper()
            if not currency:
                raise ValueError("Currency balance is missing its declared currency")
            current = balances.setdefault(currency, {"currency": currency})
            for field in ("opening", "closing"):
                value = bucket.get(field)
                if value is None:
                    continue
                if current.get(field) is not None and Decimal(str(current[field])) != Decimal(str(value)):
                    raise ValueError("Conflicting per-currency balance facts across page batches")
                current[field] = value
    if balances:
        merged["balances"] = list(balances.values())
    return merged


_IN_DIRECTIONS = frozenset({"IN", "CREDIT", "CR", "DEPOSIT", "INFLOW"})
_OUT_DIRECTIONS = frozenset({"OUT", "DEBIT", "DR", "WITHDRAWAL", "WITHDRAW", "OUTFLOW", "PAYMENT"})
_CHAIN_TOLERANCE = Decimal("0.01")


def _parse_finite_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        dec = Decimal(text)
    except (ValueError, TypeError, InvalidOperation):
        return None
    return dec if dec.is_finite() else None


def _has_complete_balances(account_parts: list[dict[str, Any]]) -> bool:
    has_open = any(not _is_empty(p.get("opening_balance")) for p in account_parts)
    has_close = any(not _is_empty(p.get("closing_balance")) for p in account_parts)
    if has_open and has_close:
        return True
    for p in account_parts:
        for bucket in p.get("balances") or ():
            if (
                isinstance(bucket, dict)
                and not _is_empty(bucket.get("opening"))
                and not _is_empty(bucket.get("closing"))
            ):
                return True
    return False


def _group_transactions(account_parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [txn for p in account_parts for txn in (p.get("transactions") or ()) if isinstance(txn, dict)]


def _boundary_balance_chains(prev_txns: Sequence[dict[str, Any]], next_txns: Sequence[dict[str, Any]]) -> bool:
    """Return True when next_txns[0].balance_after continues prev_txns[-1].balance_after within 0.01."""
    if not prev_txns or not next_txns:
        return False
    prev_bal = _parse_finite_decimal(prev_txns[-1].get("balance_after"))
    next_bal = _parse_finite_decimal(next_txns[0].get("balance_after"))
    raw_amt = _parse_finite_decimal(next_txns[0].get("amount"))
    if prev_bal is None or next_bal is None or raw_amt is None:
        return False
    direction = str(next_txns[0].get("direction") or "").strip().upper()
    if direction in _IN_DIRECTIONS:
        signed_amt = abs(raw_amt)
    elif direction in _OUT_DIRECTIONS:
        signed_amt = -abs(raw_amt)
    else:
        signed_amt = -abs(raw_amt) if raw_amt < Decimal("0") else abs(raw_amt)
    return abs(next_bal - (prev_bal + signed_amt)) <= _CHAIN_TOLERANCE


def split_paged_extractions_by_account(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group multi-account batch parts into one merged payload per distinct account (#2983)."""
    dict_parts = _expand_nested_account_parts(parts)
    if not dict_parts:
        raise ValueError("split_paged_extractions_by_account needs at least one dict payload")

    grouped: dict[str, list[dict[str, Any]]] = {}
    meta_parts: list[dict[str, Any]] = []
    non_meta_parts: list[dict[str, Any]] = []
    unassigned: list[dict[str, Any]] = []
    shared_institution: object = None
    last_suffix: str | None = None
    for raw_part in dict_parts:
        is_paged_meta = bool(raw_part.get("_is_paged_meta"))
        part = {k: v for k, v in raw_part.items() if k != "_is_paged_meta"} if is_paged_meta else raw_part
        if shared_institution is None and not _is_empty(part.get("institution")):
            shared_institution = part.get("institution")
        if is_paged_meta:
            meta_parts.append(part)
            unassigned.append(part)
            continue
        non_meta_parts.append(part)
        suffix = sanitize_account_last4(str(part["account_last4"])) if part.get("account_last4") else None
        if suffix:
            grouped.setdefault(suffix, []).append(part)
            last_suffix = suffix
        elif last_suffix is not None:
            grouped[last_suffix].append(part)
        else:
            unassigned.append(part)

    # Fold continuation pages of the same account whose suffix was partially misread (e.g. -9002 vs -2002).
    def _part_currencies(account_parts: list[dict[str, Any]]) -> set[str]:
        currencies: set[str] = set()
        for part in account_parts:
            header_ccy = str(part.get("currency") or "").strip().upper()
            if header_ccy:
                currencies.add(header_ccy)
            for txn in part.get("transactions") or ():
                if isinstance(txn, dict):
                    txn_ccy = str(txn.get("currency") or "").strip().upper()
                    if txn_ccy:
                        currencies.add(txn_ccy)
        return currencies

    if len(grouped) > 1:
        ordered_groups: list[tuple[str, list[dict[str, Any]]]] = list(grouped.items())
        i = 0
        while i < len(ordered_groups):
            j = i + 1
            while j < len(ordered_groups):
                s_prev, parts_prev = ordered_groups[i]
                s_curr, parts_curr = ordered_groups[j]
                ccys_prev = _part_currencies(parts_prev)
                ccys_curr = _part_currencies(parts_curr)
                ccy_conflict = bool(len(ccys_prev) == 1 and len(ccys_curr) == 1 and ccys_prev != ccys_curr)
                both_complete = _has_complete_balances(parts_prev) and _has_complete_balances(parts_curr)
                if not ccy_conflict and not both_complete:
                    prev_txns = _group_transactions(parts_prev)
                    curr_txns = _group_transactions(parts_curr)
                    suffix_continuation = (
                        len(s_prev) == 4
                        and len(s_curr) == 4
                        and s_prev[-3:] == s_curr[-3:]
                        and len(ccys_prev) == 1
                        and ccys_prev == ccys_curr
                    )
                    if _boundary_balance_chains(prev_txns, curr_txns) or suffix_continuation:
                        winning_key = s_curr if len(curr_txns) > len(prev_txns) else s_prev
                        merged_pair = [
                            {k: v for k, v in p.items() if k != "account_last4"} for p in (*parts_prev, *parts_curr)
                        ]
                        ordered_groups[i] = (winning_key, merged_pair)
                        ordered_groups.pop(j)
                        continue
                j += 1
            i += 1
        grouped = dict(ordered_groups)

    # Fold continuation parts carrying only a supplementary card suffix (no own opening/closing)
    # back into the sole account that declares balances so a single card statement never fragments.
    def _has_declared_balances(account_parts: list[dict[str, Any]]) -> bool:
        return any(
            not _is_empty(p.get("opening_balance"))
            or not _is_empty(p.get("closing_balance"))
            or bool(p.get("balances"))
            for p in account_parts
        )

    if len(grouped) > 1:
        with_balances = [suffix for suffix, ap in grouped.items() if _has_declared_balances(ap)]
        if len(with_balances) == 1:
            primary_suffix = with_balances[0]
            primary_currencies = _part_currencies(grouped[primary_suffix])
            folded_suffixes = {
                suffix
                for suffix, ap in grouped.items()
                if suffix != primary_suffix
                and (
                    not (extra_ccys := _part_currencies(ap))
                    or not primary_currencies
                    or extra_ccys <= primary_currencies
                )
            }
            if folded_suffixes:
                for suffix in list(grouped):
                    if suffix in folded_suffixes:
                        for extra_part in grouped.pop(suffix):
                            grouped[primary_suffix].append(
                                {k: v for k, v in extra_part.items() if k != "account_last4"}
                            )

    if len(grouped) <= 1:
        if len(meta_parts) <= 1:
            single_meta = [{k: v for k, v in p.items() if k != "account_last4"} for p in meta_parts]
        else:
            single_meta = [
                {k: v for k, v in p.items() if k in ("institution", "period_start", "period_end") and not _is_empty(v)}
                for p in meta_parts
            ]
        merged_single = merge_paged_extractions(
            [p for p in [*single_meta, *non_meta_parts] if p], allow_multiple_accounts=True
        )
        if grouped:
            merged_single["account_last4"] = next(iter(grouped))
        return [merged_single]

    shared_unassigned = [
        {k: v for k, v in p.items() if k in ("institution", "period_start", "period_end") and not _is_empty(v)}
        for p in unassigned
    ]
    shared_unassigned = [p for p in shared_unassigned if p]
    merged_accounts: list[dict[str, Any]] = []
    for suffix, account_parts in grouped.items():
        parts_to_merge = shared_unassigned + list(account_parts)
        merged = merge_paged_extractions([p for p in parts_to_merge if p], allow_multiple_accounts=True)
        if _is_empty(merged.get("institution")) and shared_institution is not None:
            merged["institution"] = shared_institution
        merged["account_last4"] = suffix
        merged_accounts.append(merged)
    return merged_accounts
