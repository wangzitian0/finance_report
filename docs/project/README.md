# Project Overview

Package specifications live in [common/readme.md](../../common/readme.md) (`common/<pkg>/readme.md`), and end-to-end business journeys (`UC-01..UC-50` across 11 canonical Domains) live in [user-cases.md](../reference/user-cases.md) (`common/meta/flows/user_cases_ssot.json`). Live delivery status lives in GitHub issues and CI outputs.

## Current Milestone: Usable

Tracked by [milestone "Usable: a year of real data on prod"](https://github.com/wangzitian0/finance_report/milestone/1) — tracked through Domain Health + live User Case verification in `quality_board.py`.

## Domain Package Index

| Domain | Package Spec |
|---|---|
| Double-entry bookkeeping | [`common/ledger/readme.md`](../../common/ledger/readme.md) |
| Statement parsing & extraction | [`common/extraction/readme.md`](../../common/extraction/readme.md) |
| Reconciliation engine | [`common/reconciliation/readme.md`](../../common/reconciliation/readme.md) |
| Reports & framework policy | [`common/reporting/readme.md`](../../common/reporting/readme.md) |
| Portfolio & asset lifecycle | [`common/portfolio/readme.md`](../../common/portfolio/readme.md) · [`common/pricing/readme.md`](../../common/pricing/readme.md) |
| AI advisor & LLM runtime | [`common/advisor/readme.md`](../../common/advisor/readme.md) · [`common/llm/readme.md`](../../common/llm/readme.md) |
| Workflow events | [`common/workflow/workflow-events.md`](../../common/workflow/workflow-events.md) |
| Platform, identity & observability | [`common/platform/readme.md`](../../common/platform/readme.md) · [`common/identity/readme.md`](../../common/identity/readme.md) · [`common/observability/observability.md`](../../common/observability/observability.md) |
| Testing & meta contracts | [`common/testing/ci-cd.md`](../../common/testing/ci-cd.md) · [`common/meta/readme.md`](../../common/meta/readme.md) |

## Reports & Governance

- [AUDITS.md](./AUDITS.md) · [DELIVERY_ENGINE_RECOMMENDATIONS.md](./DELIVERY_ENGINE_RECOMMENDATIONS.md) · [traceability-exceptions.md](./traceability-exceptions.md)
- [Project vision](../target.md) · [Package specs](../../common/readme.md) · [orchestration.md](../agents/orchestration.md)
