# Traceability Exceptions

Tests and helpers in this exception policy are test infrastructure (`conftest.py`, `factories.py`, `query_budget.py`, `__init__.py`) or cross-cutting tooling/contract tests (`tests/tooling/*`, `tests/e2e/conftest.py`, `apps/frontend/src/__tests__/helpers/`). They support shared test execution rather than product user-case journeys.

See [common/testing/ci-cd.md](../../common/testing/ci-cd.md).
