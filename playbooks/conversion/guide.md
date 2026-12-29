# Category guide: conversion

Data of another system or of files, loaded into Odoo once, or a few times until the go-live: master data, open documents,
opening balances, stock. Not a conversion: a repeated exchange with a system that stays in use (category interface), or new
values for the records of a module during its update (a migration script, rules/common.md).

## Settle in the design (analyse)

- Is a module needed? Odoo's own import (CSV or XLSX, external IDs, a test button) does simple records without code. Build when
  there are rules, several files that need each other, totals to compare, or the load is repeated. Say why.
- What does each file look like: column names, encoding, separator, decimal sign, date format, how "empty" is written? Ask for a
  sample with the real layout and invented rows when there is none.
- Which column goes where? The field map, one line per column: source column, model and field, conversion, required or not, what
  an empty or unknown value means.
- Which columns are not taken over, and why? List them, personal data above all.
- Which cleansing rules apply? Number them: spaces, capitals, code tables (country, unit, tax), too long values.
- What makes two rows of a file duplicates, and which one wins?
- Which column is the key that names a record for ever?
- What happens with a row whose record is there already: update (which fields), leave, or refuse?
- How are records recognised that people made by hand in Odoo?
- What happens with a record whose row is missing in the next file: nothing?
- In which order are the files loaded, and what must be in Odoo before the first one?
- How many rows are there, and how long may a load take?
- Who runs the load, and when: how many trials, and which date is the go-live?
- Which counts and totals prove that the load is right (amount per account and currency, quantity per warehouse), and where does
  the figure of the source come from?
- Which difference is accepted, and who signs?
- Are there opening balances or open invoices? If so: which date, which opposite account, invoices one by one or as a total?
- Is there opening stock? If so: which date, which lots, which cost, and who books its opening value?
- What can be undone, and until when? What cannot (posted entries, updated values)?

## Build

- **Every row is a record.** A load (`x.<name>.load`: file, who, when, counts, totals) with one line per row of the file: row
  number, the values as text exactly as they came, result (new, updated, unchanged, skipped, refused), reason, the Odoo record.
- Reading: decode with the agreed encoding (`utf-8-sig` also removes a byte order mark), then `csv`. XLSX: `openpyxl` in 20.0,
  `xlrd` 1.2 in the 16.0 image. A missing column or a wrong encoding stops the load before the first row. Read numbers with
  `Decimal` and dates with the agreed format only. A code such as `00123` stays text.
- One method turns a row into values or a list of problems, and names all problems of the row at once.
- **Dry run = the real run, taken back at the end:** the same code inside `with self.env.cr.savepoint():` that ends with an
  exception of the module's own, caught outside. Keep the results in plain Python lists: records of the rolled back part are
  gone. Never a second logic for the test.
- **A bad row never disappears and never stops the others.** It is refused with row number, key and a reason a user
  understands, and people can filter and export these lines, correct them and load them again.
- **The same file twice makes nothing twice.** Keep the source's key as external ID (`ir.model.data`, `_update_xmlids`) or in an
  indexed field with a unique constraint. The external ID's prefix names the source (`legacy_erp.customer_1001`), never a module:
  Odoo deletes records with a module's prefix when that module is updated or removed. A key that is twice in one file is
  refused.
- Large files: look up keys and codes once per batch, never per row; `create` with a list of some hundred. When a batch fails,
  repeat it row by row, each in a `savepoint`, to find the bad one: that is slow, so check all you can before writing. What
  Odoo raises for a bad row: `UserError` with its subclasses, `IntegrityError`, and `RedirectWarning`, which is not a
  `UserError`.
- Time: Odoo ends a request, and a scheduled job too, after 60 seconds of computing or 120 in total (its defaults). Measure:
  when the client's volume comes near that, load in an `ir.cron`, batch by batch, and go on at the first line without a result:
  20.0 with `_commit_progress`, 16.0 one batch per run and `_trigger()`. The dry run then takes back each batch for itself, so
  a row that needs a record of an earlier batch counts that record as there.
- **A load always ends.** Any other error, and a batch that leaves a line without a result, gives the load the state "failed"
  with the reason for the user. Otherwise the job stops or repeats the same batch, and blocks every load after it.
- Use the ORM, with constraints on; no SQL inserts. Switch off only messages: `tracking_disable`, `mail_create_nosubscribe`,
  `no_reset_password` for users. Nothing is sent to a customer.
- Opening balances: one draft `account.move` per date against the agreed account, which a person posts. Open invoices: with
  number, date, due date and open amount. Stock: `stock.quant` with `inventory_quantity` in the context `inventory_mode`, then
  `action_apply_inventory()`, after products, lots and costs. Never write `quantity`. With automatic stock valuation Odoo
  itself posts entries for such a count (16.0: one per product; 20.0: when the inventory location has a valuation account):
  settle that the opening value is booked once, not by the count and by hand.
- **Reconciliation** is part of the load: rows in the file = new + updated + unchanged + skipped + refused. Totals of the file,
  of the refused rows, and of what is in Odoo, read back from the records and not from the values you wanted to write. A
  difference is shown, never hidden.
- Undo: only records this load made, and only when nobody changed or used them since; the others are listed. Updated records
  keep their new values: say so on the button.
- A group of its own for all of it. The file is an attachment only this group can read. It is deleted when the load is signed,
  and so is the file of a dry run, which holds the same personal data.

## Tests

- Small files with **invented** rows, as text in the test or in `tests/data/`. Never a real customer file, not even shortened.
- A good row field by field. Each cleansing rule. Each reason for refusing, with the good rows around it loaded.
- Dry run: the same counts, totals and reasons as the real run, and afterwards nothing is there: no records, no external IDs.
- The same file again: nothing new, all unchanged. A changed file: the named fields are updated, the others not.
- The file itself: missing column, other encoding, empty file, only a header, a key twice, spaces and quotes, a separator inside
  a text, `1.234,50`, a negative amount, 29 February.
- Reconciliation: counts and totals with good, skipped and refused rows. Change a loaded record by hand: the difference shows.
- More rows than one batch, with a bad one in the middle. In a job: a load that goes on after a stop, and an unexpected error
  that ends this load and not the next one. Check the state of the load too: old counts can look right.
- Undo, with an untouched, a changed and a used record. A user without the group.
- 20.0: a test must not commit, so a job with `_commit_progress` runs as `with self.registry_test_mode():
  self.env.ref("<cron>").method_direct_trigger()`. In 16.0 call its method.
- Say in your report how long some thousand invented rows took, and that a full trial with the client's real files, outside
  this framework, is still to be done.

## Review

- Compare the field map with the code, column by column. Is any column silently ignored?
- Can a row vanish: an empty line, a `continue`, a caught exception without a reason?
- Do the totals prove something, or do they compare the program with itself?
- Is there a query per row, or a rule switched off to make the load pass?
- What happens when the load breaks off in the middle, or two people start it?
- Is there anything that looks like real data in the module?
