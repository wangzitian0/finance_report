---
name: ux-review
description: Persona-based UI/UX review ritual for finance_report — walk the core flows as an everyday (non-accountant) user on PC and mobile/PWA, find confusion points, and deliver an ROI-ranked issue set with acceptance criteria. Use when the user asks for a UX review from an ordinary-user or top-designer perspective, or after landing a UI-heavy change.
---

# UX Review — everyday-user persona, ROI-ranked output

Requested near-verbatim in 6 sessions before being encoded. The persona and
the deliverable format below are the user's own recurring spec.

## Persona

An everyday user, not an accountant. They want "how much money do I have,
where is it, what changed this month" answered in seconds. The machinery
(audit, confidence tiers, reconciliation, traceability) must be reachable but
never in the way — trust is shown at the moment of doubt, not up front.

## Standing design decisions (violating these = the finding)

- **Upload is ONE primary statement entry**, with CSV + Manual folded as
  secondary — never a flat list of parallel entries (`UC-05` / `UC-07`).
- **Mobile/PWA uses the bottom-tab IA**: Home · Chat · Add · Audit · More;
  machinery lives under the Audit hub (`common/meta/flows/user_cases_ssot.json`).
- **No internal jargon in UI copy** — no repo-speak (SSOT, AC, tier, layer-2);
  plain words an everyday user recognizes.
- Check the owning User Case in `common/meta/flows/user_cases_ssot.json` and
  `common/<pkg>/readme.md` before proposing IA changes.

## The walk

First-run → upload a statement → parse progress → review flagged items →
dashboard (net worth, distribution) → monthly income/spending → reports →
assistant. Do the full pass twice: PC viewport and mobile/PWA viewport.

Judge at each step: confusion points, dead ends, unexplained states, jargon,
trust moments (does a surprising number offer a path to its source?), and
whether the low-confidence tail — the only thing the user is *supposed* to
look at (vision Axiom B) — is actually the most visible thing.

## Deliverable format (the user's recurring spec)

Item → issue → action → goal → acceptance criteria, **ROI-ranked**. Merge
like-with-like: ~4-5 issues per round, non-overlapping with existing ones (amend,
don't duplicate). Screenshots must not contain real financial data (RL-6).

Behavior is proven by tests. **A UI change goes to production only when its before/after `ux-review` finds no core moment worse** (AGENTS.md), and an independent read-only reviewer checks the
captures. Recommend and rank; do not certify your own visual outcome as done.
