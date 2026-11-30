"""Environment tier resolution."""

from __future__ import annotations

from infra2_sdk.config import EnvironmentTier, resolve_tier


def resolve_tier_or_production(environment: str, *, github_actions: bool = False) -> EnvironmentTier:
    """Resolve deployment environment to an ``EnvironmentTier``, failing closed to ``PRODUCTION``."""
    try:
        return resolve_tier(environment, github_actions=github_actions)
    except ValueError:
        return EnvironmentTier.PRODUCTION
