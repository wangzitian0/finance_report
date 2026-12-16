"""Data types and canonical Domain / User-Case mappings for benchmark scenarios."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class CaseResult:
    case_id: str
    case_name: str
    status: str
    duration_seconds: float
    details: dict[str, Any] = field(default_factory=dict)
    error_message: str | None = None


UC_TO_DOMAIN: dict[str, str] = {
    "UC-01": "identity",
    "UC-02": "identity",
    "UC-03": "ledger",
    "UC-04": "ledger",
    "UC-22": "ledger",
    "UC-24": "ledger",
    "UC-25": "ledger",
    "UC-26": "ledger",
    "UC-28": "ledger",
    "UC-05": "extraction",
    "UC-06": "extraction",
    "UC-07": "extraction",
    "UC-08": "extraction",
    "UC-09": "extraction",
    "UC-10": "extraction",
    "UC-12": "extraction",
    "UC-13": "extraction",
    "UC-14": "extraction",
    "UC-15": "extraction",
    "UC-16": "extraction",
    "UC-18": "extraction",
    "UC-19": "extraction",
    "UC-20": "extraction",
    "UC-21": "reconciliation",
    "UC-23": "reconciliation",
    "UC-27": "reconciliation",
    "UC-29": "reconciliation",
    "UC-30": "reconciliation",
    "UC-31": "reconciliation",
    "UC-49": "reconciliation",
    "UC-32": "portfolio",
    "UC-33": "portfolio",
    "UC-34": "portfolio",
    "UC-38": "portfolio",
    "UC-39": "portfolio",
    "UC-35": "pricing",
    "UC-36": "pricing",
    "UC-37": "pricing",
    "UC-40": "reporting",
    "UC-41": "reporting",
    "UC-42": "reporting",
    "UC-43": "reporting",
    "UC-44": "reporting",
    "UC-45": "reporting",
    "UC-46": "reporting",
    "UC-47": "reporting",
    "UC-48": "reporting",
    "UC-17": "advisor",
    "UC-50": "advisor",
    "UC-11": "workflow",
}

UC_TO_CASES: dict[str, list[str]] = {
    "UC-05": ["1"],
    "UC-06": ["1"],
    "UC-07": ["2"],
    "UC-12": ["5"],
    "UC-13": ["1"],
    "UC-14": ["2"],
    "UC-16": ["2"],
    "UC-17": ["1"],
    "UC-21": ["2"],
    "UC-22": ["2"],
    "UC-23": ["2"],
    "UC-24": ["5"],
    "UC-25": ["5"],
    "UC-27": ["3"],
    "UC-29": ["3"],
    "UC-30": ["4"],
    "UC-31": ["3"],
    "UC-32": ["5"],
    "UC-34": ["5"],
    "UC-35": ["5"],
    "UC-36": ["5"],
    "UC-42": ["1", "4", "6"],
    "UC-43": ["1", "6"],
    "UC-44": ["1"],
    "UC-45": ["1"],
    "UC-47": ["5"],
    "UC-48": ["1", "5"],
    "UC-49": ["2"],
    "UC-50": ["1"],
}

DOMAIN_TO_CASES: dict[str, list[str]] = {
    "identity": [],
    "ledger": ["2", "5"],
    "extraction": ["1", "2", "5"],
    "reconciliation": ["2", "3", "4"],
    "portfolio": ["5"],
    "pricing": ["5"],
    "reporting": ["1", "4", "5", "6"],
    "advisor": ["1"],
    "workflow": [],
    "security": [],
    "platform": [],
}


def get_case_to_ucs() -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for uc_id, cases in UC_TO_CASES.items():
        for c in cases:
            out.setdefault(f"case_{c}", set()).add(uc_id)
    return out
