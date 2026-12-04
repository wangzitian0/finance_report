---
name: uc-workflow
description: Follow the MECE -> User Case / Domain -> Test -> Code -> Doc order in finance_report, anchoring user cases in common/meta/flows/user_cases_ssot.json and package specs in common/<pkg>/readme.md.
---

# Package workflow — Domains and User Cases (`UC-01`..`UC-50`)

The mandatory order is **MECE -> User Case / Domain -> Test -> Code -> Doc**. Slice work into non-overlapping, collectively exhaustive pieces before writing code.

See `docs/agents/orchestration.md` (work order), `common/testing/tdd.md` (two-layer contracts), and `common/meta/migration-standard.md` (canonical package list in `common/meta/base/layering.py::PACKAGE_LAYER`).

## Step 0 — route to the right axis

- **End-to-end business user cases (`UC-01`..`UC-50`)**: specify `UC:` and `Driving Domain:` in your issue/PR, and update `common/meta/flows/user_cases_ssot.json` (`uc_id`, `level`, `required_proof_mode`, `driving_domain`, `supporting_domains`, refs). Regenerate `docs/reference/user-cases.md` with `python -m common.meta.extension.generate_user_cases_doc`.
- **Foundation work (`security` or `platform`)**: specify `Domain: security` or `Domain: platform` directly without inventing fake `UC-xx` entries, and update `common/testing/invariant_core.py` or `common/platform/readme.md` as appropriate.
- **Package contracts and specs**: update `common/<pkg>/readme.md` (and `common/<pkg>/contract/` or `common/<pkg>/conformance/` when used). Never duplicate test tables into markdown docs.

## Steps 1–4

1. **Register or update the User Case / Domain contract** in `common/meta/flows/user_cases_ssot.json` and `common/<pkg>/readme.md`.
2. **Write the failing test first (🔴)** with synthetic or anonymized fixtures (`docs/agents/red-lines.md`).
3. **Write minimal code to pass (🟢).**
4. **Sync docs**: update `common/<pkg>/readme.md` and regenerate `docs/reference/user-cases.md` if `user_cases_ssot.json` changed.

## Verification

- Focused TDD uses single-process, coverage-free pytest per Root rule.
- `git push` runs `common/testing/preflight.py --tier=static` via `pre-commit` (cached per worktree tree/HEAD).
