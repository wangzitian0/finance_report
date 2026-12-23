"""One statement month must not post twice on two accounts of one user (#2917)."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import status
from httpx import AsyncClient
from sqlalchemy import select
from src.audit import STATEMENT_SOURCE_TYPES
from src.composition import compose_statement_posting_dependencies
from src.database import create_session_maker_from_db
from src.extraction import (
    BankStatementStatus,
    TransactionDirection,
    conflict_resolution_is_current,
    resolve_statement_conflicts,
)
from src.extraction.base.result import (
    ExtractedTransactionFact,
    ExtractionMethod,
    SourceProvenance,
    StatementBalanceFact,
    StatementEvidenceType,
    StatementExtractionResult,
    StatementSourceType,
)
from src.extraction.extension.reviewed_statement_envelope import persist_statement_extraction_result
from src.extraction.extension.statement_validation import find_statement_review_conflicts
from src.extraction.extension.statement_workflow import approve_statement_workflow
from src.extraction.orm.layer2 import AtomicTransaction
from src.extraction.orm.statement_summary import STAGE1_CONFLICT_RESOLUTION_META_KEY, StatementSummary
from src.identity import create_access_token
from src.ledger import AccountType
from src.ledger.orm.journal import JournalEntry
from src.platform import ConflictError, ValidationFailedError
from tests.api._statement_router_fixtures import (
    add_reviewed_disposition_rule,
    add_statement,
    add_txn,
    create_statement_account,
)
from tests.factories import UserFactory, seed_parsed_statement

pytestmark = pytest.mark.asyncio

ROWS = ((date(2025, 1, 3), "10.00"), (date(2025, 1, 9), "20.00"), (date(2025, 1, 21), "30.00"))


async def _month_on_account(db, user_id, file_hash: str, account_name: str, *, suffix: str, last4: str | None):
    account = await create_statement_account(db, user_id, account_name)
    statement = await add_statement(
        db, user_id, file_hash, confidence=89, account_id=account.id, closing="40.00", account_last4=last4
    )
    for txn_date, amount in ROWS:
        await add_txn(
            db,
            statement,
            txn_date=txn_date,
            description=f"PAYNOW GROCER{suffix}",
            amount=Decimal(amount),
            direction="OUT",
        )
    return statement


async def _entry_count(db, user_id) -> int:
    rows = await db.execute(
        select(JournalEntry).where(
            JournalEntry.user_id == user_id, JournalEntry.source_type.in_(STATEMENT_SOURCE_TYPES)
        )
    )
    return len(rows.scalars().all())


@pytest.mark.uc("UC-15")
async def test_same_month_on_a_second_account_needs_review_before_it_posts(client: AsyncClient, db, test_user):
    pdf_month = await _month_on_account(db, test_user.id, "hash_2917_pdf", "DBS From PDF", suffix="", last4="1234")
    csv_month = await _month_on_account(
        db, test_user.id, "hash_2917_csv", "DBS From CSV", suffix=" REF 7781", last4=None
    )
    await add_reviewed_disposition_rule(
        db, user_id=test_user.id, keyword="paynow", account_type=AccountType.EXPENSE, category="TRANSFER_OUT"
    )
    await db.commit()

    first = await client.post(f"/statements/{pdf_month.id}/approvals")
    assert first.status_code == status.HTTP_200_OK and first.json()["journal_entries_created"] == 3

    blocked = await client.post(f"/statements/{csv_month.id}/approvals")
    assert blocked.status_code == status.HTTP_400_BAD_REQUEST
    assert "DBS From PDF" in blocked.json()["detail"]
    assert await _entry_count(db, test_user.id) == 3

    conflicts = (await client.get(f"/statements/{csv_month.id}/conflicts")).json()
    assert conflicts["other_statement_matches"] == [
        {"statement_id": str(pdf_month.id), "account_name": "DBS From PDF", "matched_rows": 3, "total_rows": 3}
    ]

    assert (
        await client.post(f"/statements/{csv_month.id}/conflict-resolutions", json={})
    ).status_code == status.HTTP_200_OK
    confirmed = await client.post(f"/statements/{csv_month.id}/approvals")
    assert confirmed.status_code == status.HTTP_200_OK
    assert confirmed.json()["status"] == BankStatementStatus.APPROVED.value
    assert await _entry_count(db, test_user.id) == 6


async def test_two_matching_rows_of_another_account_do_not_block(client: AsyncClient, db, test_user):
    pdf_month = await _month_on_account(db, test_user.id, "hash_2917_a", "DBS Main", suffix="", last4="1234")
    other = await create_statement_account(db, test_user.id, "DBS Second")
    statement = await add_statement(
        db, test_user.id, "hash_2917_b", confidence=89, account_id=other.id, closing="65.00", account_last4=None
    )
    for txn_date, amount in (*ROWS[:2], (date(2025, 1, 25), "5.00")):
        await add_txn(
            db, statement, txn_date=txn_date, description="PAYNOW CAFE", amount=Decimal(amount), direction="OUT"
        )
    await add_reviewed_disposition_rule(
        db, user_id=test_user.id, keyword="paynow", account_type=AccountType.EXPENSE, category="TRANSFER_OUT"
    )
    await db.commit()

    assert (await client.post(f"/statements/{pdf_month.id}/approvals")).status_code == status.HTTP_200_OK
    assert (await client.post(f"/statements/{statement.id}/approvals")).status_code == status.HTTP_200_OK
    assert await _entry_count(db, test_user.id) == 6


EXTRA = ((date(2025, 1, 25), "5.00"), (date(2025, 1, 27), "6.00"))
FOURTH = (date(2025, 1, 22), "40.00")
SEVEN = (date(2025, 1, 28), "7.00")
TEN = tuple((date(2025, 1, 10 + day), f"{day + 11}.25") for day in range(7))
TEN_OTHER = tuple((date(2025, 1, 18 + day), "91.00") for day in range(3))
TEN_MINE = tuple((date(2025, 1, 18 + day), "92.00") for day in range(3))


_MATCH_CASES = (
    ("same_rows", ROWS, ROWS, {}, False, True),
    ("all_four_rows_of_the_smaller_statement", (*ROWS, FOURTH), (*ROWS, FOURTH, EXTRA[0]), {}, False, True),
    ("four_of_five_rows_on_both_sides", (*ROWS, FOURTH, SEVEN), (*ROWS, FOURTH, EXTRA[0]), {}, False, True),
    ("seven_of_ten_rows_on_both_sides", (*TEN[:7], *TEN_OTHER), (*TEN[:7], *TEN_MINE), {}, False, False),
    ("two_rows_only", ROWS, ROWS[:2], {}, False, False),
    ("all_rows_of_the_smaller_statement", ROWS, (*ROWS, *EXTRA), {}, False, True),
    (
        "three_of_five_rows_on_both_sides",
        (*ROWS, FOURTH, (date(2025, 1, 28), "7.00")),
        (*ROWS, *EXTRA),
        {},
        False,
        False,
    ),
    ("other_currency", ROWS, ROWS, {"currency": "USD"}, False, False),
    (
        "period_does_not_overlap",
        ROWS,
        ROWS,
        {"period_start": date(2025, 2, 1), "period_end": date(2025, 2, 28)},
        False,
        False,
    ),
    ("statement_of_another_user", ROWS, ROWS, {}, True, False),
)


async def test_the_other_account_match_follows_its_definition(client: AsyncClient, db):
    """#2917: each part of the match is pinned: user, currency, overlap, 3 rows, 80 percent of the smaller one."""
    for case, other_rows, rows, statement_fields, other_user, matches in _MATCH_CASES:
        case_user = await UserFactory.create_async(db)
        owner = (await UserFactory.create_async(db)).id if other_user else case_user.id
        approved_account = await create_statement_account(db, owner, f"Approved {case}")
        approved = await add_statement(
            db,
            owner,
            f"hash_2917_{case}_a",
            status=BankStatementStatus.APPROVED,
            account_id=approved_account.id,
            closing="40.00",
        )
        for txn_date, amount in other_rows:
            await add_txn(
                db, approved, txn_date=txn_date, description="PAYNOW GROCER", amount=Decimal(amount), direction="OUT"
            )
        account = await create_statement_account(db, case_user.id, f"Second {case}")
        statement = await add_statement(
            db, case_user.id, f"hash_2917_{case}_b", account_id=account.id, closing="40.00", **statement_fields
        )
        for txn_date, amount in rows:
            await add_txn(
                db, statement, txn_date=txn_date, description="PAYNOW CAFE", amount=Decimal(amount), direction="OUT"
            )
        await db.commit()

        token = create_access_token(data={"sub": str(case_user.id)})
        resp = await client.get(
            f"/statements/{statement.id}/conflicts",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == status.HTTP_200_OK, (case, resp.text)
        found = resp.json()["other_statement_matches"]
        assert [match["statement_id"] for match in found] == ([str(approved.id)] if matches else []), case


async def test_a_quarter_after_an_approved_month_needs_review_before_it_posts(client: AsyncClient, db, test_user):
    """#2917: the month rows are one third of the quarter, and all of the approved month."""
    month = await _month_on_account(db, test_user.id, "hash_2917_month", "DBS Month", suffix="", last4="1234")
    account = await create_statement_account(db, test_user.id, "DBS Quarter")
    quarter = await add_statement(
        db, test_user.id, "hash_2917_quarter", confidence=89, account_id=account.id, closing="16.00", account_last4=None
    )
    later = tuple((date(2025, 1, 22 + day), f"{day + 1}.50") for day in range(6))
    for txn_date, amount in (*ROWS, *later):
        await add_txn(
            db, quarter, txn_date=txn_date, description="PAYNOW GROCER", amount=Decimal(amount), direction="OUT"
        )
    await add_reviewed_disposition_rule(
        db, user_id=test_user.id, keyword="paynow", account_type=AccountType.EXPENSE, category="TRANSFER_OUT"
    )
    await db.commit()

    assert (await client.post(f"/statements/{month.id}/approvals")).status_code == status.HTTP_200_OK
    blocked = await client.post(f"/statements/{quarter.id}/approvals")
    assert blocked.status_code == status.HTTP_400_BAD_REQUEST
    assert "3 of 9 rows" in blocked.json()["detail"] and "DBS Month" in blocked.json()["detail"]
    assert await _entry_count(db, test_user.id) == 3


async def test_a_confirmation_does_not_cover_a_statement_approved_after_it(client: AsyncClient, db, test_user):
    """#2917: the reviewer confirmed before the other account held an approved month."""
    pdf_month = await _month_on_account(db, test_user.id, "hash_2917_late_a", "DBS Late PDF", suffix="", last4="1234")
    csv_month = await _month_on_account(
        db, test_user.id, "hash_2917_late_b", "DBS Late CSV", suffix=" REF 7781", last4=None
    )
    await add_reviewed_disposition_rule(
        db, user_id=test_user.id, keyword="paynow", account_type=AccountType.EXPENSE, category="TRANSFER_OUT"
    )
    await db.commit()

    confirm_url = f"/statements/{csv_month.id}/conflict-resolutions"
    assert (await client.post(confirm_url, json={})).status_code == status.HTTP_200_OK
    assert (await client.get(f"/statements/{csv_month.id}/conflicts")).json()["resolved"] is True
    assert (await client.post(f"/statements/{pdf_month.id}/approvals")).status_code == status.HTTP_200_OK

    blocked = await client.post(f"/statements/{csv_month.id}/approvals")
    assert blocked.status_code == status.HTTP_400_BAD_REQUEST
    assert "DBS Late PDF" in blocked.json()["detail"]
    assert await _entry_count(db, test_user.id) == 3
    assert (await client.get(f"/statements/{csv_month.id}/conflicts")).json()["resolved"] is False

    assert (await client.post(confirm_url, json={})).status_code == status.HTTP_200_OK
    assert (await client.get(f"/statements/{csv_month.id}/conflicts")).json()["resolved"] is True
    assert (await client.post(f"/statements/{csv_month.id}/approvals")).status_code == status.HTTP_200_OK
    assert await _entry_count(db, test_user.id) == 6


async def test_a_new_extract_run_ends_the_confirmation(db, test_user):
    """#3178: a new extraction gives new rows, so the confirmation of the earlier rows ends."""
    from src.extraction import RunHints
    from src.extraction.extension.statement_runs import start_user_extract_run

    statement = await _month_on_account(db, test_user.id, "hash_3178_rerun", "DBS Rerun", suffix="", last4=None)
    await db.commit()
    assert (await resolve_statement_conflicts(db, statement.id, test_user.id)).stage1_conflicts_resolved_at

    async def content() -> bytes:
        return b"date,amount"

    started = await start_user_extract_run(
        db,
        statement_id=statement.id,
        user_id=test_user.id,
        file_type="csv",
        hints=RunHints(),
        allowed_statuses=frozenset({BankStatementStatus.PARSED}),
        strict_hints=False,
        load_content=content,
    )
    assert started.statement.stage1_conflicts_resolved_at is None


@pytest.mark.parametrize(
    ("changed", "kept"),
    [
        ({}, True),
        ({"account_id": "other"}, False),
        ({"currency": "USD"}, False),
        ({"period_end": date(2025, 3, 31)}, False),
    ],
)
async def test_an_envelope_that_changes_account_currency_or_period_ends_the_confirmation(db, test_user, changed, kept):
    """#3178: the confirmation covered one account, currency and period."""
    from types import SimpleNamespace

    from src.extraction.extension.reviewed_statement_envelope import _apply_envelope_to_statement

    statement = await _month_on_account(
        db, test_user.id, f"hash_3178_env_{len(changed)}{kept}", "DBS Env", suffix="", last4=None
    )
    statement.period_start, statement.period_end = date(2025, 1, 1), date(2025, 1, 31)
    await db.commit()
    await resolve_statement_conflicts(db, statement.id, test_user.id)
    other = await create_statement_account(db, test_user.id, "DBS Env Other")
    facts = {
        "account_id": statement.account_id,
        "institution": None,
        "currency": statement.currency,
        "period_start": statement.period_start,
        "period_end": statement.period_end,
        "opening_balance": statement.opening_balance,
        "closing_balance": statement.closing_balance,
    } | changed
    if facts["account_id"] == "other":
        facts["account_id"] = other.id

    _apply_envelope_to_statement(statement, SimpleNamespace(**facts))

    assert (statement.stage1_conflicts_resolved_at is not None) is kept


@pytest.mark.uc("UC-15")
async def test_multi_row_duplicates_and_transfer_pairs_are_all_flagged_once():
    """#2966: 3+ identical rows or asymmetric multi-row transfer pairs are each flagged once."""
    d = date(2025, 1, 15)
    t1 = AtomicTransaction(txn_date=d, description="Coffee", amount=Decimal("10.00"), direction="OUT")
    t2 = AtomicTransaction(txn_date=d, description="Coffee", amount=Decimal("10.00"), direction="OUT")
    t3 = AtomicTransaction(txn_date=d, description="Coffee", amount=Decimal("10.00"), direction="OUT")
    duplicates, transfer_pairs = find_statement_review_conflicts([t1, t2, t3])
    assert duplicates == [t1, t2, t3]
    assert transfer_pairs == []

    p1 = AtomicTransaction(txn_date=d, description="In 1", amount=Decimal("250.00"), direction="IN")
    p2 = AtomicTransaction(txn_date=d, description="In 2", amount=Decimal("250.00"), direction="IN")
    p3 = AtomicTransaction(txn_date=d, description="Out 1", amount=Decimal("250.00"), direction="OUT")
    duplicates2, transfer_pairs2 = find_statement_review_conflicts([p1, p2, p3])
    assert duplicates2 == []
    assert transfer_pairs2 == [p1, p2, p3]


async def test_resolve_statement_conflicts_guards_status_digest_and_persists_sibling_ids(
    client: AsyncClient, db, test_user
):
    """#2966: conflict resolution checks status/digest guards, persists matched sibling IDs, and batches result payloads."""
    user_id = test_user.id
    rows = [
        {"description": "PAYNOW GROCER", "amount": Decimal(amount), "direction": TransactionDirection.OUT, "date": dt}
        for dt, amount in ROWS
    ]
    acct_a = await create_statement_account(db, user_id, "DBS Payload PDF")
    acct_b = await create_statement_account(db, user_id, "DBS Payload CSV")
    seeded_a = await seed_parsed_statement(db, user_id, institution="DBS", original_filename="a.pdf", transactions=rows)
    seeded_b = await seed_parsed_statement(db, user_id, institution="DBS", original_filename="b.pdf", transactions=rows)
    pdf_month, csv_month = seeded_a.statement, seeded_b.statement
    pdf_id, csv_id = pdf_month.id, csv_month.id
    pdf_month.account_id, csv_month.account_id = acct_a.id, acct_b.id

    def _build_res(seeded) -> StatementExtractionResult:
        stmt = seeded.statement
        return StatementExtractionResult.create(
            producer_version="test@1",
            source_content_digest=stmt.file_hash,
            source_type=StatementSourceType.BANK,
            evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
            institution=stmt.institution,
            account_last4=stmt.account_last4,
            period_start=stmt.period_start,
            period_end=stmt.period_end,
            balances=(
                StatementBalanceFact(
                    currency="SGD",
                    opening=stmt.opening_balance or Decimal("0"),
                    closing=stmt.closing_balance or Decimal("0"),
                ),
            ),
            transactions=tuple(
                ExtractedTransactionFact(
                    fact_id=txn.dedup_hash,
                    transaction_date=txn.txn_date,
                    description=txn.description,
                    amount=txn.amount,
                    direction=txn.direction.value if hasattr(txn.direction, "value") else str(txn.direction),
                    currency=txn.currency,
                    balance_after=txn.balance_after,
                    confidence=Decimal("0.95"),
                )
                for txn in seeded.transactions
            ),
            positions=(),
            confidence=Decimal("0.95"),
            balance_validated=True,
            warnings=(),
            review_reasons=(),
            provenance=SourceProvenance(
                intake_mode="pdf", method=ExtractionMethod.DETERMINISTIC, provider="test", model="test@1"
            ),
            statement_currency="SGD",
        )

    res_pdf, res_csv = _build_res(seeded_a), _build_res(seeded_b)
    await persist_statement_extraction_result(db, statement=pdf_month, result=res_pdf, source_trace_record_id=uuid4())
    await persist_statement_extraction_result(db, statement=csv_month, result=res_csv, source_trace_record_id=uuid4())
    pdf_month.status = BankStatementStatus.APPROVED
    pdf_month.stage1_reviewed_at = datetime.now(UTC)

    # PARSING status must fail closed
    csv_month.status = BankStatementStatus.PARSING
    await db.commit()
    with pytest.raises(ValidationFailedError, match="cannot be resolved while status is parsing"):
        await resolve_statement_conflicts(db, csv_id, user_id)
    await db.rollback()

    csv_month_row = await db.get(StatementSummary, csv_id)
    assert csv_month_row is not None
    csv_month_row.status = BankStatementStatus.PARSED
    await db.commit()

    # Stale expected_source_result_digest returns HTTP 409 / ConflictError
    stale_resp = await client.post(
        f"/statements/{csv_id}/conflict-resolutions",
        json={"expected_source_result_digest": "0" * 64},
    )
    assert stale_resp.status_code == status.HTTP_409_CONFLICT
    with pytest.raises(ConflictError, match="Extraction result changed"):
        await resolve_statement_conflicts(db, csv_id, user_id, expected_source_result_digest="0" * 64)
    await db.rollback()

    # Matching digest persists digest & matched sibling IDs
    ok_resp = await client.post(
        f"/statements/{csv_id}/conflict-resolutions",
        json={"expected_source_result_digest": res_csv.content_digest},
    )
    assert ok_resp.status_code == status.HTTP_200_OK and ok_resp.json()["resolved"] is True
    csv_month_row = await db.get(StatementSummary, csv_id)
    assert csv_month_row is not None
    meta = (csv_month_row.extraction_metadata or {}).get(STAGE1_CONFLICT_RESOLUTION_META_KEY)
    assert meta is not None
    assert meta["source_result_digest"] == res_csv.content_digest
    assert meta["matched_statement_ids"] == [str(pdf_id)]
    assert conflict_resolution_is_current(csv_month_row, res_csv.content_digest) is True
    assert conflict_resolution_is_current(csv_month_row, "c" * 64) is False


async def test_concurrent_cross_account_approvals_serialize_on_user_advisory_lock(db, test_user):
    """#2966: concurrent approvals across two accounts with identical rows serialize and block the second."""
    user_id = test_user.id
    s1 = await _month_on_account(db, user_id, "hash_2966_conc_a", "Concurrent Acct A", suffix="", last4="3301")
    s2 = await _month_on_account(db, user_id, "hash_2966_conc_b", "Concurrent Acct B", suffix="", last4="3302")
    s1_id, s2_id = s1.id, s2.id
    await add_reviewed_disposition_rule(
        db, user_id=user_id, keyword="paynow", account_type=AccountType.EXPENSE, category="TRANSFER_OUT"
    )
    await db.commit()

    maker = create_session_maker_from_db(db)

    async def _approve(stmt_id):
        async with maker() as session:
            return await approve_statement_workflow(
                session,
                stmt_id,
                user_id,
                dependencies=compose_statement_posting_dependencies(),
            )

    results = await asyncio.gather(_approve(s1_id), _approve(s2_id), return_exceptions=True)
    errors = [item for item in results if isinstance(item, Exception)]
    successes = [item for item in results if not isinstance(item, Exception)]

    assert len(successes) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], ValidationFailedError)
    assert "equal the rows of an approved statement" in str(errors[0])
    assert await _entry_count(db, user_id) == len(ROWS)
