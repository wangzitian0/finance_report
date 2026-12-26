"""ExtractionService: core LLM parse path and mixin composition."""

import asyncio
import json
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from infra2_sdk.llm import DecodingSpec
from infra2_sdk.telemetry import bind_log_context
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

import src.config
from src.audit.money.currency import normalize_currency_code
from src.extraction.base.caliber_reconciler import (
    CaliberObservation,
    CaliberReconciliationVerdict,
    normalize_caliber_observation_pair,
    reconcile_caliber_observations,
    scoped_page_checkpoints,
    splice_targeted_page_rows,
)
from src.extraction.base.decoding import EXTRACTION_TIMEOUT_SECONDS, JSON_MAX_TOKENS
from src.extraction.base.issue_codes import (
    build_redacted_diagnostics,
    classify_run_failure_code,
    classify_statement_issue_codes,
)
from src.extraction.base.findings import (
    Finding,
    FindingCode,
    PassScore,
    check_feedback_block,
    document_findings,
    replaces,
    score_pass,
)
from src.extraction.base.normalization_engine import sanitize_account_last4
from src.extraction.base.paged_extraction import (
    MultipleAccountsError,
    build_meta_prompt,
    build_page_checkpoints_prompt,
    build_paged_meta_prompt,
    build_paged_prompt,
    build_rows_prompt,
    build_targeted_page_prompt,
    merge_paged_extractions,
    split_paged_extractions_by_account,
)
from src.extraction.base.result import (
    ExtractionCaliber,
    ExtractionMethod,
    StatementEvidenceType,
    StatementExtractionResult,
)
from src.extraction.base.shared_days import ListedRow, Listing
from src.extraction.base.source_vocabulary import BankStatementStatus, DocumentType, TransactionDirection
from src.extraction.base.types import DocumentSource, ExtractedTransactionRow, RunHints
from src.extraction.base.validation import (
    UNVERIFIED_SOURCE_SCORE_CAP,
    WORKED_OUT_BALANCES,
    AccountExtractionSlice,
    DuplicateCurrencyError,
    balance_gap_suspect_rows,
    balance_is_evaluable,
    bank_currency_balances,
    compute_confidence_breakdown,
    count_within_document_dedup_collapse,
    detect_balance_chain_break,
    evaluate_statement_balance,
    normalize_amount_direction,
    split_multi_account_extraction,
    validate_balance_per_currency,
)
from src.extraction.extension._base import (
    PARSE_DEADLINE_CV,
    ExtractionError,
    _tolerant_parse_date,
    logger,
)
from src.extraction.extension._coerce import _CoerceMixin
from src.extraction.extension._csv import _CsvMixin
from src.extraction.extension._media import _PDF_BATCH_SIZE_OVERRIDE_CV, _MediaMixin
from src.extraction.base.brokerage_cash import printed_balance_not_cash
from src.extraction.extension.brokerage_positions import (
    BrokeragePositionSnapshot,
    brokerage_currency_balances,
    looks_like_brokerage_document,
    looks_like_brokerage_payload,
    parse_brokerage_positions,
)
from src.extraction.extension.currency_resolution import resolve_ingest_currency
from src.extraction.extension.custody_binding import (
    BankCustodyAllocation,
    CustodyBindingNotEstablishedError,
    custody_account_type_for_statement,
    is_credit_card_statement,
    release_rejected_custody,
    resolve_bank_custody,
    validate_custody_account,
)
from src.extraction.extension.deduplication import DeduplicationService, _decimal_key, dual_write_layer2
from src.extraction.extension.prompts.statement import PROMPT_FILE_TYPES, get_parsing_prompt, parsing_hints_block
from src.extraction.extension.result_contract import build_statement_extraction_result, statement_evidence_type
from src.extraction.extension.shared_days import unnumbered_account_that_goes_on
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import AccountType
from src.llm import LLMError, ModelCallFailed, ModelFailureKind
from src.llm.extension.agent import CallSite, complete_text
from src.observability import record_financial_invariant_violation

settings = src.config.settings

# What a failed pass raises when the model failed (`ExtractionError`) or its reading has the wrong shape: a field of
# the wrong type, a missing key, a number that does not parse. The loop keeps the earlier pass for these. Any other
# error is a bug and ends the loop.
_PASS_FAILURES = (ExtractionError, ValueError, ArithmeticError, LookupError, AttributeError, TypeError)

# Time kept before the parse deadline for what follows the extraction loop. A later pass neither starts nor runs
# into it.
_PARSE_DEADLINE_MARGIN_SECONDS = 15.0

# The failure kinds of a model call, grouped by the `ExtractionError` kind that the caller and the run report.
_EXTRACTION_RATE_LIMITED = frozenset({ModelFailureKind.RATE_LIMIT, ModelFailureKind.USAGE_LIMIT})
_EXTRACTION_PROVIDER_FAULTS = frozenset(
    {ModelFailureKind.UNAVAILABLE, ModelFailureKind.REJECTED, ModelFailureKind.NOT_CONFIGURED}
)
# Exceptions re-raised unchanged by extraction boundaries so statement_parsing retry/fail-fast handlers act on them.
_PASSTHROUGH_ERRORS = (
    ExtractionError,
    LLMError,
    SQLAlchemyError,
    TimeoutError,
    ConnectionError,
    OSError,
    TypeError,
    KeyError,
    AttributeError,
)


MAX_ESCALATED_PAGES_PER_STATEMENT = 6
_CREDIT_CARD_BILLING_MARKERS: tuple[str, ...] = (
    "minimum payment",
    "credit limit",
    "available credit",
    "credit card statement",
    "card statement",
    "cardmember",
    "cardholder",
    "payment due date",
)
_CREDIT_CARD_DIRECTION_GUIDANCE = (
    "\n\nCredit card statement direction rule: purchases, charges, fees, and interest are ALWAYS "
    '"OUT" (spending that increases the balance owed), and payments, refunds, and credits are ALWAYS '
    '"IN" (money paid to the card that reduces the balance owed) — even when the statement prints '
    "purchases as positive (+) or unsigned and payments as negative (-) or CR.\n"
)
_WORKED_OUT_NOTE = (
    "An opening or closing balance that this file does not print is worked out from the balance beside its rows."
)
_ESCALATE_THINKING_CV: ContextVar[bool] = ContextVar("extraction_escalate_thinking", default=False)
_RETRY_ESCALATE_CV: ContextVar[bool] = ContextVar("extraction_retry_escalate", default=False)
_ESCALATED_PAGE_BUDGET_CV: ContextVar[list[int] | None] = ContextVar("extraction_escalated_page_budget", default=None)


def _consume_escalation_budget(budget: list[int] | None, pages: int) -> bool:
    if budget is None or pages <= 0 or budget[0] <= 0:
        return False
    budget[0] = max(0, budget[0] - pages)
    return True


def _institution_class(*, is_brokerage: bool) -> str:
    return "brokerage" if is_brokerage else "bank"


def _format_failed_currencies(per_currency_result: dict[str, Any], prefix: str) -> str:
    failed = [
        f"{r['currency']} (expected {r.get('expected_closing')}, got {r.get('actual_closing')})"
        for r in per_currency_result.get("per_currency", [])
        if not r.get("balance_valid")
    ]
    return f"{prefix}: {', '.join(failed)}" if failed else prefix


def _say_open_currencies(per_currency_result: dict[str, Any]) -> str:
    """One sentence for each currency of a bank file whose rows its printed balances do not explain."""
    said = [
        f"The {r['currency']} rows of this file lead to {r['expected_closing']}, but it prints {r['actual_closing']}. "
        "The difference is in the income statement as Unexplained on statements."
        if r.get("declared_balance")
        else f"This file prints no full balance for {r['currency']}: those rows count without one."
        for r in per_currency_result.get("per_currency", [])
        if not r.get("balance_valid")
    ]
    return " ".join(said)[:500] or "Per-currency balance self-check failed"


