# Finance Report

[![CI](https://github.com/wangzitian0/finance_report/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/wangzitian0/finance_report/actions/workflows/ci.yml)
[![Docs](https://github.com/wangzitian0/finance_report/actions/workflows/docs.yml/badge.svg?branch=main)](https://github.com/wangzitian0/finance_report/actions/workflows/docs.yml)

Upload the statements of all your accounts, get one set of reports: balance sheet,
income statement, cash flow and holdings. The aim is that more model tokens make
them more right.

The goal, the four steps from file to report and the owner of each decision are on
one page: [`vision.md`](vision.md). The packages are listed in
[`common/readme.md`](common/readme.md).

## Model Recordings

- **Persist real LLM outputs (`tests/**/cassettes/`)**: Generalization belongs to the LLM; a committed VCR recording freezes one real provider exchange to verify the request body and the wiring. **Never hand-write a recording** — always record it through real execution (`pytest --record-mode=rewrite <test>`).
- **Zero-token deterministic PR CI**: Development/PR CI runs the recorded tests with `--record-mode=none` (zero network, zero API key) and a fake model elsewhere, through the real extraction/conform/approval pipeline. Never bypass extraction post-processing when testing a stored reading.
- **Live-token Staging E2E, Smoke & 3-Statement Oracle (`staging.post` / `scheduled_audit`)**: Deployed Staging hooks (`runtime-hooks.manifest.json`) run with real tokens (`LLM_API_KEY`, `glm-5.3-flash`) to execute live E2E journeys, the 20-PDF 7-invariant 3-Statement Oracle (`tests/benchmarks/pdf_corpus_oracle.py`), and the Business Scenario Benchmark (`tests/benchmarks/run_financial_scenario_benchmark.py`).

See [`common/llm/readme.md#recordings`](common/llm/readme.md#recordings) and [`common/testing/ci-cd.md`](common/testing/ci-cd.md).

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
                 # ledger, extraction, llm, ...) and shared cross-cutting validators
docs/project/    # Index of packages and user cases
```

## Key Links

| Resource | Purpose |
|---|---|
| [vision.md](vision.md) | Goal and top-level design |
| [docs/project/](docs/project/) | Index of packages and user cases |
| [common/readme.md](common/readme.md) | The packages |
| [docs/index.md](docs/index.md) | Documentation portal and system architecture |
| [docs/agents/](docs/agents/) | Agent workflow and red-line rules |

## License

MIT
