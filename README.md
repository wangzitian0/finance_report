# Finance Report

[![CI](https://github.com/wangzitian0/finance_report/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/wangzitian0/finance_report/actions/workflows/ci.yml)
[![Docs](https://github.com/wangzitian0/finance_report/actions/workflows/docs.yml/badge.svg?branch=main)](https://github.com/wangzitian0/finance_report/actions/workflows/docs.yml)

Personal finance system for accurate, auditable asset reporting and generated
personal financial-report packages: double-entry bookkeeping, statement import,
reconciliation, reports, AI-assisted review, and portfolio tracking.

## Operating Model

Engineering truth uses a streamlined two-layer model:

```text
vision.md -> bounded-context invariants & tests -> user_cases_ssot.json -> UI / API / E2E
```

- **README** is the project entry point: governance checks, architecture map,
  and local development commands.
- **Layer 1 — Bounded Contexts & Structural Boundaries** (`common/<pkg>/`,
  `apps/backend/src/<pkg>/`): each package owns its domain rules, verified by
  executable domain tests and structural boundary guards
  (`common/meta/extension/check_app_boundary.py`, `common/meta/extension/check_base_purity.py`,
  `common/meta/extension/check_tier_imports.py`).
- **Layer 2 — Business User Cases** (`common/meta/flows/user_cases_ssot.json`):
  owns the 50 end-to-end business user cases (`UC-01..UC-50` across 8 domains),
  binding UI routes, backend endpoints, and backend/frontend/E2E tests (see
  [`docs/reference/user-cases.md`](docs/reference/user-cases.md)).
- **Project governance index** (`docs/project/README.md`): links domain package
  specs, milestone trackers, and project audit reports.

`vision.md` is intentionally different. It owns the product's north-star goal
and culture — the axioms, trade-off rules, and decision filter for ambiguous
product and architecture choices. It guides endless iteration, but it does not
own implementation status.

## Structure & SSOT Layers

| Layer | Owner | What It Shows | Proof / Guard |
|---|---|---|---|
| Goal & culture | `vision.md` | North-star goal, axioms, trade-off rules, and direction for ambiguous choices | Decision filter |
| Bounded contexts & boundaries | `common/<pkg>/`, `apps/backend/src/<pkg>/` | Package specs (`readme.md`) and five-layer dependency/purity boundaries | `check_app_boundary.py`, `check_base_purity.py`, `check_tier_imports.py` |
| Business user cases | `common/meta/flows/user_cases_ssot.json` | 50 end-to-end business user cases (`UC-01..UC-50`) across 8 domains | `tests/tooling/test_user_cases_consistency.py` |
| Project governance index | `docs/project/README.md` | Milestone tracker, domain package index, and audit reports | [Project Index](docs/project/README.md) |

Implementation facts live in code and executable tests rather than prose.

### LLM & Data-Driven Verification Guardrail

- **Persist real LLM outputs (`tests/**/cassettes/`)**: Generalization belongs to the LLM; a committed VCR recording freezes one real provider exchange to verify the request body and the wiring. **Never hand-write a recording** — always record it through real execution (`pytest --record-mode=rewrite <test>`).
- **Zero-token deterministic PR CI (`ci.pre` / `ci.post`)**: Development/PR CI runs the recorded tests with `--record-mode=none` (zero network, zero API key) and a fake model elsewhere, through the real extraction/conform/approval pipeline. Never bypass extraction post-processing when testing a stored reading.
- **Live-token Staging E2E, Smoke & 3-Statement Oracle (`staging.post` / `scheduled_audit`)**: Deployed Staging hooks (`runtime-hooks.manifest.json`) run with real tokens (`LLM_API_KEY`, `glm-5.3-flash`) to execute live E2E journeys, the 20-PDF 7-invariant 3-Statement Oracle (`tests/benchmarks/pdf_corpus_oracle.py`), and the Business Scenario Benchmark (`tests/benchmarks/run_financial_scenario_benchmark.py`).

See [`common/llm/readme.md#recordings`](common/llm/readme.md#recordings) and [`common/testing/ci-cd.md`](common/testing/ci-cd.md).

## Architecture & Package Map

Bounded-context specs live in [`common/readme.md`](common/readme.md) and [`docs/project/README.md`](docs/project/README.md). Live tracker status lives in GitHub Issues and CI outputs.

## Core Business Journeys

The 50 end-to-end business user cases live in [`common/meta/flows/user_cases_ssot.json`](common/meta/flows/user_cases_ssot.json) and are documented in [`docs/reference/user-cases.md`](docs/reference/user-cases.md). Six core financial outcomes anchor E2E and benchmark proof:

| Outcome ID | Purpose |
|---|---|
| `personal-financial-report-package` | Generated personal report package with statements, schedules, notes, and source traceability |
| `asset-distribution-net-worth` | Asset distribution, liabilities, and as-of net worth |
| `monthly-income-spending` | Current-period income, expenses, and net income |
| `investment-performance` | Portfolio import, valuation, and performance proof path |
| `annualized-income-long-term` | Salary, dividends, ESOP/restricted holdings, and long-term income proof path |
| `source-ledger-report-traceability` | Source document -> ledger -> report traceability |

## Quick Start

Host prerequisites:

- A POSIX shell: macOS Terminal, Linux, or WSL Ubuntu
- Bash, Git, and curl in that same shell
- Docker Desktop with WSL integration or Podman for backend/full tests, local
  infrastructure, and smoke tests

The project bootstrap command installs or verifies the repo-pinned user-space
toolchain: uv, Python, nvm/Node.js, backend dependencies, frontend
dependencies, and pre-commit hooks.

```bash
git clone https://github.com/wangzitian0/finance_report.git
cd finance_report

bash common/runtime/shell/bootstrap.sh
make dev
```

Windows developers should run project commands inside WSL Ubuntu. Windows
PowerShell, Git Bash, Scoop-installed Python/uv, and the Codex Windows runner do
not share PATH entries or Python/Node packages with WSL. From PowerShell, enter
the project through WSL explicitly:

```powershell
wsl.exe -d Ubuntu --cd /home/<user>/workspace/finance_report --exec /bin/bash -lc "bash common/runtime/shell/bootstrap.sh"
```

Open <http://localhost:3000>.

## Development Commands

```bash
make dev                   # Start local development environment
make backend               # Backend only
make frontend              # Frontend only

make lint                  # Lint all workspaces
make format                # Lint and auto-fix where supported

uv run --directory apps/backend pytest -n0 --no-cov -o addopts= <file>::<test> -x  # Focused backend test
python -m common.runtime.dev.cli test --e2e    # Root deployment E2E tests

python -m common.runtime.dev.cli build         # Build frontend
make clean                 # Clean local resources
```

Local fast feedback is advisory. PR CI is the authoritative merge gate, and
Staging and production provide deployed-environment proof. Use
risk-triggered escalation for accounting, reconciliation, schema, API, shared
tooling, Docker, workflow, environment, or deploy changes; see
`common/testing/ci-cd.md`.

See `common/meta/development.md` for environment details and `common/testing/ci-cd.md`
for CI gates.

## Architecture

```text
apps/
├── backend/     # FastAPI + SQLAlchemy + PostgreSQL
└── frontend/    # Next.js + TypeScript

common/          # Bounded-context domain specs (meta, testing, runtime,
                 # ledger, extraction, llm, ...), meta/flows/user_cases_ssot.json,
                 # and shared cross-cutting validators
docs/project/    # Project governance index and audit reports
```

## Key Links

| Resource | Purpose |
|---|---|
| [vision.md](vision.md) | Decision filter and long-term direction |
| [common/meta/flows/user_cases_ssot.json](common/meta/flows/user_cases_ssot.json) | 50 end-to-end business user cases SSOT ([docs/reference/user-cases.md](docs/reference/user-cases.md)) |
| [docs/project/](docs/project/) | Project governance index and audits |
| [common/readme.md](common/readme.md) | Bounded-context architecture and structural boundary guards |
| [docs/index.md](docs/index.md) | Documentation portal and system architecture |
| [docs/agents/](docs/agents/) | Agent workflow and red-line rules |

## License

MIT