class ExtractionService(_MediaMixin, _CoerceMixin, _CsvMixin):
    """Service for extracting structured data from financial documents."""

    def __init__(self) -> None:
        self.api_key = settings.ai_api_key
        self.small_model = settings.small_model
        self.multimodal_model = settings.multimodal_model
        self.deduplication_service = DeduplicationService()
        self.last_run_diagnostics: dict[str, Any] | None = None
        self.last_slice_diagnostics: list[dict[str, Any]] = []
        self._active_modality: str | None = None
        self._active_page_count: int | None = None
        self._active_batch_count: int | None = None
        self._active_pass_durations_ms: list[int] = []
        self._active_balance_gap: Decimal | str | None = None
        self._diagnostics_sink: Callable[[dict[str, Any]], Awaitable[None]] | None = None
        self.last_caliber_observations: list[CaliberObservation] = []
        self.last_caliber_verdict: CaliberReconciliationVerdict | None = None

    @staticmethod
    def _looks_like_credit_card_pdf(
        file_content: bytes | None,
        *,
        filename: str | None = None,
        institution: str | None = None,
    ) -> bool:
        if is_credit_card_statement(institution=institution, filename=filename):
            return True
        if not file_content or not file_content.lstrip().startswith(b"%PDF"):
            return False
        try:
            import fitz

            with fitz.open(stream=file_content, filetype="pdf") as doc:
                if len(doc) == 0:
                    return False
                page1_text = doc[0].get_text().lower()
        except Exception:  # noqa: BLE001
            return False
        return any(marker in page1_text for marker in _CREDIT_CARD_BILLING_MARKERS)

    async def _emit_diagnostics(
        self,
        *,
        balance_gap: Decimal | str | None = None,
        failure_code: str | None = None,
    ) -> None:
        if balance_gap is not None:
            self._active_balance_gap = balance_gap
        resolved_gap = self._active_balance_gap if balance_gap is None else balance_gap
        self.last_run_diagnostics = build_redacted_diagnostics(
            modality=self._active_modality,
            page_count=self._active_page_count,
            batch_count=self._active_batch_count,
            pass_durations_ms=self._active_pass_durations_ms,
            balance_gap=resolved_gap,
            failure_code=failure_code,
        )
        sink = self._diagnostics_sink
        if sink is not None:
            await sink(self.last_run_diagnostics)

    async def _extract_csv_source(self, source: DocumentSource, *, institution: str | None) -> dict[str, Any]:
        if not source.content:
            raise ExtractionError("File content is required for CSV parsing")
        if not institution:
            raise ExtractionError("Institution is required for CSV parsing")
        return await self._parse_csv_content(source.content, institution)

    async def _extract_vision_source(
        self,
        source: DocumentSource,
        *,
        institution: str | None,
        file_type: str,
        user_id: UUID,
        hints: RunHints | None = None,
    ) -> tuple[list[AccountExtractionSlice], bool | None]:
        return await self._extract_with_balance_retry(
            file_content=source.content,
            institution=institution,
            file_type=file_type,
            file_url=source.url,
            filename=source.filename,
            user_id=user_id,
            hints=hints,
        )

    async def parse_document(
        self,
        source: DocumentSource,
        institution: str | None = None,
        *,
        user_id: UUID,
        file_type: str = "pdf",
        account_id: UUID | None = None,
        db: AsyncSession | None = None,
        hints: RunHints | None = None,
    ) -> StatementExtractionResult:
        """Parse document via AI vision or CSV parser into the primary immutable StatementExtractionResult."""
        results = await self.parse_documents(
            source,
            institution=institution,
            user_id=user_id,
            file_type=file_type,
            account_id=account_id,
            db=db,
            hints=hints,
        )
        return results[0]

    async def extract_document_slices(
        self,
        source: DocumentSource,
        institution: str | None = None,
        *,
        user_id: UUID,
        file_type: str = "pdf",
        hints: RunHints | None = None,
        on_diagnostics: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> tuple[list[AccountExtractionSlice], bool | None]:
        """Extract raw document slices via CSV parser or multimodal LLM without touching DB."""
        if not isinstance(source, DocumentSource):
            raise TypeError("parse_documents requires a DocumentSource")

        model = self.multimodal_model
        self.last_run_diagnostics = None
        self.last_slice_diagnostics = []
        self.last_caliber_observations = []
        self.last_caliber_verdict = None
        self._active_modality = (
            file_type
            if file_type == "csv"
            else ("image" if file_type in {"png", "jpg", "jpeg", "image"} else "pdf_vision")
        )
        self._active_page_count = None
        self._active_batch_count = None
        self._active_pass_durations_ms = []
        self._active_balance_gap = None
        self._diagnostics_sink = on_diagnostics
        logger.info(
            "Parsing document",
            institution=institution or "(auto-detect)",
            file_type=file_type,
            model=model,
            filename=source.filename,
        )

        try:
            if file_type == "csv":
                extracted = await self._extract_csv_source(source, institution=institution)
                return split_multi_account_extraction(extracted), None
            if file_type in PROMPT_FILE_TYPES:
                return await self._extract_vision_source(
                    source,
                    institution=institution,
                    file_type=file_type,
                    user_id=user_id,
                    hints=hints,
                )
            raise ExtractionError(f"Unsupported file type: {file_type}")
        except asyncio.CancelledError as e:
            self.last_run_diagnostics = build_redacted_diagnostics(
                modality=self._active_modality,
                page_count=self._active_page_count,
                batch_count=self._active_batch_count,
                pass_durations_ms=self._active_pass_durations_ms,
                balance_gap=self._active_balance_gap,
                failure_code=classify_run_failure_code(error_type=type(e).__name__, message=str(e)),
            )
            raise
        except Exception as e:
            self.last_run_diagnostics = build_redacted_diagnostics(
                modality=self._active_modality,
                page_count=self._active_page_count,
                batch_count=self._active_batch_count,
                pass_durations_ms=self._active_pass_durations_ms,
                balance_gap=self._active_balance_gap,
                failure_code=classify_run_failure_code(error_type=type(e).__name__, message=str(e)),
            )
            if isinstance(e, _PASSTHROUGH_ERRORS):
                raise
            logger.exception("Failed to parse document")
            raise ExtractionError(f"Failed to parse document: {e}") from e
        finally:
            self._diagnostics_sink = None

    async def materialize_extracted_slices(
        self,
        source: DocumentSource,
        slices: list[AccountExtractionSlice],
        *,
        split_meta_agreed: bool | None,
        institution: str | None = None,
        user_id: UUID,
        file_type: str = "pdf",
        account_id: UUID | None = None,
        db: AsyncSession | None = None,
    ) -> list[StatementExtractionResult]:
        """Validate, score, persist, and build immutable results for extracted slices."""
        file_path = source.path
        original_filename = source.filename
        display_filename = original_filename or (file_path.name if file_path else None)
        model = self.multimodal_model
        self.last_slice_diagnostics = []
        try:
            results: list[StatementExtractionResult] = []
            for idx, slice_obj in enumerate(slices):
                results.append(
                    await self._parse_single_statement_payload(
                        slice_obj=slice_obj,
                        split_meta_agreed=split_meta_agreed,
                        source=source,
                        institution=institution,
                        user_id=user_id,
                        file_type=file_type,
                        account_id=account_id if idx == 0 else None,
                        model=model,
                        file_path=file_path,
                        display_filename=display_filename,
                        db=db,
                    )
                )
            if self.last_slice_diagnostics:
                self.last_run_diagnostics = self.last_slice_diagnostics[0]
            return results
        except Exception as e:
            if isinstance(e, _PASSTHROUGH_ERRORS):
                raise
            logger.exception("Failed to parse document")
            raise ExtractionError(f"Failed to parse document: {e}") from e

    async def parse_documents(
        self,
        source: DocumentSource,
        institution: str | None = None,
        *,
        user_id: UUID,
        file_type: str = "pdf",
        account_id: UUID | None = None,
        db: AsyncSession | None = None,
        hints: RunHints | None = None,
    ) -> list[StatementExtractionResult]:
        """Parse a document into 1..N immutable StatementExtractionResult values (splitting multi-account PDFs)."""
        slices, split_meta_agreed = await self.extract_document_slices(
            source,
            institution=institution,
            user_id=user_id,
            file_type=file_type,
            hints=hints,
        )
        return await self.materialize_extracted_slices(
            source,
            slices,
            split_meta_agreed=split_meta_agreed,
            institution=institution,
            user_id=user_id,
            file_type=file_type,
            account_id=account_id,
            db=db,
        )

    async def _parse_single_statement_payload(
        self,
        *,
        slice_obj: AccountExtractionSlice,
        split_meta_agreed: bool | None,
        source: DocumentSource,
        institution: str | None,
        user_id: UUID,
        file_type: str,
        account_id: UUID | None,
        model: str,
        file_path: Path | None,
        display_filename: str | None,
        db: AsyncSession | None,
    ) -> StatementExtractionResult:
        try:
            extracted = slice_obj.payload
            sub_account_key = slice_obj.sub_account_key
            if slice_obj.analysis.directions_repaired:
                # The model direction of these rows contradicted the printed running balance (#2987).
                logger.warning(
                    "statement.extraction.directions_repaired",
                    row_count=len(extracted.get("transactions") or []),
                    repaired_count=slice_obj.analysis.directions_repaired,
                )
            # A source without an institution keeps its rows. The institution is a missing fact for the reviewer.
            stated_institution = institution or extracted.get("institution")
            final_institution = stated_institution if str(stated_institution or "").strip() else None
            is_brokerage_payload = looks_like_brokerage_payload(
                extracted, filename=display_filename, institution=final_institution
            )
            left_out: list[str] = []
            brokerage_positions = (
                parse_brokerage_positions(
                    extracted, filename=display_filename, institution=final_institution, left_out=left_out
                )
                if is_brokerage_payload
                else []
            )
            evidence_type = statement_evidence_type(
                is_brokerage=is_brokerage_payload, provider_payload=extracted, positions=brokerage_positions
            )
            is_position_snapshot = is_brokerage_payload and evidence_type is StatementEvidenceType.POSITION_SNAPSHOT
            # A source without an institution keeps its rows as PARSED with `institution` flagged as a missing fact (#3167).

            resolved_file_hash = source.content_hash
            statement_payload = extracted.get("statement")
            nested_currency = statement_payload.get("currency") if isinstance(statement_payload, dict) else None
            raw_statement_currency = extracted.get("currency") or nested_currency
            statement_currency = normalize_currency_code(raw_statement_currency)
            resolved_period_start = self._safe_optional_date(extracted.get("period_start"))
            resolved_period_end = self._safe_optional_date(extracted.get("period_end"))
            if evidence_type is StatementEvidenceType.POSITION_SNAPSHOT and (
                resolved_period_start is None or resolved_period_end is None
            ):
                snapshot_dates = {pos.snapshot_date for pos in brokerage_positions if pos.snapshot_date is not None}
                if len(snapshot_dates) == 1:
                    resolved_period_start = resolved_period_end = next(iter(snapshot_dates))

            opening_balance_dec = self._safe_decimal(extracted.get("opening_balance"))
            closing_balance_dec = self._safe_decimal(extracted.get("closing_balance"))
            is_credit_card_doc = not is_brokerage_payload and self._looks_like_credit_card_pdf(
                source.content,
                filename=display_filename,
                institution=final_institution,
            )
            sanitized_account_last4 = sanitize_account_last4(extracted.get("account_last4"))
            statement = StatementSummary(
                user_id=user_id,
                account_id=account_id,
                file_hash=resolved_file_hash,
                sub_account_key=sub_account_key,
                institution=final_institution,
                account_last4=sanitized_account_last4,
                currency=statement_currency,
                period_start=resolved_period_start,
                period_end=resolved_period_end,
                opening_balance=opening_balance_dec,
                closing_balance=closing_balance_dec,
                extraction_metadata=None,
            )

            bank_balances, currency_balances_value, per_currency_invalid_note = self._compute_per_currency_balances(
                extracted=extracted,
                statement=statement,
                is_brokerage_payload=is_brokerage_payload,
                filename=display_filename,
                institution=final_institution,
            )
            if currency_balances_value is not None:
                statement.currency_balances = currency_balances_value
            notes = left_out
            worked_out = extracted.get("balance_source") == WORKED_OUT_BALANCES
            if worked_out:
                notes.insert(0, _WORKED_OUT_NOTE)
            if is_position_snapshot:
                per_currency_invalid_note = None
                notes += self._keep_only_cash(statement, extracted.get("transactions") or [], brokerage_positions)

            balance_result = evaluate_statement_balance(
                opening=statement.opening_balance,
                closing=statement.closing_balance,
                currency=statement_currency,
                currency_balances=None,
                transactions=extracted.get("transactions", []) or [],
            )
            is_valid = bool(balance_result["balance_valid"])
            effective_balance_result = balance_result
            if per_currency_invalid_note is not None:
                is_valid = False
            elif bank_balances is not None:
                is_valid = True
                effective_balance_result = {
                    **balance_result,
                    "balance_valid": True,
                    "balance_proof_available": True,
                    "difference": "0.00",
                    "notes": None,
                }
            csv_balance_missing = extracted.get("balance_source") == "missing_from_csv_export"
            csv_balance_declared = extracted.get("balance_source") == "declared_in_csv_export"
            balance_evaluable = balance_is_evaluable(
                statement.opening_balance, statement.closing_balance, bank_balances
            )

            caliber_verdict = self.last_caliber_verdict
            allow_auto_create_custody = (
                is_position_snapshot and (caliber_verdict is None or caliber_verdict.agreed)
            ) or (
                (not balance_evaluable or (is_valid and per_currency_invalid_note is None))
                and (caliber_verdict is None or caliber_verdict.agreed)
            )
            listing = self._listing_of_reading(statement, extracted, raw_statement_currency)
            custody_account_type = custody_account_type_for_statement(
                institution=final_institution,
                filename=display_filename,
                opening_balance=opening_balance_dec,
                closing_balance=closing_balance_dec,
                is_credit_card=is_credit_card_doc,
                listing=None if is_brokerage_payload else listing,
            )
            account_id, sanitized_account_last4, bank_allocation = await self._resolve_bank_account_binding(
                db=db,
                user_id=user_id,
                account_id=account_id,
                institution=final_institution,
                statement_currency=statement_currency,
                sanitized_account_last4=sanitized_account_last4,
                is_brokerage_payload=is_position_snapshot,
                account_type=custody_account_type,
                allow_create=allow_auto_create_custody,
                listing=listing,
            )
            statement.account_id = account_id
            statement.account_last4 = sanitized_account_last4

            def _build_rows(resolved_account_id: UUID | None) -> tuple[list[ExtractedTransactionRow], Decimal]:
                rows: list[ExtractedTransactionRow] = []
                total_net = Decimal("0.00")
                counts: dict[tuple, int] = {}
                scope = (
                    f"account:{resolved_account_id}"
                    if resolved_account_id is not None
                    else f"source:{source.content_hash}"
                )
                for txn in extracted.get("transactions", []):
                    built = self._build_transaction_row(
                        txn=txn,
                        evidence_type=evidence_type,
                        filename=display_filename or "unknown",
                        raw_statement_currency=raw_statement_currency,
                        user_id=user_id,
                        occurrence_counts=counts,
                        custody_scope=scope,
                    )
                    if built is not None:
                        transaction, signed_delta = built
                        total_net += signed_delta
                        rows.append(transaction)
                return rows, total_net

            transactions, net_transactions = _build_rows(account_id)

            institution_class = _institution_class(is_brokerage=is_brokerage_payload)
            within_doc_collapse = count_within_document_dedup_collapse([t.dedup_hash for t in transactions])
            if within_doc_collapse > 0:
                logger.warning(
                    "Within-document dedup collapse detected (defense-in-depth, #1254 class)",
                    extracted_rows=len(transactions),
                    distinct_hashes=len(transactions) - within_doc_collapse,
                    collapsed_rows=within_doc_collapse,
                    is_brokerage=is_brokerage_payload,
                    statement_file=display_filename or "unknown",
                )
                record_financial_invariant_violation(
                    kind="dedup_within_doc_collapse", institution_class=institution_class
                )
                if bank_allocation is not None and bank_allocation.binding_created and db is not None:
                    await release_rejected_custody(db, bank_allocation)
                    if bank_allocation.account_created:
                        account_id = None
                        statement.account_id = None
                        transactions, net_transactions = _build_rows(None)

            source_fact_gaps = StatementExtractionResult.required_fact_kinds(
                evidence_type=evidence_type,
                has_institution=final_institution is not None,
                period_start=resolved_period_start,
                period_end=resolved_period_end,
                has_statement_currency=statement_currency is not None or bool(statement.currency_balances),
                has_balances=bool(statement.currency_balances)
                or (statement.currency is not None and balance_evaluable),
                has_positions=bool(brokerage_positions),
                has_unresolved_transaction_currency=any(t.currency_unresolved for t in transactions),
            )
            source_review_reason = (
                f"Source is missing required facts: {', '.join(StatementExtractionResult.required_fact_labels(source_fact_gaps))}"
                if source_fact_gaps
                else None
            )
            # A currency, a period and balances that a file does not print have their own sentence on the page.
            said = {"period", "balances", "statement_currency"}
            if "statement_currency" in source_fact_gaps:
                said.add("transaction_currency")  # The base currency is the rows' currency too.
            unsaid = [gap for gap in source_fact_gaps if gap not in said]
            to_say = (
                f"Source is missing required facts: {', '.join(StatementExtractionResult.required_fact_labels(tuple(unsaid)))}"
                if unsaid
                else None
            )

            source_verified: bool | None = None
            if file_type == "csv":
                source_verified = csv_balance_declared and not csv_balance_missing
            elif caliber_verdict is not None and (not is_position_snapshot or not caliber_verdict.agreed):
                source_verified = caliber_verdict.agreed
                if not caliber_verdict.agreed:
                    record_financial_invariant_violation(
                        kind="caliber_discrepancy", institution_class=institution_class
                    )
                    caliber_reason = "; ".join(caliber_verdict.review_reasons) or (
                        "Two independent readings of the file disagree"
                    )
                    source_review_reason = (
                        f"{source_review_reason}; {caliber_reason}" if source_review_reason else caliber_reason
                    )
                    # The two readings are compared before a balance is worked out, so they miss it.
                    if balance_evaluable and not worked_out:
                        to_say = f"{to_say}; {caliber_reason}" if to_say else caliber_reason
            breakdown = compute_confidence_breakdown(
                extracted,
                {
                    **effective_balance_result,
                    "balance_valid": is_valid if balance_evaluable else False,
                    "balance_proof_available": balance_evaluable and not worked_out,
                    "notes": source_review_reason or effective_balance_result.get("notes"),
                },
                is_brokerage=is_brokerage_payload,
                effective_txn_count=len(transactions),
                source_verified=source_verified,
                split_meta_agreed=split_meta_agreed,
                has_source_fact_gaps=bool(source_fact_gaps) or csv_balance_missing,
                has_source_review_reason=source_review_reason is not None,
            )

            confidence = breakdown.score
            # It is booked after this, by the run that follows.
            status = BankStatementStatus.PARSED

            # A worked-out balance comes from the rows that it would check: it can show a break and proves nothing.
            no_proof = not balance_evaluable or (worked_out and is_valid)
            statement.balance_validated = None if (no_proof and per_currency_invalid_note is None) else is_valid

            prints_balances = balance_evaluable or bool(statement.currency_balances)
            if not transactions and not brokerage_positions and not prints_balances:
                statement.validation_error = (
                    "Document appears to contain no transactions or holdings in recognizable format."
                )
            elif per_currency_invalid_note is not None:
                statement.validation_error = per_currency_invalid_note
            elif not is_valid and balance_evaluable:
                statement.validation_error = (
                    f"The rows of this file lead to {balance_result['expected_closing']}, but it prints "
                    f"{balance_result['actual_closing']}. The difference is in the income statement as "
                    "Unexplained on statements."
                )
            elif not prints_balances and not is_position_snapshot:
                statement.validation_error = "; ".join(
                    filter(
                        None,
                        [
                            "This file prints no opening and closing balance. Its account counts from its rows "
                            "and from what you type.",
                            to_say,
                        ],
                    )
                )
            elif to_say is not None:
                statement.validation_error = to_say

            if notes:
                statement.validation_error = "; ".join(filter(None, [statement.validation_error, *notes]))[:500]

            if within_doc_collapse > 0:
                statement.balance_validated = False
                confidence = min(confidence, UNVERIFIED_SOURCE_SCORE_CAP)
                collapse_msg = "Two rows of this file have the same identity."
                statement.validation_error = (
                    f"{collapse_msg} ({statement.validation_error})" if statement.validation_error else collapse_msg
                )

            statement.confidence_score = confidence
            statement.status = status

            if not is_valid and per_currency_invalid_note is None and not csv_balance_missing:
                record_financial_invariant_violation(kind="balance_mismatch", institution_class=institution_class)
                chain_break = detect_balance_chain_break(
                    extracted.get("transactions", []) or [], opening_balance=statement.opening_balance
                )
                if chain_break is not None:
                    logger.warning(
                        "Running-balance chain break detected",
                        break_index=chain_break.index,
                        delta=str(chain_break.delta),
                        statement_file=display_filename or "unknown",
                    )
                    record_financial_invariant_violation(kind="chain_break", institution_class=institution_class)

            try:
                extraction_result = build_statement_extraction_result(
                    source=source,
                    file_type=file_type,
                    statement=statement,
                    transactions=transactions,
                    provider_payload=extracted,
                    model=model,
                    provider=settings.ai_provider,
                    method=(
                        ExtractionMethod(extracted.get("extraction_method", "live_llm"))
                        if file_type == "csv"
                        else ExtractionMethod.LIVE_LLM
                    ),
                    is_brokerage=is_brokerage_payload,
                    evidence_type=evidence_type,
                    positions=brokerage_positions,
                )
            except (TypeError, ValueError) as exc:
                raise ExtractionError(f"Incomplete statement extraction result: {exc}") from exc
            result_metadata: dict[str, Any] = {
                "is_brokerage": bool(is_brokerage_payload),
                "result_id": str(extraction_result.result_id),
            }
            if caliber_verdict is not None:
                result_metadata["caliber_reconciliation"] = caliber_verdict.to_metadata_dict()
            statement.extraction_metadata = result_metadata
            diag_gap = balance_result.get("difference")
            suspect_row_indices: list[int] = []
            if not is_valid and diag_gap is not None:
                try:
                    gap_dec = Decimal(str(diag_gap))
                    if gap_dec != Decimal("0"):
                        suspect_row_indices = [
                            i + 1 for i in balance_gap_suspect_rows([t.amount for t in transactions], gap_dec)
                        ]
                except (InvalidOperation, ValueError, TypeError):
                    suspect_row_indices = []
            slice_issue_codes = classify_statement_issue_codes(
                missing_facts=source_fact_gaps,
                balance_validated=statement.balance_validated,
                has_account=statement.account_id is not None,
                validation_error=statement.validation_error,
                rows_not_in_text=(),
                closing_not_in_text=False,
                opening_not_in_text=False,
                unverifiable_text_layer=source_verified is False,
            )
            self.last_slice_diagnostics.append(
                build_redacted_diagnostics(
                    modality=self._active_modality or file_type,
                    page_count=self._active_page_count,
                    batch_count=self._active_batch_count,
                    pass_durations_ms=self._active_pass_durations_ms,
                    expected_closing=statement.closing_balance,
                    calculated_closing=balance_result.get("expected_closing"),
                    balance_gap=diag_gap,
                    suspect_row_indices=suspect_row_indices,
                    rows_not_in_text_indices=(),
                    issue_codes=slice_issue_codes,
                    failure_code=None,
                )
            )

            logger.info(
                "Parsing validation completed",
                status=status,
                confidence=confidence,
                is_balanced=is_valid,
                tx_count=len(transactions),
            )

            if db:
                await dual_write_layer2(
                    db=db,
                    user_id=user_id,
                    statement=statement,
                    transactions=transactions,
                    file_path=file_path,
                    original_filename=display_filename or "unknown",
                    document_type=(
                        DocumentType.BROKERAGE_STATEMENT if is_brokerage_payload else DocumentType.BANK_STATEMENT
                    ),
                    extraction_metadata=result_metadata,
                    envelope_only=False,
                    new_result_payload=extraction_result.to_payload(),
                )

            return extraction_result

        except Exception as e:
            if isinstance(e, _PASSTHROUGH_ERRORS):
                raise
            logger.exception("Failed to parse document")
            raise ExtractionError(f"Failed to parse document: {e}") from e

    def _keep_only_cash(
        self,
        statement: StatementSummary,
        rows: list[dict[str, Any]],
        positions: list[BrokeragePositionSnapshot],
    ) -> list[str]:
        """Take from a file with holdings the balances that are not cash, and say which."""
        ladders = statement.currency_balances or [
            {
                "currency": statement.currency,
                "opening": statement.opening_balance,
                "closing": statement.closing_balance,
            }
        ]
        refused: dict[str | None, str] = {}
        for ladder in ladders:
            currency = ladder["currency"]
            moved = Decimal("0")
            for txn in rows:
                amount = self._safe_decimal(txn.get("amount"))
                if amount is not None and (txn.get("currency") or statement.currency or "").upper() == currency:
                    amount, direction = normalize_amount_direction(amount, txn.get("direction"))
                    moved += amount if direction == "IN" else -amount
            note = printed_balance_not_cash(
                currency or "",
                self._safe_decimal(ladder["opening"]),
                self._safe_decimal(ladder["closing"]),
                moved=moved,
                holdings=[position.market_value for position in positions if position.currency == currency],
            )
            if note:
                refused[currency] = note
        if statement.currency in refused:
            statement.opening_balance = statement.closing_balance = None
        if statement.currency_balances:
            kept = [ladder for ladder in statement.currency_balances if ladder["currency"] not in refused]
            statement.currency_balances = kept or None
        return list(refused.values())

    def _listing_of_reading(
        self, statement: StatementSummary, extracted: dict[str, Any], raw_statement_currency: str | None
    ) -> Listing | None:
        """What the file shows of its account, as ``base/account_of_history`` compares it. ``None``: not all of it."""
        start, end, opening, closing = (
            statement.period_start,
            statement.period_end,
            statement.opening_balance,
            statement.closing_balance,
        )
        if start is None or end is None or opening is None or closing is None:
            return None
        rows = []
        for txn in extracted.get("transactions") or []:
            on, amount = _tolerant_parse_date(str(txn.get("date"))), self._safe_decimal(txn.get("amount"))
            if on is None or amount is None:
                return None
            if resolve_ingest_currency(txn.get("currency"), raw_statement_currency).code == statement.currency:
                amount, direction = normalize_amount_direction(amount, txn.get("direction"))
                rows.append(ListedRow(uuid4(), on, amount if direction == "IN" else -amount))
        return Listing(uuid4(), start, end, opening, closing, tuple(rows))

    async def _resolve_bank_account_binding(
        self,
        *,
        db: AsyncSession | None,
        user_id: UUID,
        account_id: UUID | None,
        institution: str | None,
        statement_currency: str | None,
        sanitized_account_last4: str | None,
        is_brokerage_payload: bool,
        account_type: AccountType = AccountType.ASSET,
        allow_create: bool = True,
        listing: Listing | None = None,
    ) -> tuple[UUID | None, str | None, BankCustodyAllocation | None]:
        bank_allocation = None
        if db is not None and account_id is not None and not is_brokerage_payload:
            await validate_custody_account(db, user_id=user_id, account_id=account_id, currency=statement_currency)
        if db is not None and not is_brokerage_payload and institution and statement_currency:
            if sanitized_account_last4:

                async def account_that_goes_on() -> UUID | None:
                    return listing and await unnumbered_account_that_goes_on(
                        db, user_id=user_id, institution=institution, currency=statement_currency, listing=listing
                    )

                try:
                    bank_allocation = await resolve_bank_custody(
                        db,
                        user_id=user_id,
                        institution=institution,
                        account_last4=sanitized_account_last4,
                        currency=statement_currency,
                        account_id=account_id,
                        create_if_missing=allow_create,
                        account_type=account_type,
                        account_that_goes_on=account_that_goes_on,
                    )
                    account_id = bank_allocation.account.id
                except CustodyBindingNotEstablishedError:
                    if not allow_create:
                        return account_id, sanitized_account_last4, None
                    raise
        return account_id, sanitized_account_last4, bank_allocation

    def _compute_per_currency_balances(
        self,
        *,
        extracted: dict[str, Any],
        statement: StatementSummary,
        is_brokerage_payload: bool,
        filename: str | None,
        institution: str | None,
    ) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None, str | None]:
        _ = statement
        per_currency_invalid_note: str | None = None
        currency_balances_value: list[dict[str, Any]] | None = None
        institution_class = _institution_class(is_brokerage=is_brokerage_payload)

        if is_brokerage_payload:
            brokerage_balances = brokerage_currency_balances(extracted, filename=filename, institution=institution)
            if brokerage_balances:
                per_currency_result = validate_balance_per_currency(
                    {"balances": brokerage_balances, "transactions": []}
                )
                if not per_currency_result["balance_valid"]:
                    per_currency_invalid_note = _format_failed_currencies(
                        per_currency_result, "Per-currency NAV self-check failed"
                    )
                    logger.warning(
                        "Per-currency brokerage NAV failed self-check",
                        per_currency=per_currency_result["per_currency"],
                    )
                    record_financial_invariant_violation(kind="per_currency_nav", institution_class=institution_class)
                currency_balances_value = [
                    {
                        "currency": bucket["currency"],
                        "opening": str(bucket["opening"]),
                        "closing": str(bucket["closing"]),
                    }
                    for bucket in brokerage_balances
                ]
            return None, currency_balances_value, per_currency_invalid_note

        bank_balances = None
        try:
            bank_balances = bank_currency_balances(extracted)
        except (ValueError, InvalidOperation, TypeError) as exc:
            per_currency_invalid_note = f"Per-currency balances could not be parsed: {exc}"
            record_financial_invariant_violation(kind="per_currency_balance", institution_class=institution_class)
        if bank_balances:
            bank_per_currency = validate_balance_per_currency(
                {"balances": bank_balances, "transactions": extracted.get("transactions", [])}
            )
            if not bank_per_currency["balance_valid"]:
                per_currency_invalid_note = _say_open_currencies(bank_per_currency)
                record_financial_invariant_violation(kind="per_currency_balance", institution_class=institution_class)
            currency_balances_value = bank_balances
        return bank_balances, currency_balances_value, per_currency_invalid_note

    def _build_transaction_row(
        self,
        *,
        txn: dict[str, Any],
        evidence_type: StatementEvidenceType,
        filename: str | None,
        raw_statement_currency: str | None,
        user_id: UUID,
        occurrence_counts: dict[tuple, int],
        custody_scope: str,
    ) -> tuple[ExtractedTransactionRow, Decimal] | None:
        if not txn.get("date") or txn.get("amount") is None:
            if evidence_type is StatementEvidenceType.POSITION_SNAPSHOT:
                logger.info("Skipping non-bank transaction row in brokerage payload", filename=filename)
                return None
            raise ExtractionError("Transaction missing required fields: date or amount")

        parsed_date = _tolerant_parse_date(str(txn["date"]))
        if parsed_date is None:
            raise ExtractionError(
                "Transaction date could not be parsed. No partial transaction set was imported; "
                "run the extraction again or compare with the original file."
            )

        try:
            amount = Decimal(str(txn["amount"]))
        except (ValueError, TypeError, InvalidOperation) as exc:
            if evidence_type is StatementEvidenceType.POSITION_SNAPSHOT:
                logger.info("Skipping brokerage transaction row with non-bank amount", filename=filename)
                return None
            raise ExtractionError(f"Invalid transaction amount: {txn.get('amount')}") from exc

        amount, direction = normalize_amount_direction(amount, txn.get("direction"))
        if amount == Decimal("0"):
            logger.info("Skipping zero-amount informational statement row", filename=filename)
            return None
        resolved_currency = resolve_ingest_currency(txn.get("currency"), raw_statement_currency)
        txn_currency = resolved_currency.code
        txn_balance_after = self._safe_decimal(txn.get("balance_after"))
        txn_direction = TransactionDirection.IN if direction == "IN" else TransactionDirection.OUT
        raw_description = txn.get("description")
        txn_description = str(raw_description) if raw_description is not None else ""
        if not txn_description.strip():
            txn_description = "Unknown"
        txn_reference = txn.get("reference")

        occ_key = (
            parsed_date,
            _decimal_key(amount),
            txn_direction.value,
            txn_description.strip().lower(),
            txn_reference or "",
            txn_currency,
            _decimal_key(txn_balance_after) if txn_balance_after is not None else "",
        )
        occurrence_index = occurrence_counts.get(occ_key, 0)
        occurrence_counts[occ_key] = occurrence_index + 1

        dedup_hash = self.deduplication_service.calculate_transaction_hash(
            user_id,
            parsed_date,
            amount,
            txn_direction,
            txn_description,
            reference=txn_reference,
            balance_after=txn_balance_after,
            occurrence_index=occurrence_index,
            currency=txn_currency,
            custody_scope=custody_scope,
        )
        transaction = ExtractedTransactionRow(
            user_id=user_id,
            txn_date=parsed_date,
            amount=amount,
            direction=txn_direction.value,
            description=txn_description,
            reference=txn_reference,
            currency=txn_currency,
            currency_unresolved=resolved_currency.unresolved,
            balance_after=txn_balance_after,
            occurrence_index=occurrence_index,
            dedup_hash=dedup_hash,
            custody_scope=custody_scope,
        )
        return transaction, (amount if direction == "IN" else -amount)

    async def _extract_with_balance_retry(
        self,
        *,
        file_content: bytes | None,
        institution: str | None,
        file_type: str,
        file_url: str | None,
        filename: str | None,
        user_id: UUID | None = None,
        hints: RunHints | None = None,
    ) -> tuple[list[AccountExtractionSlice], bool | None]:
        max_attempts = max(1, settings.ai_extract_max_attempts)
        base_seed = settings.ai_json_seed
        best: tuple[list[AccountExtractionSlice], bool | None] | None = None
        best_score: PassScore | None = None
        best_findings: list[Finding] = []
        best_caliber_observations: list[CaliberObservation] = []
        best_caliber_verdict: CaliberReconciliationVerdict | None = None
        last_error: Exception | None = None
        last_pass_error: Exception | None = None  # the error of the last pass; None when the last pass completed
        extract_overridden = (
            type(self).extract_financial_data is not _ORIGINAL_EXTRACT_FINANCIAL_DATA
            or "extract_financial_data" in self.__dict__
        )
        # The check results of the last pass. The next pass sends them to the model.
        feedback = ""
        is_credit_card = self._looks_like_credit_card_pdf(file_content, filename=filename, institution=institution)
        retry_started = time.monotonic()
        parse_deadline = PARSE_DEADLINE_CV.get()
        budget_token = _ESCALATED_PAGE_BUDGET_CV.set([MAX_ESCALATED_PAGES_PER_STATEMENT])
        try:
            for attempt in range(max_attempts):
                if attempt > 0 and best is not None and (time.monotonic() - retry_started) >= 110.0:
                    break
                # The supervisor cancels the whole parse at its deadline and the parse then starts again at the first
                # pass. A later pass only improves a pass that is kept, so it gets the time that is left, not more.
                pass_ends_at: float | None = None
                pass_time_left: float | None = None
                if attempt > 0 and best is not None and parse_deadline is not None:
                    pass_ends_at = parse_deadline - _PARSE_DEADLINE_MARGIN_SECONDS
                    pass_time_left = pass_ends_at - time.monotonic()
                    if pass_time_left <= 0:
                        break
                seed_override = base_seed + attempt if base_seed is not None and attempt > 0 else None
                self.last_caliber_observations = []
                self.last_caliber_verdict = None
                retry_token = _RETRY_ESCALATE_CV.set(attempt > 0)
                batch_size_token = (
                    _PDF_BATCH_SIZE_OVERRIDE_CV.set(2)
                    if attempt >= 2 and file_type == "pdf" and not extract_overridden
                    else None
                )
                with bind_log_context(extract_attempt=attempt + 1):
                    try:
                        if extract_overridden:
                            raw_extracted = await asyncio.wait_for(
                                self.extract_financial_data(
                                    file_content=file_content,
                                    institution=institution,
                                    file_type=file_type,
                                    file_url=file_url,
                                    seed_override=seed_override,
                                    filename=filename,
                                    user_id=user_id,
                                    hints=hints,
                                    feedback=feedback,
                                ),
                                pass_time_left,
                            )
                            split_meta_agreed: bool | None = None
                        else:
                            raw_extracted, split_meta_agreed = await asyncio.wait_for(
                                self._extract_financial_data_with_meta(
                                    file_content=file_content,
                                    institution=institution,
                                    file_type=file_type,
                                    file_url=file_url,
                                    seed_override=seed_override,
                                    filename=filename,
                                    user_id=user_id,
                                    split_single_batch=True,
                                    hints=hints,
                                    feedback=feedback,
                                ),
                                pass_time_left,
                            )
                        slices = split_multi_account_extraction(raw_extracted, is_credit_card=is_credit_card)
                        readings = [s.payload for s in slices]
                        findings = document_findings(readings, institution_given=bool(institution))
                        if (
                            self.last_caliber_verdict is not None
                            and self.last_caliber_verdict.should_retry_full_extraction
                            and not any(f.code is FindingCode.BALANCE_MISMATCH for f in findings)
                        ):
                            findings.append(
                                Finding(
                                    FindingCode.BALANCE_MISMATCH,
                                    "; ".join(self.last_caliber_verdict.review_reasons)
                                    or "Multi-caliber reconciliation disagreed on statement totals or line items.",
                                )
                            )
                        score = score_pass(readings, findings)
                    except TimeoutError as exc:
                        # Only the time left for a later pass ends it here; any other timeout is a bug and ends the loop.
                        if pass_ends_at is None or time.monotonic() < pass_ends_at:
                            raise
                        logger.warning(
                            "Later extraction pass ran out of parse time",
                            attempt=attempt + 1,
                            max_attempts=max_attempts,
                            seconds_allowed=round(pass_time_left or 0.0, 1),
                        )
                        last_error = last_pass_error = exc
                        await self._emit_diagnostics()
                        continue
                    except _PASS_FAILURES as exc:
                        if best is None and isinstance(exc, DuplicateCurrencyError):
                            if attempt + 1 < max_attempts:
                                last_error = last_pass_error = exc
                                feedback = check_feedback_block(
                                    [
                                        Finding(
                                            FindingCode.BALANCE_MISMATCH,
                                            f"The previous answer listed multiple balances in {exc.currency} (several "
                                            f'accounts in one PDF). Return top-level "accounts": [{{"account_last4": '
                                            f'"1234", "currency": "{exc.currency}", "opening_balance": "...", '
                                            f'"closing_balance": "...", "transactions": [...]}}] with one object per '
                                            f'distinct account instead of repeating {exc.currency} in "balances".',
                                        )
                                    ]
                                )
                                await self._emit_diagnostics()
                                continue
                            raise ExtractionError(
                                f"This statement lists several balances in {exc.currency}, usually several accounts in "
                                "one PDF. Upload one account per file."
                            ) from exc
                        if best is None and (
                            isinstance(exc, LLMError)
                            or not isinstance(exc, (ExtractionError, ValueError, ArithmeticError))
                        ):
                            raise
                        logger.warning(
                            "Extraction pass failed",
                            attempt=attempt + 1,
                            max_attempts=max_attempts,
                            error_type=type(exc).__name__,
                            error=str(exc)[:300],
                        )
                        last_error = last_pass_error = exc
                        await self._emit_diagnostics()
                        continue
                    finally:
                        _RETRY_ESCALATE_CV.reset(retry_token)
                        if batch_size_token is not None:
                            _PDF_BATCH_SIZE_OVERRIDE_CV.reset(batch_size_token)
                current_parse = (slices, split_meta_agreed)
                last_pass_error = None

                logger.info(
                    "statement.extraction.pass_checked",
                    attempt=attempt + 1,
                    max_attempts=max_attempts,
                    finding_codes=[finding.code.value for finding in findings],
                )
                if best is None or best_score is None or replaces(score, best_score):
                    best, best_score, best_findings, improved = current_parse, score, findings, True
                    best_caliber_observations = list(self.last_caliber_observations)
                    best_caliber_verdict = self.last_caliber_verdict
                else:
                    improved = False
                await self._emit_diagnostics(balance_gap=best_score.gap if best_score.evaluable else None)
                if not best_findings:
                    self.last_caliber_observations = best_caliber_observations
                    self.last_caliber_verdict = best_caliber_verdict
                    return best
                if (best is not None and (time.monotonic() - retry_started) >= 110.0) or (
                    not improved and not best_score.balance_fails
                ):
                    break
                feedback = check_feedback_block(best_findings)

            if best is not None and best_score is not None:
                self.last_caliber_observations = best_caliber_observations
                self.last_caliber_verdict = best_caliber_verdict
                if max_attempts > 1:
                    logger.info(
                        "Checks did not pass after re-extract; keeping the best pass",
                        attempts=max_attempts,
                        ended_on_failure=last_pass_error is not None,
                        failed_pass=type(last_pass_error).__name__ if last_pass_error is not None else None,
                        finding_count=best_score.finding_count,
                        best_difference=str(best_score.gap),
                        rows=best_score.rows,
                    )
                return best
            raise last_error or ExtractionError("Extraction failed after all retries")
        finally:
            _ESCALATED_PAGE_BUDGET_CV.reset(budget_token)

    async def _extract_json_with_model(
        self,
        messages: list[dict[str, Any]],
        model: str,
        seed_override: int | None = None,
        user_id: UUID | None = None,
        *,
        escalate: bool | None = None,
    ) -> dict[str, Any]:
        from src.observability import ErrorIds

        def failed(kind: str, detail: str) -> ExtractionError:
            logger.error(
                "Extraction model call failed",
                error_id=ErrorIds.EXTRACTION_ALL_MODELS_FAILED,
                model=model,
                failure_kind=kind,
            )
            return ExtractionError(f"Extraction failed ({kind}): {detail}")

        use_high = _ESCALATE_THINKING_CV.get() if escalate is None else escalate
        resolved_seed = seed_override if seed_override is not None else settings.ai_json_seed
        decoding = (
            DecodingSpec(
                decoding_version="extraction.statement.high.v1",
                thinking="high",
                seed=resolved_seed,
                max_tokens=JSON_MAX_TOKENS,
                timeout=max(EXTRACTION_TIMEOUT_SECONDS, 120.0),
            )
            if use_high
            else DecodingSpec(
                decoding_version="extraction.statement.v1",
                thinking=False,
                temperature=0.0,
                seed=resolved_seed,
                max_tokens=JSON_MAX_TOKENS,
                timeout=EXTRACTION_TIMEOUT_SECONDS,
            )
        )

        try:
            logger.info("Attempting AI extraction (streaming)", model=model, escalated_thinking=use_high)
            content = await complete_text(
                CallSite.EXTRACTION_STATEMENT,
                "multimodal",
                messages[-1]["content"],
                model=model,
                decoding=decoding,
                extra_body=None if use_high else {"do_sample": False},
                max_attempts=2,
            )
            if not content or not content.strip():
                logger.error("AI returned empty response", error_id=ErrorIds.EXTRACTION_EMPTY_RESPONSE, model=model)
                raise failed(
                    "empty_response", f"Model {model} returned empty response. Please retry with a different model."
                )

            try:
                parsed = json.loads(content)
                if not isinstance(parsed, dict):
                    raise ExtractionError("AI response must be a strict JSON object (no arrays).")
                logger.info("AI extraction successful (streaming)", model=model)
                return parsed
            except (
                json.JSONDecodeError,
                RecursionError,
            ) as e:  # nesting of 100000 brackets is a reply that cannot be read
                repaired = self._repair_json_object(content)
                if repaired is not None:
                    try:
                        parsed = json.loads(repaired)
                        if isinstance(parsed, dict):
                            logger.info("AI extraction recovered via JSON repair", model=model)
                            return parsed
                    except (json.JSONDecodeError, RecursionError):
                        pass

                logger.error(
                    "Failed to parse AI JSON",
                    error_id=ErrorIds.EXTRACTION_JSON_PARSE,
                    model=model,
                    error=str(e),
                    error_position=getattr(e, "pos", None),
                    content_length=len(content),
                    looks_like_html=content.strip().startswith("<"),
                    looks_like_xml=content.strip().startswith("<?xml"),
                )
                raise failed(
                    "json_parse",
                    "AI response must be a strict JSON object (no markdown or extra text). "
                    "Please retry with a different model.",
                ) from e

        except ModelCallFailed as e:
            # The entry point counted and logged the failure and redacted its text; the kind is the cause.
            if e.retryable:
                if e.kind in _EXTRACTION_RATE_LIMITED:
                    logger.warning("AI extraction rate limited", error_id=ErrorIds.OPENROUTER_HTTP_ERROR, model=model)
                elif e.kind is ModelFailureKind.TIMEOUT:
                    logger.warning(
                        "AI extraction timed out",
                        error_id=ErrorIds.OPENROUTER_TIMEOUT,
                        model=model,
                        timeout_seconds=EXTRACTION_TIMEOUT_SECONDS,
                    )
                else:
                    logger.warning(
                        "AI extraction provider unavailable", error_id=ErrorIds.OPENROUTER_HTTP_ERROR, model=model
                    )
                raise
            if e.kind in _EXTRACTION_RATE_LIMITED:
                logger.warning("AI extraction rate limited", error_id=ErrorIds.OPENROUTER_HTTP_ERROR, model=model)
                raise failed("rate_limit", f"Model {model} rate limited: {e.summary}") from e
            if e.kind in _EXTRACTION_PROVIDER_FAULTS:
                raise failed("http_error", f"Model {model} failed: {e.summary}") from e
            raise failed("model_error", f"Model {model} failed: {e.summary}") from e
        except LLMError as e:
            if e.retryable:
                raise
            raise failed("model_error", str(e)) from e
        except ExtractionError:
            raise
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            logger.exception(
                "Programming error in extraction",
                error_id=ErrorIds.EXTRACTION_ALL_MODELS_FAILED,
                model=model,
                error_type=type(e).__name__,
            )
            raise ExtractionError(f"Internal error: {type(e).__name__}") from e

    async def extract_financial_data(
        self,
        file_content: bytes | None,
        institution: str | None,
        file_type: str,
        file_url: str | None = None,
        seed_override: int | None = None,
        filename: str | None = None,
        user_id: UUID | None = None,
        hints: RunHints | None = None,
        feedback: str = "",
    ) -> dict[str, Any]:
        """Extract structured statement data via Vision multimodal calibers."""
        extracted, _ = await self._extract_financial_data_with_meta(
            file_content=file_content,
            institution=institution,
            file_type=file_type,
            file_url=file_url,
            seed_override=seed_override,
            filename=filename,
            user_id=user_id,
            split_single_batch=True,
            hints=hints,
            feedback=feedback,
        )
        return extracted

    async def _extract_financial_data_with_meta(
        self,
        *,
        file_content: bytes | None,
        institution: str | None,
        file_type: str,
        file_url: str | None = None,
        seed_override: int | None = None,
        filename: str | None = None,
        user_id: UUID | None = None,
        split_single_batch: bool = True,
        hints: RunHints | None = None,
        feedback: str = "",
    ) -> tuple[dict[str, Any], bool | None]:
        if file_content is None and not file_url:
            raise ExtractionError("File content is required")
        if not self.api_key:
            raise ExtractionError("AI provider API key not configured")

        mime_types = {
            "pdf": "application/pdf",
            "png": "image/png",
            "jpg": "image/jpeg",
            "jpeg": "image/jpeg",
            "image": "image/png",
        }
        mime_type = mime_types.get(file_type, "application/pdf")

        logger.info(
            "Sending document to AI for extraction",
            file_type=file_type,
            institution=institution,
            provider=settings.ai_provider,
            small_model=self.small_model,
            multimodal_model=self.multimodal_model,
            pii_warning="PDF/image content may contain PII - prompt instructs AI to ignore it",
        )

        document_kind = (
            "brokerage" if looks_like_brokerage_document(filename=filename, institution=institution) else "bank"
        )
        if document_kind == "brokerage":
            logger.info(
                "Selected brokerage positions prompt for extraction",
                institution=institution,
                filename=filename,
                file_type=file_type,
            )
        prompt = get_parsing_prompt(institution, document_kind=document_kind)
        guidance = feedback + parsing_hints_block(hints)
        is_credit_card = document_kind == "bank" and self._looks_like_credit_card_pdf(
            file_content, filename=filename, institution=institution
        )
        if is_credit_card:
            guidance += _CREDIT_CARD_DIRECTION_GUIDANCE
        model = self.multimodal_model
        if not model:
            raise ExtractionError("Multimodal model is not configured")

        allow_multiple_accounts = document_kind == "brokerage"
        forced_target_pages = tuple(
            sorted({int(p) for p in (hints.target_pages if hints is not None else ()) if p >= 1})
        )
        media_batches = await asyncio.to_thread(
            self._build_vision_media_payload_batches, file_content, file_url, file_type, mime_type
        )
        self._active_modality = "pdf_vision" if file_type == "pdf" else "image"
        try:
            return await self._extract_json_from_media_batches(
                media_batches=media_batches,
                model=model,
                prompt=prompt,
                hints_block=guidance,
                seed_override=seed_override,
                user_id=user_id,
                allow_multiple_accounts=allow_multiple_accounts,
                is_credit_card=is_credit_card,
                split_single_batch=split_single_batch,
                file_type=file_type,
                raw_pdf_bytes=file_content,
                forced_target_pages=forced_target_pages,
            )
        finally:
            del file_content

    @staticmethod
    def _row_page_number(row: Any, *, default_page: int, min_page: int, max_page: int) -> int:
        if isinstance(row, dict):
            raw = row.get("page")
            if raw is not None and not isinstance(raw, bool):
                try:
                    num = int(raw)
                except (TypeError, ValueError):
                    num = default_page
                if min_page <= num <= max_page:
                    return num
        return default_page

    async def _maybe_run_targeted_verification(
        self,
        *,
        verdict: CaliberReconciliationVerdict,
        observations: list[CaliberObservation],
        header_obs: CaliberObservation,
        rows_obs: CaliberObservation,
        checkpoint_obs: CaliberObservation | None,
        total_pages: int,
        allow_multiple_accounts: bool,
        is_credit_card: bool = False,
        file_type: str,
        raw_pdf_bytes: bytes | None,
        prompt: str,
        hints_block: str,
        model: str,
        seed_override: int | None,
        user_id: UUID | None,
        call_fn: Callable[..., Awaitable[dict[str, Any]]],
        forced_target_pages: Sequence[int] = (),
    ) -> tuple[dict[str, Any], CaliberReconciliationVerdict]:
        valid_forced = tuple(sorted({int(p) for p in forced_target_pages if 1 <= int(p) <= total_pages}))
        target_pages = tuple(sorted({*verdict.discrepancy_pages, *valid_forced}))
        if (
            (not valid_forced and verdict.agreed)
            or not target_pages
            or file_type != "pdf"
            or not raw_pdf_bytes
            or not raw_pdf_bytes.lstrip().startswith(b"%PDF")
        ):
            return rows_obs.payload, verdict

        render_pages = list(target_pages) if 1 in target_pages else [1, *target_pages]
        try:
            rendered = await asyncio.to_thread(
                self._render_pdf_targeted_pages,
                raw_pdf_bytes,
                render_pages,
                scale=self.PDF_VISION_TARGETED_RENDER_SCALE,
            )
        except ExtractionError as exc:
            logger.warning(
                "statement.extraction.targeted_render_skipped",
                target_pages=list(target_pages),
                error=str(exc),
            )
            return rows_obs.payload, verdict

        if not rendered:
            return rows_obs.payload, verdict

        has_context = 1 not in target_pages
        reason_text = "; ".join(verdict.review_reasons[:3]) or (
            f"Targeted re-extraction requested for page(s) {', '.join(str(p) for p in target_pages)}"
        )
        targeted_prompt = build_targeted_page_prompt(
            prompt,
            page_numbers=target_pages,
            total_pages=total_pages,
            discrepancy_reason=reason_text,
            has_context_page=has_context,
            hints_block=hints_block,
        )
        messages = [{"role": "user", "content": [{"type": "text", "text": targeted_prompt}, *rendered]}]
        try:
            targeted_part = await call_fn(
                messages,
                batch_index=99,
                pages=len(render_pages),
                escalate=(_RETRY_ESCALATE_CV.get() or bool(valid_forced)),
            )
        except ExtractionError as exc:
            # The provider refuses this second look, or answers no reading. The first one is complete, and it stands.
            logger.warning("statement.extraction.targeted_refused", error=str(exc))
            return rows_obs.payload, verdict
        targeted_obs = CaliberObservation(
            caliber=ExtractionCaliber.TARGETED_PAGE,
            payload=targeted_part,
            page_numbers=target_pages,
        )

        spliced_payload, spliced_row_pages = splice_targeted_page_rows(
            rows_obs.payload,
            rows_obs.row_page_numbers,
            targeted_payload=targeted_part,
            targeted_pages=target_pages,
        )
        updated_rows_obs = CaliberObservation(
            caliber=ExtractionCaliber.LINE_ITEMS,
            payload=spliced_payload,
            page_numbers=rows_obs.page_numbers,
            row_page_numbers=spliced_row_pages,
        )
        candidate_observations = [
            header_obs,
            updated_rows_obs,
            *([checkpoint_obs] if checkpoint_obs is not None else []),
            targeted_obs,
        ]
        first_counts, reread_counts = Counter(rows_obs.row_page_numbers), Counter(spliced_row_pages)
        candidate_verdict = reconcile_caliber_observations(
            candidate_observations,
            total_pages=total_pages,
            is_brokerage=allow_multiple_accounts,
            is_credit_card=is_credit_card,
            confirmed_count_pages=frozenset(
                page for page in target_pages if first_counts[page] and first_counts[page] == reread_counts[page]
            ),
        )
        if candidate_verdict.agreed or (
            candidate_verdict.chain_break_index is None and verdict.chain_break_index is not None
        ):
            observations[:] = candidate_observations
            return spliced_payload, candidate_verdict

        orig_norm, _ = normalize_caliber_observation_pair(
            header_obs.payload, rows_obs.payload, is_credit_card=is_credit_card
        )
        cand_norm, _ = normalize_caliber_observation_pair(
            header_obs.payload, spliced_payload, is_credit_card=is_credit_card
        )
        orig_eval = evaluate_statement_balance(
            opening=self._safe_decimal(orig_norm.get("opening_balance")),
            closing=self._safe_decimal(orig_norm.get("closing_balance")),
            currency=orig_norm.get("currency"),
            currency_balances=bank_currency_balances(orig_norm),
            transactions=orig_norm.get("transactions") or [],
        )
        cand_eval = evaluate_statement_balance(
            opening=self._safe_decimal(cand_norm.get("opening_balance")),
            closing=self._safe_decimal(cand_norm.get("closing_balance")),
            currency=cand_norm.get("currency"),
            currency_balances=bank_currency_balances(cand_norm),
            transactions=cand_norm.get("transactions") or [],
        )
        orig_gap = self._safe_decimal(orig_eval.get("raw_difference") or orig_eval.get("difference"))
        cand_gap = self._safe_decimal(cand_eval.get("raw_difference") or cand_eval.get("difference"))
        if orig_gap is not None and cand_gap is not None and abs(cand_gap) < abs(orig_gap):
            observations[:] = candidate_observations
            return spliced_payload, candidate_verdict
        observations.append(targeted_obs)
        return rows_obs.payload, verdict

    async def _extract_json_from_media_batches(
        self,
        *,
        media_batches: Sequence[list[dict[str, Any]]],
        model: str,
        prompt: str,
        seed_override: int | None,
        user_id: UUID | None,
        hints_block: str = "",
        allow_multiple_accounts: bool = False,
        is_credit_card: bool = False,
        split_single_batch: bool = False,
        file_type: str = "pdf",
        raw_pdf_bytes: bytes | None = None,
        forced_target_pages: Sequence[int] = (),
    ) -> tuple[dict[str, Any], bool | None]:
        """Call Vision model across independent calibers and reconcile deterministically."""

        def _messages(part_prompt: str, media: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [{"role": "user", "content": [{"type": "text", "text": part_prompt}, *media]}]

        async def _load_batch(batch_index: int) -> list[dict[str, Any]]:
            pop_batch = getattr(media_batches, "pop_batch", None)
            if callable(pop_batch):
                return await asyncio.to_thread(pop_batch, batch_index)
            return list(media_batches[batch_index])

        part_count = len(media_batches)
        self._active_batch_count = part_count
        total_pages_attr = getattr(media_batches, "total_pages", None)
        total_pages = (
            int(total_pages_attr) if isinstance(total_pages_attr, int) else sum(len(batch) for batch in media_batches)
        )
        self._active_page_count = total_pages
        await self._emit_diagnostics()

        escalation_budget = _ESCALATED_PAGE_BUDGET_CV.get()
        if escalation_budget is None:
            escalation_budget = [MAX_ESCALATED_PAGES_PER_STATEMENT]

        async def _call(
            messages: list[dict[str, Any]],
            *,
            batch_index: int,
            pages: int,
            escalate: bool | None = None,
        ) -> dict[str, Any]:
            started = time.perf_counter()
            want_escalate = _RETRY_ESCALATE_CV.get() if escalate is None else escalate
            allow_high = bool(want_escalate and _consume_escalation_budget(escalation_budget, pages))
            escalate_token = _ESCALATE_THINKING_CV.set(allow_high)
            try:
                part = await self._extract_json_with_model(
                    messages=messages, model=model, seed_override=seed_override, user_id=user_id
                )
            finally:
                _ESCALATE_THINKING_CV.reset(escalate_token)
            duration_ms = round((time.perf_counter() - started) * 1000)
            self._active_pass_durations_ms.append(duration_ms)
            logger.info(
                "statement.extraction.call_completed",
                batch_index=batch_index,
                batch_count=part_count,
                pages=pages,
                rows=len(part.get("transactions") or []),
                duration_ms=duration_ms,
                escalated_thinking=allow_high,
            )
            return part

        if part_count == 1:
            single_batch = await _load_batch(0)
            pages = max(1, len(single_batch))
            page_nums = tuple(range(1, pages + 1))
            if split_single_batch:
                meta_messages = _messages(build_meta_prompt(prompt, hints_block=hints_block), single_batch)
                rows_messages = _messages(build_rows_prompt(prompt, hints_block=hints_block), single_batch)
                tasks: list[Awaitable[dict[str, Any]]] = [
                    _call(meta_messages, batch_index=0, pages=pages),
                    _call(rows_messages, batch_index=1, pages=pages),
                ]
                run_checkpoints = pages > 3 and not allow_multiple_accounts and file_type == "pdf"
                if run_checkpoints:
                    cp_messages = _messages(
                        build_page_checkpoints_prompt(
                            prompt, page_numbers=list(page_nums), total_pages=pages, hints_block=hints_block
                        ),
                        single_batch,
                    )
                    tasks.append(_call(cp_messages, batch_index=2, pages=pages))
                del single_batch
                results = await asyncio.gather(*tasks)
                meta_part, rows_part = results[0], results[1]
                cp_part = scoped_page_checkpoints(results[2], 1, pages) if run_checkpoints else None

                clean_meta = {k: v for k, v in meta_part.items() if k not in ("transactions", "positions")}
                row_pages = tuple(
                    self._row_page_number(r, default_page=1, min_page=1, max_page=pages)
                    for r in (rows_part.get("transactions") or [])
                )
                header_obs = CaliberObservation(
                    caliber=ExtractionCaliber.HEADER_SUMMARY,
                    payload=clean_meta,
                    page_numbers=page_nums,
                )
                rows_obs = CaliberObservation(
                    caliber=ExtractionCaliber.LINE_ITEMS,
                    payload=rows_part,
                    page_numbers=page_nums,
                    row_page_numbers=row_pages,
                )
                cp_obs = (
                    CaliberObservation(
                        caliber=ExtractionCaliber.PAGE_CHECKPOINTS,
                        payload=cp_part,
                        page_numbers=page_nums,
                    )
                    if cp_part is not None
                    else None
                )
                observations = [header_obs, rows_obs, *([cp_obs] if cp_obs is not None else [])]
                verdict = reconcile_caliber_observations(
                    observations,
                    total_pages=pages,
                    is_brokerage=allow_multiple_accounts,
                    is_credit_card=is_credit_card,
                )
                final_rows_payload, verdict = await self._maybe_run_targeted_verification(
                    verdict=verdict,
                    observations=observations,
                    header_obs=header_obs,
                    rows_obs=rows_obs,
                    checkpoint_obs=cp_obs,
                    total_pages=pages,
                    allow_multiple_accounts=allow_multiple_accounts,
                    is_credit_card=is_credit_card,
                    file_type=file_type,
                    raw_pdf_bytes=raw_pdf_bytes,
                    prompt=prompt,
                    hints_block=hints_block,
                    model=model,
                    seed_override=seed_override,
                    user_id=user_id,
                    call_fn=_call,
                    forced_target_pages=forced_target_pages,
                )
                meta_balance_keys = {
                    key
                    for key in ("opening_balance", "closing_balance", "balances")
                    if clean_meta.get(key) not in (None, "", [])
                }
                rows_only_merged = {k: v for k, v in final_rows_payload.items() if k not in meta_balance_keys}
                try:
                    merged = merge_paged_extractions(
                        [clean_meta, rows_only_merged], allow_multiple_accounts=allow_multiple_accounts
                    )
                except MultipleAccountsError as exc:
                    logger.info("Multiple accounts in single-batch extraction", parts_by_account=exc.parts_by_account)
                    account_parts = split_paged_extractions_by_account([clean_meta, rows_only_merged])
                    shared = {
                        key: next((p.get(key) for p in (clean_meta, rows_only_merged) if p.get(key)), None)
                        for key in ("institution", "period_start", "period_end")
                    }
                    merged = {**shared, "accounts": account_parts}
                self.last_caliber_observations = observations
                self.last_caliber_verdict = verdict
                return merged, verdict.agreed

            messages = _messages(f"{prompt}{hints_block}", single_batch)
            del single_batch
            single_part = await _call(messages, batch_index=1, pages=pages)
            self.last_caliber_observations = [
                CaliberObservation(
                    caliber=ExtractionCaliber.LINE_ITEMS,
                    payload=single_part,
                    page_numbers=page_nums,
                )
            ]
            self.last_caliber_verdict = None
            return single_part, None

        pages_per_call = getattr(media_batches, "batch_size", None) or self.PDF_VISION_MAX_PAGES
        if isinstance(total_pages_attr, int) and hasattr(media_batches, "batch_size"):
            page_ranges = [
                (idx * pages_per_call + 1, min(total_pages, (idx + 1) * pages_per_call)) for idx in range(part_count)
            ]
        else:
            page_ranges = []
            cursor = 1
            for batch in media_batches:
                batch_len = len(batch)
                page_ranges.append((cursor, cursor + batch_len - 1))
                cursor += batch_len
            total_pages = cursor - 1

        pop_meta = getattr(media_batches, "pop_head_tail_meta_pages", None)
        if callable(pop_meta):
            meta_media, meta_page_numbers = await asyncio.to_thread(pop_meta)
        else:
            all_flat = [img for batch in media_batches for img in batch]
            head_end = min(len(all_flat), pages_per_call)
            tail_start = max(head_end, len(all_flat) - 1)
            meta_media = [*all_flat[:head_end], *all_flat[tail_start:]]
            meta_page_numbers = [*range(1, head_end + 1), *range(tail_start + 1, len(all_flat) + 1)]

        meta_messages = _messages(
            build_paged_meta_prompt(
                prompt, page_numbers=meta_page_numbers, total_pages=total_pages, hints_block=hints_block
            ),
            meta_media,
        )
        meta_pages = len(meta_media)
        del meta_media

        first_media = await _load_batch(0)
        context_page: dict[str, Any] | None = first_media[0] if first_media else None
        sem = asyncio.Semaphore(2)
        load_lock = asyncio.Lock()
        run_checkpoints = total_pages > 3 and not allow_multiple_accounts

        async def _bounded_call(
            messages: list[dict[str, Any]],
            *,
            batch_index: int,
            pages: int,
            escalate: bool | None = None,
        ) -> dict[str, Any]:
            async with sem:
                return await _call(messages, batch_index=batch_index, pages=pages, escalate=escalate)

        async def _run_part_and_checkpoints(
            part_index: int, preloaded: list[dict[str, Any]] | None = None
        ) -> tuple[dict[str, Any], dict[str, Any] | None]:
            if preloaded is not None:
                media = preloaded
            else:
                async with load_lock:
                    media = await _load_batch(part_index - 1)
            page_start, page_end = page_ranges[part_index - 1]
            has_context_page = part_index > 1
            part_prompt = build_paged_prompt(
                prompt,
                part_index=part_index,
                part_count=part_count,
                page_start=page_start,
                page_end=page_end,
                total_pages=total_pages,
                has_context_page=has_context_page,
                hints_block=hints_block,
            )
            part_media = [context_page, *media] if has_context_page and context_page is not None else list(media)
            messages = _messages(part_prompt, part_media)
            pages = len(media)
            if run_checkpoints:
                cp_prompt = build_page_checkpoints_prompt(
                    prompt,
                    page_numbers=list(range(page_start, page_end + 1)),
                    total_pages=total_pages,
                    hints_block=hints_block,
                )
                cp_messages = _messages(cp_prompt, list(media))
                del media, part_media, preloaded
                part_res, cp_res = await asyncio.gather(
                    _bounded_call(messages, batch_index=part_index, pages=pages),
                    _bounded_call(cp_messages, batch_index=part_index + 50, pages=pages),
                )
                return part_res, cp_res
            del media, part_media, preloaded
            part_res = await _bounded_call(messages, batch_index=part_index, pages=pages)
            return part_res, None

        meta_part, *part_outputs = await asyncio.gather(
            _bounded_call(meta_messages, batch_index=0, pages=meta_pages),
            *(
                _run_part_and_checkpoints(part_index, first_media if part_index == 1 else None)
                for part_index in range(1, part_count + 1)
            ),
        )
        del meta_messages, first_media

        clean_meta = {k: v for k, v in meta_part.items() if k not in ("transactions", "positions")}
        parts: list[dict[str, Any]] = [{"_is_paged_meta": True, **clean_meta}]
        raw_line_parts: list[dict[str, Any]] = []
        all_row_pages: list[int] = []
        merged_checkpoints: list[dict[str, Any]] = []
        unread_ranges: list[list[int]] = []
        for idx, (part_data, cp_data) in enumerate(part_outputs):
            p_start, p_end = page_ranges[idx]
            raw_line_parts.append(part_data)
            parts.append(part_data)
            for row in part_data.get("transactions") or []:
                all_row_pages.append(self._row_page_number(row, default_page=p_start, min_page=p_start, max_page=p_end))
            if isinstance(cp_data, dict):
                scoped = scoped_page_checkpoints(cp_data, p_start, p_end)
                merged_checkpoints.extend(scoped["page_checkpoints"])
                unread_ranges.extend(scoped["unread_page_ranges"])

        header_obs = CaliberObservation(
            caliber=ExtractionCaliber.HEADER_SUMMARY,
            payload=clean_meta,
            page_numbers=tuple(meta_page_numbers),
        )
        cp_obs = (
            CaliberObservation(
                caliber=ExtractionCaliber.PAGE_CHECKPOINTS,
                payload={"page_checkpoints": merged_checkpoints, "unread_page_ranges": unread_ranges},
                page_numbers=tuple(range(1, total_pages + 1)),
            )
            if run_checkpoints
            else None
        )

        try:
            merged = merge_paged_extractions(parts, allow_multiple_accounts=allow_multiple_accounts)
        except MultipleAccountsError as exc:
            logger.info("Multiple accounts in paged extraction", parts_by_account=exc.parts_by_account)
            account_parts = split_paged_extractions_by_account(parts)
            shared = {
                key: next((p.get(key) for p in parts if p.get(key)), None)
                for key in ("institution", "period_start", "period_end")
            }
            multi_payload = {**shared, "accounts": account_parts}
            rows_obs = CaliberObservation(
                caliber=ExtractionCaliber.LINE_ITEMS,
                payload=multi_payload,
                page_numbers=tuple(range(1, total_pages + 1)),
            )
            observations: list[CaliberObservation] = [
                header_obs,
                rows_obs,
                *([cp_obs] if cp_obs is not None else []),
            ]
            verdict = reconcile_caliber_observations(
                observations,
                total_pages=total_pages,
                is_brokerage=allow_multiple_accounts,
                is_credit_card=is_credit_card,
            )
            self.last_caliber_observations = observations
            self.last_caliber_verdict = verdict
            return multi_payload, verdict.agreed

        rows_only_merged = merge_paged_extractions(raw_line_parts, allow_multiple_accounts=allow_multiple_accounts)
        rows_obs = CaliberObservation(
            caliber=ExtractionCaliber.LINE_ITEMS,
            payload=rows_only_merged,
            page_numbers=tuple(range(1, total_pages + 1)),
            row_page_numbers=tuple(all_row_pages),
        )
        observations: list[CaliberObservation] = [header_obs, rows_obs, *([cp_obs] if cp_obs is not None else [])]
        verdict = reconcile_caliber_observations(
            observations,
            total_pages=total_pages,
            is_brokerage=allow_multiple_accounts,
            is_credit_card=is_credit_card,
        )
        final_rows_payload, verdict = await self._maybe_run_targeted_verification(
            verdict=verdict,
            observations=observations,
            header_obs=header_obs,
            rows_obs=rows_obs,
            checkpoint_obs=cp_obs,
            total_pages=total_pages,
            allow_multiple_accounts=allow_multiple_accounts,
            is_credit_card=is_credit_card,
            file_type=file_type,
            raw_pdf_bytes=raw_pdf_bytes,
            prompt=prompt,
            hints_block=hints_block,
            model=model,
            seed_override=seed_override,
            user_id=user_id,
            call_fn=_call,
            forced_target_pages=forced_target_pages,
        )
        if final_rows_payload is not rows_obs.payload:
            merged = merge_paged_extractions(
                [{"_is_paged_meta": True, **clean_meta}, final_rows_payload],
                allow_multiple_accounts=allow_multiple_accounts,
            )
        self.last_caliber_observations = observations
        self.last_caliber_verdict = verdict
        logger.info(
            "Merged paged vision extraction",
            part_count=part_count,
            transactions=len(merged.get("transactions") or []),
            positions=len(merged.get("positions") or []),
            caliber_agreed=verdict.agreed,
        )
        return merged, verdict.agreed


_ORIGINAL_EXTRACT_FINANCIAL_DATA = ExtractionService.extract_financial_data
