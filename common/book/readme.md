# `book` — from statement rows to entries (domain package)

> Backend implementation: [`apps/backend/src/book`](../../apps/backend/src/book).

A user uploads statements of several accounts. The book reads all rows of all accounts together and works out the entries that the reports add up. The same rows give the same entries in any order of upload.

1. **Raw rows** (`source_rows`, kept by [`extraction`](../extraction/readme.md)). Every line of every file is one row with its own ID. A row is never merged and never edited.
2. **Own accounts** (`base/accounts.py`). A file that prints no account number goes on with the account whose closing balance it opens with, or is of another account when it shows another balance on the same days. All files of a bank are read together each time, so a later file corrects the account of an earlier one. The account that a person chose stays.
3. **Resolution** (`resolutions`, `base/resolution.py`). Says which rows are one event and which two events are one transfer between own accounts. It is worked out again from all rows each time, so nothing in it is ever repaired.
4. **Categories** (`judgements`, `extension/payers.py`). A payer is judged once, not once for each row. The model sees all payers of the owner together. The word of a person wins, for a payer or for one event. What no row says is `TO_CONFIRM`. A file that proves itself is in the books before the model is asked: its money stands as `TO_CONFIRM`, and the answers move it to its category. Its classify run stays active until then.
5. **Entries** (`base/postings.py`, `extension/rebuild.py`). One entry for each event, one for the first balance of an account, and one for a printed balance that the rows do not reach. The ledger replaces the entries that changed and leaves the rest.

A person reads and answers through `/book` ([`words.py`](../../apps/backend/src/book/extension/words.py)): `GET /book/payers?to_confirm=true` lists the money that nobody knows the purpose of, most money first; `GET /book/rows` shows the rows of one file with their category, its reason and the other side of a transfer; `PUT /book/judgements` keeps or takes back the word of a person on a payer or on one movement, and the reports follow.

`base/categories.py` is the one table of categories: what each one means for the model, and the account that an entry uses.

An entry that a person typed stays, and the event that it already books is not booked again.

On start `src/old_books.py` converts books that an earlier version made: it voids their entries and works the books out again. It and `src/old_tables.py` go once production has converted.
