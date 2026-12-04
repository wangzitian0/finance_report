"""Data types and canonical Domain / User-Case mappings for benchmark scenarios."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

FLOWS_SSOT_PATH = (
    Path(__file__).resolve().parents[2] / "common/meta/flows/user_cases_ssot.json"
)


@dataclass
class CaseResult:
    case_id: str
    case_name: str
    status: str
    duration_seconds: float
    details: dict[str, Any] = field(default_factory=dict)
    error_message: str | None = None


def _read_registry(path: Path) -> list[dict[str, Any]]:
    try:
        domains = json.loads(path.read_text(encoding="utf-8"))["domains"]
        if not isinstance(domains, list):
            raise TypeError("domains must be a list")
        return domains
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(
            f"Cannot read the Domain/User-Case SSOT registry {path}: {type(exc).__name__}: {exc}"
        ) from exc


def load_uc_to_domain(path: Path = FLOWS_SSOT_PATH) -> dict[str, str]:
    try:
        out: dict[str, str] = {}
        for d in _read_registry(path):
            domain_id = str(d["id"])
            for uc in d.get("user_cases", ()):
                uc_id = str(uc["uc_id"])
                out[uc_id] = str(uc.get("driving_domain") or domain_id)
        return out
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            f"Cannot read the Domain/User-Case SSOT registry {path}: {type(exc).__name__}: {exc}"
        ) from exc


def load_uc_to_cases(path: Path = FLOWS_SSOT_PATH) -> dict[str, list[str]]:
    try:
        out: dict[str, list[str]] = {}
        for d in _read_registry(path):
            for uc in d.get("user_cases", ()):
                uc_id = str(uc["uc_id"])
                cases = uc["benchmark_cases"]
                if not isinstance(cases, list) or not all(
                    isinstance(c, str) and c for c in cases
                ):
                    raise ValueError(f"Invalid benchmark_cases for item {uc_id}")
                if not cases:
                    continue
                out[uc_id] = list(cases)
        return out
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(
            f"Cannot read the Domain/User-Case SSOT registry {path}: {type(exc).__name__}: {exc}"
        ) from exc


def load_domain_to_cases(path: Path = FLOWS_SSOT_PATH) -> dict[str, list[str]]:
    try:
        out: dict[str, list[str]] = {}
        for d in _read_registry(path):
            domain_id = str(d["id"])
            collected: set[str] = set()
            for uc in d.get("user_cases", ()):
                for c in uc.get("benchmark_cases", ()):
                    if isinstance(c, str) and c:
                        collected.add(c)
            out[domain_id] = sorted(
                collected, key=lambda c: (int(c), "") if c.isdigit() else (10**9, c)
            )
        return out
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(
            f"Cannot read the Domain/User-Case SSOT registry {path}: {type(exc).__name__}: {exc}"
        ) from exc


UC_TO_DOMAIN: dict[str, str] = load_uc_to_domain()
UC_TO_CASES: dict[str, list[str]] = load_uc_to_cases()
DOMAIN_TO_CASES: dict[str, list[str]] = load_domain_to_cases()


def get_case_to_ucs() -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for uc_id, cases in UC_TO_CASES.items():
        for c in cases:
            out.setdefault(f"case_{c}", set()).add(uc_id)
    return out
