# `testing` — Cross-Cutting CI Governance Layer

`common/testing/` owns test selection, shared fixtures, coverage policy, and pre-push checks.

## Governance charter

### Execution matrix

[`matrix.py`](./matrix.py) is the SSOT for path -> stage routing (`common/testing/matrix.py`), staging/preview/audit corpora (`common.testing.test_selection --stage ... --run`). `run_pytest` loads [`test_timing.py`](./test_timing.py), which prints one `[test-time] <file>::<test> <phase> <seconds>s <outcome>` line per test (the call; a setup or teardown only from 5 s) and a `[test-running]` line every 30 s that names the tests still running, so the 2000-character log tail of a timed-out gate check holds all core tests and the ones that did not finish. [`db_isolation.py`](./db_isolation.py) is the SSOT for isolated test DB naming, `fcntl.flock`-guarded namespace leases, dirty-table detection, and orphan test DB reaping (`python -m common.testing.db_isolation --all`).

### CI jobs

Every CI run runs every check job; see [ci-cd.md](./ci-cd.md#ci-job-structure). Invariants, proved by `tests/tooling/test_ci_jobs.py`:

- No check job has a job condition or a prerequisite job, and no trigger filters by path.
- `finish` requires success of exactly the check jobs; anything else fails it.

### Test board

One page on the run page of CI, and it answers one question: can a user trust what the product books? None of it is a merge gate.

**Files in, report out** (`python -m common.testing.files_to_report`) is the measure that the others serve. Each case of `common/testing/data/files_to_report/` names a pack of real statements that its owner published (address, SHA-256, pages) and the totals of the owner's own report. One user uploads every file at once, presses the review page's default buttons, and the product's balance sheet and income statement stand beside the owner's. The real model answers; the file and the answers are cached on the machine and never committed. A local run needs `LLM_API_KEY`, Postgres and S3. Every night the job [`sparse-soak.yml`](../../.github/workflows/sparse-soak.yml) gives the same files to Staging (`--app`) and puts the table on the page of the run. A wrong total turns that run red and blocks no merge. A wrong total here comes before any other number on the board.

**The page** (`python -m common.testing.board_page`) lists the user cases (`common/meta/data/user_cases.yaml`) by their journeys, that is by the `uc` claims at the `integration` or `browser` layer, which work through the product and check the books it left:

- **red**: a journey that a CI stage runs declares that something is wrong there: `xfail`, or `known_invariant_gap` (its books check is declared broken). The page shows the mark's `reason`.
- **green**: otherwise, a journey is a pre-merge proof.
- **no journey yet**: unit and API claims do not make a case green.

Beside them are two numbers: the journeys that end with a declared broken books check, and the classification accuracy. A missing report or baseline is said to be missing. A fact that makes the board wrong or incomplete (an unknown `uc` id, a file that does not parse, a test file outside the roots, a CI command that no longer runs) is listed under `Problems`; a tool fails only when it can make no report.

**How the page grows.** Found a wrong result: add its journey to `apps/backend/tests/integration/`, work the expected books out by hand, and mark it `@pytest.mark.xfail(strict=True, raises=..., reason="what a user sees")`. Name in `raises` what only the wrong result raises (`WrongBooks` in `test_core_journeys_books.py`), so that a broken step on the way still fails the run. The case turns red. The fix removes the mark, and the case turns green. A case with no journey: write one. Write the mark on the test itself: the page reads the file and does not run it, so a mark that a helper builds is not seen.

A `uc` mark is a claim that the test asserts what the case title names. A test that may skip or is expected to fail is not counted as proof.

The page is made from three reports:

- `python -m common.testing.uc_report`: proof per user case (`common/meta/data/user_cases.yaml`), from `@pytest.mark.uc` claims, by layer and stage.
- `python -m common.testing.false_green`: counts of test shapes that can pass without proof; each counter is defined in the module.
- `python -m common.testing.classification_report`: how accurate the transaction classification prompt is on the synthetic labelled set `common/testing/data/classification_baseline/labelled_set.yaml`: overall, per category, the confusion among the categories that move own money or debt, and the share answered `OTHER_INCOME`/`OTHER_EXPENSE`. It replays `recording.yaml.gz` of the same folder (compressed, `zcat` shows it) through the calls of a classify run (one context block per statement, batches, the high-effort pass), with no network and no key. Only an exact replay has a number: with no recording it says `pending recording`, and when a request of today's code differs it says the recording is stale. A label states the accounting meaning of a row, not the answer that is expected of a model. Record with `LLM_API_KEY=<key> apps/backend/.venv/bin/python -m common.testing.classification_report --record`. One recording is one sample: a further sample is `recording.<n>.yaml.gz` beside it (add `--recording <file>` to the record command), and the report shows the score of each recording and their range. With several samples it states no signed change against an earlier measurement. A recording of an older prompt is listed as stale and left out of the range, so record every sample again after a change of the prompt.
- `python -m common.testing.mutation_report`: a seeded mutation sample of every business domain, judged by the unit/API tests and, apart from them, by the integration tests, run by hand or by the `Mutation Report` workflow; the first measurement is in `common/testing/data/mutation_baseline.json`.

The `Tooling Tests` job writes the page to its job summary, and the first three reports and the page to the `test-board` artifact, with the delta against the newest `main` artifact (`board_baseline.py`) or the words `no baseline`. The mutation report is a tool for one question at a time, not a part of the board.

### Package declaration protocol

Domain packages verify invariants through focused backend/frontend tests, while `tests/e2e/` and `tests/benchmarks/` cover end-to-end business journeys.

Every journey ends with a check of the books it left (`journey_books.py`): entry balance, line ownership, a cleared processing account, and three statements that agree with the ledger. A journey that posted nothing fails. The integration journeys run it from `apps/backend/tests/integration/conftest.py` over the database; the `ci_browser_smoke` journeys, on PR CI and on Staging, from `tests/e2e/conftest.py` over the public API of their users. A test says it posts nothing with `no_ledger_journey(reason=...)`, and names a broken invariant exactly with `known_invariant_gap(violation, ..., reason=...)`.

### Test Stratification (L1-L4)

- **L1 (Dependency and wiring contracts)**: OpenAPI parity, env manifests, toolchain contracts, router boundaries, and import-layer rules (`tests/tooling/`).
- **L2 (Honest smoke)**: Environment-branched runtime smoke probes (`tests/e2e/test_runtime_surface_smoke.py`, `tests/e2e/test_production_readonly_smoke.py`, `infra2_sdk.delivery surface`).
- **L3 (Invariant core)**: Financial and security invariant tests across backend and frontend suites.
- **L4 (End-to-end flows)**: Deterministic `core_e2e` browser flows (CI against the built images, then `staging.post`) and live-LLM `scheduled_audit` suites.

### E2E extension layer

Root specs under `tests/e2e/` are declared per file in `matrix.E2E_ROWS` (`llm_provider`, `market_data`, `deployed_env`, `state_sensitive`, `audited`). Deterministic provider-free UI specs form `core_e2e`, run in CI against the built images and in Staging; `--run` executes them in `matrix.stage_parallelism()` pytest-xdist workers (#3241); live-LLM checks (`canary` and `audit_replay`), `ai_provider_connectivity`, and `market_data_e2e` run in `scheduled_audit`. Diagnostic hooks capture `e2e_rate_limit.py` 429s, E2E failure bundles, and `transport_retry.py` reconnects.

### Fast interception

Static contract and toolchain gates run at lint/tooling speed (`python -m common.testing.preflight --tier=static`, `gate_cli.py`) before the runtime CI jobs execute.

### Responsibility table

| Failure class | Owner |
|---|---|
| Dependency missing / env / config drift | `runtime` |
| Test selection / execution / reporting | `testing` |
| Weak or missing assertion | Owning package AC / behavior tests |
| Flaky test | `testing` (unless runtime is red) |

## <a id="trusted-year-scenario"></a>TrustedYearScenario

`trusted_year.py` provides a small deterministic multi-source scenario and independent `Decimal` oracle (`scenario_id`, `oracle_kind`).

## <a id="household-book"></a>One household, one set of books

Are the merged reports of all of a household's statements right? `python -m common.testing.household_book` measures it. It renders the statements of one invented household from its truth ledger (`data/household_book/ledger.yaml`), uploads all of them to **one** user over the HTTP API of a real backend, approves them as the statement review page does (a broker's positions are imported as its page button does), and compares the merged month-end balance sheets, the income statement, the cash flow and the per-account balances with the ledger's own arithmetic (`household_ledger.py`, which imports nothing of the product). It does so on two paths, each in the declared and in a shuffled upload order.

**Two paths.** The headline, **default path**, keeps everything the review page selects by itself: no account is picked, so each approval creates or reuses the account the product chooses from the institution. **Accounts by hand** is a second column: the user first makes an account for each account of an institution that holds several, and picks it at each review. Where the "possible duplicates" dialog opens, the run answers as the dialog words it: its one forward button (the rows are different transactions), or a rejection where it says to reject a statement of the same account. The dialog selects nothing by itself.

**The files.** Bank and card accounts arrive as monthly PDF statements (`household_pdf.py`), laid out per institution by `tests/fixtures/pdf/templates/household_*.yaml`, with invented account numbers, so they take the product's real PDF path: pages rendered to images, one call for short documents and paged extraction for long ones. The broker arrives as a PDF of holdings. The PayNow account and the "recent activity" export stay CSV.

**What the ledger covers.** Seven accounts over three months: two DBS SGD accounts, an OCBC SGD account, a Citibank USD account, a UOB credit card, a PayNow-only account and a broker that lists two holdings at each month end. A commission and a refund have the amount of an own-account transfer, on its day or the next, on another account. Salary, rent, groceries, utilities, interest, card purchases (two of them identical on one day), spending in USD, own-account transfers in one currency (one between two accounts of one bank), an SGD to USD conversion with a fee and a USD leg that posts a day later, card repayments that the bank and the card post on different days (one across a month end), a repayment to a card whose statement is not uploaded, the holder's name in several forms, statements that join on a shared day (the shared row worded the same, or differently), an overlapping "recent activity" export, and payments that no reader can name.

**The CSV path.** Beside the PDF household, the page measures the household as `main` first stated it (`data/household_book/ledger_csv.yaml`, byte for byte `main`'s ledger): 18 CSV exports of six accounts, none with an account number, in the declared order and in the order of seed 7. Nothing in a file says which account of a bank it is of, which the PDFs do, so only this path shows a change to how accounts are told apart. Its change against `main` is shown even when the harness has changed, provided the files, the upload order and the truth are the same; the page says when the harness differs. Do not change that ledger to make a number better. The three books and the card cases are measured at the same time, each with a backend, database and model stub of its own; backends start one at a time, so that two cannot take the same port.

**What the user does next.** After the declared order, the ledger's `actions` are taken as the pages take them: the same file is uploaded again, a statement is deleted and uploaded again, one entry is voided and one category is corrected. The books are then compared with the ledger after those steps (the voided event gone, the category moved), and the page lists each step the product did not take.

**Expected treatments it declares.**

- A statement lists the rows of both its first and last day. Its opening balance is the balance at 00:00 of the first day and its closing balance adds the rows it lists, so a row on a shared day appears in two statements and happened once.
- Money that left one account and has not reached another that the books know is `money in transit`, on the balance sheet: between the two posting dates of a transfer or repayment, and for as long as the other account's statement is missing. It is not an expense.
- A broker's account is worth what its latest statement lists, converted at the ledger's rate. Holdings are not cash, and a change of their price is not income.
- **Cash** (beginning, ending and net change) is what the bank accounts hold plus the money in transit between two uploaded accounts. Money sent to a card whose statement was never uploaded has left the household and is not cash. For this second case the truth deliberately differs from `common/reporting/readme.md`, where the account `1199` Processing has the nature `cash_in_transit` and joins the cash, whatever the other side of the movement is. The product therefore shows that money as cash, and the difference is reported.

Converted figures are compared exactly: the run seeds the ledger's own rate, so a USD balance or an SGD to USD transfer converted at another rate, inverted or one to one shows as a difference.

**Stubbed: the model is ideal.** The run has no model key. For a parse request the stub (`household_stub.py`) reads the marker squares on the page images it was sent and answers with what the ledger says those pages print; for a classification request it answers each row with the ledger's category at confidence 95, and gives no answer for the rows marked `unanswered`. So a real model's reading errors are not in the numbers. `ModelStub.extraction_reply` is where recorded replies of a real model would be replayed. The ledger's one SGD/USD rate is written to `fx_rates` for every day. The product reads a failed or empty model answer as "no suggestion" and carries on, so the run checks the stub: it fails if the stub raises, is asked about a row the ledger does not print, leaves a row unanswered that the ledger answers, or a page with rows or holdings was never asked for.

**What the run executed.** The server runs under coverage (`household_coverage.py`, `sys.monitoring`, data written on SIGTERM), and the page states the share of the functions under `apps/backend/src` that ran at least one line of their own, in total and for extraction, reconciliation, ledger and reporting.

**Not covered.** Scanned or photographed pages and the quality of a real model, exchange rate movement and spread, market prices and trades (the broker's statements list holdings only), loans, hand-recorded entries, the split of cash flow into operating, investing and financing, and holder names outside the descriptions.

**A second book: real transactions.** The household is invented, so the same run also measures four months (September to December 2016) of the books of Hack Club ([hackclub/ledger](https://github.com/hackclub/ledger), ODC-By), on the same page (`household_public.py`). The file is fetched at run time at a pinned commit and checked against a pinned sha256; neither it nor anything converted from it is in this repository. It is read as untrusted data by a strict parser whose errors name a line and never quote it. Three bank accounts, one PDF statement for each account and month. Real: dates, amounts, accounts, categories. Generated: layouts, account numbers and descriptions, where each distinct payee is one token, so no person's name can reach a page or a log. The truth is what the statements show, and the ledger's own income and expenses of the months are stated beside it. Those months were chosen for two of the five moves between bank accounts that the file holds and for the move from one bank to another; it has no credit card, so card repayments are measured on the household only.

**Card repayments, step by step.** Uploading each statement once says nothing about what a repayment means after the user changes their mind. `data/household_book/card_cases.yaml` holds short sequences that the web app allows, each taken by a user of its own (`household_cards.py`): a refund with the amount of the next payment to the card; the card statement deleted after the payment was approved, then uploaded again; and the bank statement rejected while it is in review, after the user named the card, then approved, with the AI suggestions on and off. The model leaves the bank's payment unread, so the user names the card on the row's review. The user makes the accounts first and picks one at a statement's review, where the page has the picker. Naming a card on a CSV statement that has no account yet makes the product open an account of its own, which is counted as the bank account. At each `measure` step the books are compared with the truth of that moment: the rows of the statements given and not taken back, plus both sides of a payment whose card the user named. That last rule differs from money sent to a card that no one named, which stays in transit while its statement is missing: here the user said which card holds it. A statement whose approval fails stays in the truth, so its missing rows count. The page states one line for each measurement; its totals are not added to the household's.

**Numbers, not a gate.** The amount-weighted difference (the sum of the absolute differences of every account line, category line and cash balance, also as a share of the truth), the unexplained amount (statement gap adjustments, money in transit beyond the truth, unclassified cash), accounts with a wrong month-end balance, rows counted twice or missed, rows booked under another category, income and expense events booked, statements not approved, and everything the upload order changed. Balances alone are not enough: a gap adjustment can keep a balance right while a row is booked twice or a month is missing. The `Backend Integration Tests` job writes the page to its job summary, keeps it as the `household-book` artifact and shows the change against the newest `main` one. A change is shown only when the ledger and the harness (`household_book.HARNESS`, the layouts and the statement generators' base class included) are byte for byte the same as the ones that made the `main` report. The step fails only when there is no measurement: the run can not execute, the public ledger can not be fetched (after three attempts) or is not the pinned one, a declared statement is not uploaded, the model stub did not answer, or nothing reached the books.

Run it with Postgres and an S3 store up (`DATABASE_URL`, `S3_ENDPOINT`) and with access to `raw.githubusercontent.com`: `apps/backend/.venv/bin/python -m common.testing.household_book`. It creates a database of its own and drops it.

## <a id="pdf-fixtures"></a>PDF Fixtures

> **SSOT Key**: `pdf_fixtures`

Generates synthetic statements under `tests/fixtures/pdf/` while keeping real statements local and gitignored (`input/`, `output/`).

### Generate Test PDFs

```bash
python -m tests.fixtures.pdf.generate_pdf_fixtures --source dbs
```

Supported `--source` values: `dbs`, `cmb`, `mari`, `moomoo`, `futu`, `pingan`, `all` (templates in `templates/*.yaml`, synthetic rows in `data/fake_data.py`).

### Commit Policy

Commit `templates/*.yaml`, generators, `fake_data.py`, and wrappers; never commit `input/` or `output/` PDFs or real PII.

### Font Fallback

`tests/fixtures/pdf/generators/font_utils.py` exposes `register_chinese_fonts()` and `get_safe_font()` (Helvetica fallback).
