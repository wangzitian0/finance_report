# Finance Report — Agent & Contributor Guide

> **Rule source**: This repository owns its own `AGENTS.md` directly.
> **Merge authority**: Deliverable = CI-passing PR merged autonomously when [docs/contributing/branch-policy.md](docs/contributing/branch-policy.md) §4 holds. Gate code, workflows, and release code merge after the independent review required by `Production reservation`.
> **Production here**: the infra2 workflow `reconcile-iac-inputs.yml` with `promote_prod=true`.
> **Checklist & Language**: Read [Main line](#main-line) first. Write code, PRs, commits, issues, and docs in **English**.

## Production reservation

The single definition of the production reservation. Other tiers, skills and gates point here.

- **Only a production change returns to the owner.** A production change alters what production runs or stores (deploy, promote or apply to production; production secret write; manual production data write or deletion; production DNS, route or host change; unrecallable release; or scheduled unapproved production code). Each Repo tier names its production paths. A path can be a merge or a release-checkout pull.
- **Approval:** the owner approves the exact commit SHA or release tag of each production change, and is present when it runs. A "deploy" reply covers only the release that it names. Immediately before a production dispatch, get a live reply from the owner.
- **Self-guard:** an edit that removes, narrows or redefines the production reservation needs the owner's approval of its head SHA. This includes an edit that makes fewer production runs wait for the owner (deploy-path approval check, production job classification, or production environment settings). It also covers removing or weakening a pin of this section, its pin test, or the required check that runs the test.
- **Everything else is the agent's:** in any repository the owner owns, every non-production change (including `dev_env` outside the self-guard), staging and canary deploy, release tag, rule text, skill, gate/release code, and required-check edit. Before merging gate or release code, an independent read-only reviewer inspects the head SHA and states whether the gate gets stricter, equal or looser. A looser edit in the self-guard follows the self-guard.
- **Every other hold is a defect:** a rule, skill, label or gate holding non-production work for the owner is a defect. Do the work, then fix the hold. `ws_owner_scope` fails on it.

## Main line

**Files in, reports out.** A user uploads statements and reads right reports. Work that does not move this waits. The top-level design is [vision.md](vision.md), and it is fixed: a fault becomes an issue, and a reason to change the design is talked over with the owner first.

The pipeline runs one way, in four steps. A step reads the step before it and writes only its own records. No step changes an earlier one.

1. **Raw rows.** Every line of every file is one row with its own ID. A row is added, never merged and never edited.
2. **Resolution.** All rows of all accounts are read together: which rows are one event, which two are a transfer between own accounts. The answer and its reason are records of their own, and can be taken back.
3. **Accounts.** An event gets a category. A payer is judged once, not once per row, and a person's answer wins. What a row does not say is marked `to confirm`.
4. **Reports.** They add up the events. They guess nothing.

**Four numbers** say whether a pipeline change is good. The PR states them before and after. The first three come from real files, with `python -m common.testing.files_to_report`:

- difference between the reports and the owner's own;
- own transfers booked as income or spending;
- share of the money that has a real category;
- lines of code between reading a file and the reports.

They are shown, and they block nothing.

## What the code may refuse

Only these. Everything else is booked, marked `to confirm`, and shown to the person:

1. An amount held as `float`: use `Decimal`.
2. A journal entry whose debits and credits differ.
3. Data of another user.
4. A file that cannot be read at all, and a request that is malformed or names something that does not exist.

A new guard, lock, fallback, retry or exception class names in its PR the real file or the real incident that needs it. One that cannot name it is not added, and one found in the code without it is deleted.

## How to work

- **Delete first.** A PR that adds a path removes the one it replaces, or names the PR that will. Do not add a rule to old code to protect old code.
- **Test through the product.** Upload files and read reports over the API. Do not test private functions, and do not write a test for a checker. A test that only fails because the inside changed is deleted with the inside.
- **One pass.** A corner found on the way becomes an issue. It is fixed now only when a real file hits it on the main line. Product code gets no extra review rounds: CI decides.
- **Docs say what the product does**, in the `readme.md` of the package. They do not list cases, locks or history.
- Before `git push`, run the tests of the change and `make check`. CI runs the full suites.
- Repository red lines (secrets, real financial data, frontend `fetch`, enum names, recordings): [docs/agents/red-lines.md](docs/agents/red-lines.md).

## Branch, PR, and Merge Rules

Full policy: **[docs/contributing/branch-policy.md](docs/contributing/branch-policy.md)**

- No direct commits to `main`. Conflict-free PRs (`MERGEABLE`, `CLEAN` or `BEHIND <= 24h`) merge without rebasing; rebase only on `DIRTY` conflicts or `> 24h` behind `main`.
- **Weighted review gate:** Unresolved review threads use literal `severity:` weights (`high = 1.0`, `middle`/`medium = 0.5`, `low = 0.25`, unlabelled = `0.5`); `>= 1.0` blocks (`ws-pr-gate`). Reply with evidence before resolving; Copilot review is optional and non-blocking.
- A merge that reaches **production** is a production change (Root section `Production reservation`). Only a production change waits for the user. Protected files follow the checklist in [branch-policy.md](docs/contributing/branch-policy.md) §4.
- Sub-issues close once Stage 1 merges and a passing `smoke` reality probe completes (`ws-delivery-status --assert-complete --reality-probe`); `infra2` `release-train` handles Staging verification and `[PROD GATEKEEPER]` (`deploy vX.Y.Z`).
- Use `ws-pr-gate` or GitHub events for open PRs (no foreground watch loops). Add `_issue<N>_` worktree naming (`finance_report_issue1234_infra`), PR title scope `[$(basename ...)] ...`, and keep `ongoing` on open PRs only.

## Agent Architecture & Writing

- Orchestrate in the host runtime's main loop and delegate read-only searches or isolated edits to host-native subagents per Root. Skills: **[.agents/skills/](.agents/skills/)**.
- **UI proof:** Before/after `ux-review` captures pass on simulator or browser with an independent read-only check before any UI change reaches production.
- **Plain facts & performance:** State exact files, commands, exit codes, and year-scale control-sampled metrics when claiming latency improvements. Avoid banned jargon (`orthogonal`, `ontology planes`, `terminal residue`, `epistemic layer`, `emergence`, `empowerment`, `touchpoint`, `paradigm shift`).

## Load on demand

| Topic | Read |
|---|---|
| Goal and top-level design | [`vision.md`](vision.md) |
| Repo overview & stack | [`README.md`](README.md) |
| Package hierarchy & schema | [`common/meta/readme.md`](common/meta/readme.md) · [`common/meta/schema.md`](common/meta/schema.md) |
| Dev commands & environments | [`common/meta/development.md`](common/meta/development.md) · [`common/runtime/environments.md`](common/runtime/environments.md) |
| CI & Deployment | [`common/testing/ci-cd.md`](common/testing/ci-cd.md) · [`common/runtime/deployment.md`](common/runtime/deployment.md) |
| Red lines | [`docs/agents/red-lines.md`](docs/agents/red-lines.md) |
