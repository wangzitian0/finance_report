# Two-Layer Contract & Flow Test Workflow

> **SSOT Key**: `tdd-transformation`

## Canonical Hierarchy

- **Domain invariants**: Verified directly in each package's backend/frontend test suite and enforced structurally by `common.meta.extension.check_app_boundary`, `common.meta.extension.check_base_purity`, and `common.meta.extension.check_tier_imports`. Core financial and security invariants are pinned in [`common/testing/invariant_core.py`](./invariant_core.py) (`pytest -m invariant_core`).
- **User Cases & Domains**: `common/meta/flows/user_cases_ssot.json` owns the 50 end-to-end `UC-01..UC-50` journeys (`core`/`edge`) across 11 canonical Domains (`8` business + `workflow` + foundation `security`/`platform`).
- **Documentation boundary**: Keep package specs in `common/<pkg>/readme.md`; never mirror test tables into markdown docs.

## Proof Semantics & Local Checks

Tests prove real invariants or user-case journeys (`expect(true).toBe(true)`, stubs, and pure `pass` violate testing discipline). Exception infrastructure files are classified in [`docs/project/traceability-exceptions.md`](../../docs/project/traceability-exceptions.md). Coverage metrics report to the quality dashboard from `apps/backend/pyproject.toml` and `apps/frontend/vitest.config.ts` without blocking thresholds.
