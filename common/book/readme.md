# `book` — from statement rows to entries (domain package)

> Backend implementation: [`apps/backend/src/book`](../../apps/backend/src/book).

A user uploads statements of several accounts. The book reads all rows of all accounts together and works out the entries that the reports add up. The same rows give the same entries in any order of upload.

1. **Raw rows** (`source_rows`, kept by [`extraction`](../extraction/readme.md)). Every line of every file is one row with its own ID. A row is never merged and never edited.
2. **Own accounts** (`base/accounts.py`). A file that prints no account number goes on with the account whose closing balance it opens with, or is of another account when it shows another balance on the same days. All files of a bank are read together each time, so a later file corrects the account of an earlier one. The account that a person chose stays.
3. **Resolution** (`resolutions`, `base/resolution.py`). Says which rows are one event and which two events are one transfer between own accounts. It is worked out again from all rows each time, so nothing in it is ever repaired.
4. **Categories** (`judgements`, `extension/payers.py`). A payer is judged once, not once for each row. The model sees all payers of the owner together. It is asked three times at once, each time without the other answers, and the category that most answers give counts; when all three differ, the payer is `TO_CONFIRM` and the reason names what it may be. Money into a card is never the principal of a loan: that answer counts as the payment of the card. The word of a person wins, for a payer or for one event. What no row says is `TO_CONFIRM`. A file is in the books when it is read, before the model is asked: its money stands as `TO_CONFIRM`, and the answers move it to its category. Its classify run stays active until then. A row that a picture in the file names ([extraction](../extraction/readme.md#pictures)) has that payee as its payer, and what the model says of it stands over what it said of the printed line; a person's word wins over both.
5. **Entries** (`base/postings.py`, `extension/rebuild.py`). One entry for each event, one for the first balance of an account, and what a later printed balance is not reached by. What the rows of a file leave open between its own two balances is income or spending of that file, on the line "Unexplained on statements" of the income statement. What lies between two files, such as a missing month, is equity. The ledger replaces the entries that changed and leaves the rest.

A person reads and answers through `/book` ([`words.py`](../../apps/backend/src/book/extension/words.py)): `GET /book/payers?to_confirm=true` lists the money that nobody knows the purpose of, most money first; `GET /book/rows` shows the rows of one file with their category, its reason and the other side of a transfer; `PUT /book/judgements` keeps or takes back the word of a person on a payer or on one movement, and the reports follow.

**What is open** is one list, made in one place ([`open_points.py`](../../apps/backend/src/book/extension/open_points.py)) and read with `GET /book/open`. The home page, the bell, Audit, the chat and the report package read it, and nothing else counts or lists open things. Each point is one plain sentence with its money, where there is money, and the page where the person acts. In this order:

1. files: one that could not be read, one that waits because nobody knows whose account it is, one whose rows do not lead to its printed closing; then the months of an account without a file, or the difference between a printed balance and the rows with the typed entries;
2. payers whose money no file explains, one point each, most money first;
3. accounts of which nobody knows what they are;
4. holdings without a price, then holdings whose list states no asset type.

A file that is still being read or booked asks for nothing, and neither does a file that only prints no balance. A point never stops a report: its money is booked and marked to confirm.

`base/categories.py` is the one table of categories: what each one means for the model, and the account that an entry uses.

An entry that a person typed stays, and the event that it already books is not booked again: a row of the same account and amount within three days. A row of another amount is the same event too when the difference is exactly what its file leaves open between its balances. The typed figure then counts.

On start `src/old_books.py` converts books that an earlier version made: it voids their entries and works the books out again. It also books the files that an earlier version left out of the books. `src/old_tables.py` defines the tables that nothing writes any more and that production still has. Both go once production has converted.
