# Finance Report: goal and design

This page is the top-level design, and it is fixed. A fault in one place becomes an issue and is patched there. A reason to change this page is talked over with the owner first, as a whole.

## Goal

**Upload a pile of files, get right reports. Spend more tokens, get reports that are more right.**

- The files are statements of all accounts of one household or one small organisation: banks, cards and brokers, as PDF, picture or CSV, in any order, with days in common.
- The reports are one set of books: balance sheet, income statement, cash flow and holdings.
- The first pass gives reports. Nobody has to press a button or answer a question for them.

Work that does not serve this waits.

## Four steps, one way

| Step | Reads | Writes |
|---|---|---|
| 1. Reading | one file | **Source rows**: every line of the file, with its own ID, and the balances and holdings that the file prints |
| 2. Resolution | the rows of all files | **Resolutions**: which account a file is of, which rows are one event, which two events are one transfer between own accounts |
| 3. Accounts | the events | **Judgements**: what each payer is, said by the model or by a person; and one balanced entry for each event |
| 4. Reports | the entries, prices and rates | Nothing. They add up |

A source row is added, never merged and never edited. Steps 2 and 3 are worked out again from all rows each time, so there is nothing in them to repair: a better rule or a new file gives the right books, in any order of upload.

What no row says is booked and marked `to confirm`. It never stops a report.

## One owner for each decision

A package exists because it owns a decision. A second place that takes the same decision is a defect, even when both give the same answer today.

| Decision | Owner |
|---|---|
| What does the file say? | `extraction` |
| Which own account is this file of? Which rows are one event? Which events are one own transfer? | `book` |
| What is this payer? Which account does it go to? | `book` (`base/categories.py` is the only list) |
| What did a person say? | `book` (a judgement by a person wins) |
| What should a person look at next? | `book` (one list, most money first) |
| Does an entry balance? What is the balance of an account? | `ledger` |
| What is held, in units? | `portfolio` |
| What is a unit worth? What is the rate of a day? | `pricing` |
| How is it laid out? | `reporting` |

`identity`, `llm`, `platform`, `runtime`, `observability`, `audit` (money types) and `testing` carry these and decide nothing about money.

## More tokens, more right

One loop, run after the first pass and only while there is budget:

1. Take the largest amount that is not certain: a statement whose rows do not reach its printed balance, or a payer to confirm.
2. Get **more evidence** for it. Read the page again, larger. Read what the row leaves out: the picture of the cheque, the deposit slip, the other pages of the same file.
3. Write a source row or a judgement, like the first pass does. The books follow.
4. Stop when the budget is spent or when a round gains nothing.

Thinking longer over the same rows is not evidence: by hand it gained nothing. What does help is to look at the same evidence in another way: a page is read whole and cut down to its pictures, and a payer is judged three times, each time without the other answers. Measured on 2026-12-26 on real statements, as the share of the spending that is in the owner's own category, at the default budget, in three runs without a cache:

| Files | First pass | Pictures looked at too | Tokens for the pictures |
|---|---:|---:|---:|
| Club, September and October | 1 % | 97, 99, 100 % | 44,000 to 46,000 |
| Club, December | 73 % | 97, 97, 97 % | 33,000 to 53,000 |
| Club, both at once (December counted) | 73 % | 97, 97, 97 % | 86,000 to 115,000 |
| Company, one month | has no totals by category | has no pictures | 0 |

All totals were right in every run. Before a page was read twice and a payer judged three times, the same files gave 66 to 100 % from run to run: one misread word on one large cheque, or one odd answer of the model, moved up to a third of the spending. The files are of one club, so how well another hand is read is not known. The company's largest payment names no payee anywhere in its file, so it stays on the person's list. The loop is built for the pictures in a file. It does not yet read a page again when rows do not reach a printed balance.

## What is measured

`python -m common.testing.files_to_report` uploads real public statements and compares the reports with the ones that their owners published. Its numbers are in [AGENTS.md](AGENTS.md#main-line), and they are shown, not enforced. The household book is the same for an invented household with many accounts. Any other check that asks the same question is merged into these two.

## What stays, what is merged, what goes

Non-blank lines of `apps/backend/src` on 2026-12-25: 82,000. Target: 56,000.

| | What |
|---|---|
| **Stays** | Reading of PDF, picture and CSV; source rows; `book`; journal and balances; the three statements; prices and rates; holdings and lots |
| **Merged** | Nine places that choose an account, seven that match rows, seven that find transfers and two category lists go into `book`. Some ten sums of a balance go into `ledger`, some nine lookups of a rate into `pricing` |
| **Goes** | `reconciliation` (9,700), `workflow` (1,800), `counter`, posting and review queues in `extraction` (6,600), the trace and decision layer around entries and reports (3,700), old transfer and processing accounts (2,400) |

On the screen, one list "to confirm, by payer" replaces the reconciliation, audit and statement review pages.

## Order of work

One thing at a time. The program runs after each one, and the four numbers are not worse.

1. The new book is in the program, switched off.
2. The statement page and the API show and change categories from the new records.
3. The switch goes on and goes away. Old books are worked out again from their rows.
4. The old path is deleted, one block for each change. The holdings of a broker statement reach the balance sheet from the upload.
5. The loop of "More tokens, more right", with a curve of tokens against the four numbers.

No release to production before step 3 is done.

## How to choose

1. A right number comes before more kinds of files.
2. The model reads and judges, because that needs generalisation. Code owns every sum: `Decimal`, balanced, the same input gives the same output.
3. What a source said is never changed. What was worked out from it always can be.
4. Bend and mark it, do not stop. What the code may refuse is in [AGENTS.md](AGENTS.md#what-the-code-may-refuse).
5. Delete a special case before you guard it. Simple beats complete.
6. Machine time is cheap, the person's attention is not.
7. Data stays with the person: self-hosted, and no weak link far worse than the rest. A statement page may go to a trusted model.
8. A running system reports its own faults. An alarm that nobody can act on is a fault.

## Not this

A regulated filing, an audit opinion, tax or investment advice, a budgeting app on bank connections, automated trading.
