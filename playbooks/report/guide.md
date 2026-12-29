# Category guide: report

Lists, totals or analysis over many records. Not a report: a printed document for one business record, such as an
invoice, a delivery slip or a label (category form).

Decide the kind first: (a) a printable list or overview (QWeb PDF), (b) an analysis report (SQL view with list, pivot
and graph), or (c) an export (XLSX or CSV).

## Settle in the design (analyse)

- Which kind is it, (a), (b) or (c), and why? Does a standard report show this already, or can it be extended?
- Who runs it, and from where (menu, print button on a record, wizard with filters)?
- Which groups may see it?
- Which records count: which companies, which date range and by which date, draft or posted?
- In which currency are the amounts, and what happens with records in another currency?
- How do the totals tie back to the source records?
- Which layout: given by the spec, or the standard `web.external_layout`? Which paper format?
- In which languages must the report exist, and whose language counts: the user's or the customer's?
- Is it an accounting report? `account_reports` is Odoo Enterprise. For a Community client, look at the OCA modules
  `account_financial_report` and `mis_builder` (rules/oca.md).

## Build

- (a) Printable: an `ir.actions.report` with `report_type` `qweb-pdf`; `binding_model_id` puts it in the Print menu.
  The template calls `web.external_layout` and prints values with `t-out` (never `t-raw`), money with
  `t-options="{'widget': 'monetary', 'display_currency': o.currency_id}"`. Extra data comes from an `AbstractModel`
  named `report.<module>.<template_id>` with `_get_report_values(self, docids, data=None)`.
- (b) Analysis: a model with `_auto = False` whose SQL selects one row per record with a unique `id`; every field
  `readonly=True`; list, pivot and graph views; access rights for the new model. Copy the way a standard report of this
  Odoo version builds its query (for example `purchase/report/purchase_report.py`): it differs between versions.
- (c) XLSX: OCA `report_xlsx` when the client runs it (rules/oca.md); otherwise a wizard that builds the file with
  xlsxwriter.
- Company and record rules must apply: read through the ORM with the user's own rights. A SQL view skips them, so give
  the report model its own company rule. `sudo()` only with a reason in the spec.
- One query or one grouped read per block, never one per line.

## Tests

- Printable: `self.env['ir.actions.report']._render_qweb_html('<module>.<action id>', record.ids)` returns the HTML and
  its type; assert names, totals and dates in the expected format.
- Analysis: create source records, flush them (`self.env.flush_all()`), read the report model, assert the totals.
- Data left out by the spec (drafts, other companies, dates outside the range) does not appear.
- An empty result does not fail; a user without the group is refused.

## Review

- Do the totals match the source records, also with several currencies and with credit notes or returns?
- Can a user see another company's figures, or records hidden from them elsewhere?
- Is there a query inside a loop, in Python or in the template?
