# `common/`: the packages

The top-level design is [`vision.md`](../vision.md): the goal, the four steps, and the one owner of each decision. This page is only the map.

Each `common/<pkg>/readme.md` says what the package does. The code is in `apps/backend/src/<pkg>` and `apps/frontend/src/lib/<pkg>`. How a package is built is in [`meta/readme.md`](./meta/readme.md).

| Layer | Packages |
|---|---|
| meta | [`meta`](./meta/readme.md) |
| infra | [`audit`](./audit/readme.md) (money types and rates), [`llm`](./llm/readme.md), [`observability`](./observability/readme.md), [`platform`](./platform/readme.md), [`runtime`](./runtime/readme.md), [`testing`](./testing/readme.md) |
| domain, on the main line | [`extraction`](./extraction/readme.md) → [`book`](./book/readme.md) → [`ledger`](./ledger/readme.md) → [`reporting`](./reporting/readme.md), with [`pricing`](./pricing/readme.md) and [`portfolio`](./portfolio/readme.md) |
| domain, beside it | [`identity`](./identity/readme.md), [`advisor`](./advisor/readme.md) |
| on the way out | [`reconciliation`](./reconciliation/readme.md), [`workflow`](./workflow/readme.md), [`counter`](./counter/readme.md) |
