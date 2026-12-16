.PHONY: help install dev lint format check pre-commit clean

help:
	@echo "Finance Report - Development Commands"
	@echo ""
	@echo "Setup:"
	@echo "  make install      Install all dependencies + pre-commit hooks"
	@echo "  make pre-commit   Install pre-commit hooks only"
	@echo ""
	@echo "Development:"
	@echo "  make dev          Start backend + frontend dev servers"
	@echo "  make backend      Start backend only"
	@echo "  make frontend     Start frontend only"
	@echo ""
	@echo "Quality:"
	@echo "  make lint         Run linters (ruff check/format + eslint)"
	@echo "  make format       Auto-format code"
	@echo "  make check        Run all static checks (preflight)"
	@echo ""
	@echo "Utilities:"
	@echo "  make env-check    Validate env var consistency"
	@echo "  make clean        Clean generated files"

install:
	bash common/runtime/shell/bootstrap.sh

pre-commit:
	uvx pre-commit install
	@echo "Pre-commit hooks installed"

dev:
	@echo "Starting dev servers (use Ctrl+C to stop)..."
	@trap 'kill 0' INT; \
	(cd apps/backend && uv run uvicorn src.main:app --reload --port 8000) & \
	(cd apps/frontend && npm run dev) & \
	wait

backend:
	cd apps/backend && uv run uvicorn src.main:app --reload --port 8000

frontend:
	cd apps/frontend && npm run dev

lint:
	cd apps/backend && uv run ruff check src tests && uv run ruff format src tests --check
	cd apps/frontend && npm run lint

format:
	cd apps/backend && uv run ruff check src/ --fix
	cd apps/backend && uv run ruff format src/
	@cd apps/frontend && npm run lint -- --fix || { \
		echo ""; \
		echo "⚠️  Some ESLint issues could not be auto-fixed"; \
		echo "   Run 'npm run lint' in apps/frontend to see details"; \
	}

check:
	uv run --project apps/backend python -m common.testing.preflight --tier=static
	@echo "✅ All checks passed"

env-check:
	uv run --project apps/backend python -m common.testing.preflight --gate env-manifests
	uv run --project apps/backend python -m common.testing.preflight --gate runtime-hooks-manifest

clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .ruff_cache -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete 2>/dev/null || true
	rm -rf apps/backend/.coverage apps/backend/coverage.* 2>/dev/null || true
	rm -rf apps/frontend/.next 2>/dev/null || true
	@echo "✅ Cleaned"
