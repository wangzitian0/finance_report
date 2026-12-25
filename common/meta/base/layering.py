"""Five-layer package topology source of truth (``meta < infra < middleware < domain < app``)."""

from __future__ import annotations

from typing import Literal, get_args

PackageClass = Literal["meta", "infra", "middleware", "domain", "app"]

LAYER_RANK: dict[str, int] = {
    layer: rank for rank, layer in enumerate(get_args(PackageClass))
}

PACKAGE_LAYER: dict[str, PackageClass] = {
    "meta": "meta",
    "audit": "infra",
    "llm": "infra",
    "observability": "infra",
    "platform": "infra",
    "runtime": "infra",
    "testing": "infra",
    "counter": "middleware",
    "advisor": "domain",
    "book": "domain",
    "extraction": "domain",
    "identity": "domain",
    "ledger": "domain",
    "portfolio": "domain",
    "pricing": "domain",
    "reconciliation": "domain",
    "reporting": "domain",
    "workflow": "domain",
    "backend": "app",
    "frontend": "app",
}

CQRS_PROJECTION_PACKAGES: frozenset[str] = frozenset({"workflow"})

PACKAGE_TO_GOVERNANCE_DOMAIN: dict[str, str] = {
    "meta": "platform",
    "audit": "platform",
    "llm": "platform",
    "observability": "platform",
    "platform": "platform",
    "runtime": "platform",
    "testing": "platform",
    "counter": "platform",
    "advisor": "advisor",
    "book": "book",
    "extraction": "extraction",
    "identity": "identity",
    "ledger": "ledger",
    "portfolio": "portfolio",
    "pricing": "pricing",
    "reconciliation": "reconciliation",
    "reporting": "reporting",
    "workflow": "workflow",
}
