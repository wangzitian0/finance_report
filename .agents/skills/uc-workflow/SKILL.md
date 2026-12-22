---
name: uc-workflow
description: Follow the MECE -> Domain / Invariant -> Test -> Code -> Doc order in finance_report, anchoring package specs in common/<pkg>/readme.md.
---

# Package workflow — Domains and User Cases (`UC-01`..`UC-50`)

The mandatory order is **MECE -> User Case / Domain -> Test -> Code -> Doc**. Slice work into non-overlapping, collectively exhaustive pieces before writing code.

See `docs/agents/orchestration.md` (work order), `common/testing/tdd.md` (two-layer contracts), and `common/meta/migration-standard.md` (canonical package list in `common/meta/base/layering.py::PACKAGE_LAYER`).

## Step 0 — route to the right axis

- **End-to-end business user cases (`UC-01`..`UC-50`)**: look the case up in `common/meta/data/user_cases.yaml`, specify `UC:` and `Driving Domain:` in your issue/PR, cover the journey in `tests/e2e/` or `tests/benchmarks/`, and mark the test that asserts the behaviour with `@pytest.mark.uc("UC-05")`. Never mark a test that does not assert it; `python -m common.testing.uc_report` shows which cases have proof.
- **Foundation work (`security` or `platform`)**: specify `Domain: security` or `Domain: platform` directly without inventing fake `UC-xx` entries, and update `common/platform/readme.md` or the owning security spec as appropriate.
- **Package contracts and specs**: update `common/<pkg>/readme.md` (and `common/<pkg>/contract/` or `common/<pkg>/conformance/` when used). Never duplicate test tables into markdown docs.

## Steps 1–4

1. **Register or update the Domain contract** in `common/<pkg>/readme.md`.
2. **Write the failing test first (🔴)** with synthetic or anonymized fixtures (`docs/agents/red-lines.md`).
3. **Write minimal code to pass (🟢).**
4. **Sync docs**: update `common/<pkg>/readme.md` if domain behavior changed.

## Verification

- Focused TDD uses single-process, coverage-free pytest per Root rule.
- No git hook runs the static preflight: run `make check` before `git push`.
