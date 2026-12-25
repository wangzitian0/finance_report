# Red Lines

> **SSOT Key**: `security_red_lines` | What an agent never does in this repository. What the product may refuse is in [AGENTS.md](https://github.com/wangzitian0/finance_report/blob/main/AGENTS.md).

1. **No secrets in git**: no `.env`, `*.pem` or credential file.
2. **No real financial data** in code, fixtures, issues, PRs, commits or logs: no amounts, balances, account or card numbers, names, local paths or file names of real statements. Reproduce a bug with invented values. One exception: a case of `common/testing/data/files_to_report/` may name a document that an organisation published about itself (address, SHA-256, page numbers) and the totals of its own report. Nothing else of the document is committed.
3. **`Decimal` for money**, never `float`.
4. **Every journal entry balances**: `Assets = Liabilities + Equity + (Income - Expenses)` holds at any time.
5. **Frontend calls the API through `lib/api.ts`**, never raw `fetch()`.
6. **Every `sa.Enum` has an explicit `name="..."`.**
7. **A model recording comes from a real call** (`pytest --record-mode=rewrite <test>`), never by hand. Only `src/llm/extension/agent.py` calls the model SDK. PR CI spends no tokens.
8. **No transaction stays open over a call** to a model, storage or another service.
9. **Environment variables**: a backend variable has a type and a default in `apps/backend/src/config.py` and a line in `.env.example`; a `NEXT_PUBLIC_` variable is an `ARG`/`ENV` in `apps/frontend/Dockerfile`; a production value changes in a PR of [`infra2`](https://github.com/wangzitian0/infra2).
