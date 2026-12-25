from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from src.config import settings
from src.extraction import (
    DispositionContext,
    DispositionMode,
    DispositionPolicy,
    DispositionStatus,
    EconomicIntent,
    IntentProposal,
    IntentProposalOrigin,
    StatementTransaction,
    TransactionDirection,
    current_statement_disposition_policy_snapshot,
)
from src.extraction.extension.disposition_policy import statement_disposition_policy_for_user


@pytest.mark.parametrize(
    ("updates", "error"),
    [
        ({"schema_version": "2"}, ValueError),
        ({"policy_version": ""}, ValueError),
        ({"mode": "enforce"}, TypeError),
        ({"machine_confidence_threshold": Decimal("1.01")}, ValueError),
        ({"unknown_intent_outcome": "accept"}, ValueError),
        ({"live_llm_proposals_enabled": 1}, TypeError),
        ({"deployment_git_sha": ""}, ValueError),
    ],
)
def test_statement_disposition_policy_snapshot_rejects_invalid_contract_values(updates, error):
    with pytest.raises(error):
        replace(current_statement_disposition_policy_snapshot(), **updates)


async def test_extraction_auto_accept_8_snapshot_records_user_classification_setting(db, test_user, monkeypatch):
    monkeypatch.setattr(settings, "enable_ai_classification", True)
    test_user.ai_settings = {"enable_ai_classification": False}
    await db.flush()
    off_snap = current_statement_disposition_policy_snapshot(
        policy=await statement_disposition_policy_for_user(db, test_user.id)
    )
    test_user.ai_settings = {"enable_ai_classification": True}
    await db.flush()
    on_snap = current_statement_disposition_policy_snapshot(
        policy=await statement_disposition_policy_for_user(db, test_user.id)
    )
    assert (off_snap.live_llm_proposals_enabled, on_snap.live_llm_proposals_enabled) == (False, True)
