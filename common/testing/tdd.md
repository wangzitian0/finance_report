# Two-Layer Contract & Flow Test Workflow

> **SSOT Key**: `tdd-transformation`

## Canonical Hierarchy

- **Domain invariants**: Verified directly in each package's backend/frontend test suite under the layering rules in `common/meta/base/layering.py`.
- **End-to-End Journeys**: `tests/e2e/` and `tests/benchmarks/` verify cross-domain flows (`core`/`edge`) across business and foundation domains.
- **Documentation boundary**: Keep package specs in `common/<pkg>/readme.md`; never mirror test tables into markdown docs.

## Proof Semantics & Local Checks

Tests prove real invariants or user-case journeys (`expect(true).toBe(true)`, stubs, and pure `pass` violate testing discipline). Exception infrastructure files are classified in [`docs/project/traceability-exceptions.md`](../../docs/project/traceability-exceptions.md). Coverage metrics report to the quality dashboard from `apps/backend/pyproject.toml` and `apps/frontend/vitest.config.ts` without blocking thresholds.
