<a id="package-model"></a>
# Package model — a package is a DDD bounded context

SSOT for package structure, five-layer DAG topology (`meta < infra < middleware < domain < app`), and business user-case governance. The user-case registry is [`data/user_cases.yaml`](./data/user_cases.yaml) (id, title, level, domain); tests claim a case with `@pytest.mark.uc`, and [`common/testing/uc_report.py`](../testing/uc_report.py) reports the proof each case has.

## What a package is

Each package under `common/<pkg>/` contains `readme.md` documenting its ubiquitous language (`todo.md` is forbidden). Implementations live under `apps/backend/src/<pkg>/` and `apps/frontend/src/lib/<pkg>/`, converging into `base` (pure), `extension` (impure adapters/ports), and `data` (read projections).

## Five-layer topology

`PACKAGE_LAYER` (`common/meta/base/layering.py`) assigns every package to `meta` (L0), `infra` (L1), `middleware` (L2), `domain` (L3), or `app` (L4), defining the downward dependency DAG across package specs (`common/<pkg>/readme.md`) and implementations (`apps/backend/src/<pkg>/`).

See: [`migration-standard.md`](./migration-standard.md) · [`../../vision.md`](../../vision.md) · [`../../docs/project/traceability-exceptions.md`](../../docs/project/traceability-exceptions.md)
