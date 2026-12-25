# GitHub Copilot Instructions for Finance Report

**Read [AGENTS.md](../AGENTS.md) first**: the main line, what the code may refuse, and the
branch and PR rules.

This file deliberately holds **no project facts** (stack versions, paths,
model names, thresholds). A duplicated-facts file drifts silently and feeds
auto-review wrong context — this one previously claimed Next.js 14, a retired
auth library, and non-existent frontend paths. Facts live with their owners:

- Product goal & culture → [`vision.md`](../vision.md)
- Shared domain specifications & vocabulary → each package's `common/<pkg>/readme.md`
  (membership in [`common/meta/base/layering.py`](../common/meta/base/layering.py))
- Security & integrity hard stops → [`docs/agents/red-lines.md`](../docs/agents/red-lines.md)
- Tech stack & commands → [`README.md`](../README.md)

Review guidance: say where a change makes a report wrong, or breaks a red line (Decimal for
money, balanced entries, explicit `sa.Enum` names, no raw `fetch()` in frontend, no real
financial data in any artifact). Do not ask for more guards, fallbacks or tests of
internals. All output in English.
