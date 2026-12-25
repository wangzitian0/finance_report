<a id="package-model"></a>
# How a package is built

A package exists because it owns a decision; the list is in [`vision.md`](../../vision.md#one-owner-for-each-decision). Its form serves that and is not a goal.

- `common/<pkg>/readme.md` says what the package does. The code is in `apps/backend/src/<pkg>/` and `apps/frontend/src/lib/<pkg>/`.
- `base` is pure and does no I/O. `extension` reads and writes: services, ORM models, adapters. `data` holds read projections.
- Imports go down: `meta < infra < middleware < domain < app` ([`base/layering.py`](./base/layering.py)). Other packages, `routers/` and `schemas/` use what `__init__.py` exports.
- A foreign key to the table of another package is allowed, a `relationship()` is not.
- The user cases are listed in [`data/user_cases.yaml`](./data/user_cases.yaml), and a test names its case with `@pytest.mark.uc`.
