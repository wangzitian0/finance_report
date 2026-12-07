"""Extraction account statement coverage value objects."""

from __future__ import annotations

from datetime import date
from enum import Enum
from uuid import UUID

from src.platform import BaseResponse, CurrencyCode, MoneyAmount


class AccountCoverageCadence(str, Enum):
    MONTHLY = "monthly"
    DAILY_SNAPSHOT = "daily_snapshot"


class AccountCoverageIssueType(str, Enum):
    GAP = "gap"
    OVERLAP = "overlap"
    DUPLICATE_PERIOD = "duplicate_period"
    OPENING_BALANCE_MISMATCH = "opening_balance_mismatch"


class AccountCoverageIssue(BaseResponse):
    type: AccountCoverageIssueType
    severity: str
    currency: CurrencyCode
    period_start: date
    period_end: date
    statement_id: UUID | None = None
    previous_statement_id: UUID | None = None
    expected_opening_balance: MoneyAmount | None = None
    actual_opening_balance: MoneyAmount | None = None
    delta: MoneyAmount | None = None


class AccountCoverageResponse(BaseResponse):
    account_id: UUID
    account_name: str
    currency: CurrencyCode
    cadence: AccountCoverageCadence
    latest_source_date: date | None = None
    latest_confirmed_balance: MoneyAmount | None = None
    stale_after_days: int
    is_stale: bool
    has_daily_snapshot_override: bool
    coverage_complete: bool
    issues: list[AccountCoverageIssue]


class AccountCoverageListResponse(BaseResponse):
    items: list[AccountCoverageResponse]
    total: int
    as_of: date
