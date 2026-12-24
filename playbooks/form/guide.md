# Category guide: form

A printed document for one business record, with a given layout: invoice, quotation, purchase order, delivery slip,
receipt, label, certificate. Not a form: a screen where users type (category enhancement), or a document whose point is
totals over many records (category report).

## Settle in the design (analyse)

- The layout: is there a mock-up or a sample of the printed document? Without one, ask for it. Describe the result block
  by block (header, address, information, lines, totals, footer), so the approver can compare it with the sample.
- For every value on the page: the label, the field it comes from, its format (date, number of decimals, currency), and
  what is printed when it is empty. A value on the sample that no field holds is a question, not a guess.
- A change to a standard document or a new one beside it? If standard: which template prints it (read it in the Odoo
  source), and do the client's or its OCA modules change the same template?
- When may it be printed (draft, cancelled), by which groups, from where, and is it also sent by email or shown in the
  portal? A changed standard template changes there too.
- Language: the customer's (usual) or the user's? Which languages must exist?
- Paper: size, orientation, margins, pre-printed paper, logo. What happens with more lines than fit on one page?
- Texts required by law or by the client (tax number, terms, signature): word for word from the spec.

## Build

- Standard document: inherit its template (`inherit_id`, `xpath` on a `name`, an `id` or a `t-field`) and change only
  the part the spec names. Never copy the whole template.
- New document: an `ir.actions.report` with `report_type` `qweb-pdf`, `binding_model_id` for the Print menu and
  `print_report_name` for the file name. Groups: `groups_id` (16.0), `group_ids` (20.0). Files: `report/`.
- Two templates, as `sale/report/ir_actions_report_templates.xml` does: an outer one that calls `web.html_container` and
  loops over `docs`, and a document template that it calls for each record with `t-lang="doc.partner_id.lang"`. In the
  document template, reload the record in that language (`doc.with_context(lang=...)`), or translated field values such
  as product names stay in the user's language.
- `web.external_layout` gives the company's own header and footer: never build them by hand unless the sample demands it.
  The content goes in `<div class="page">`. The address and the information block are variables of the layout: set with
  `t-set` inside the call (16.0), passed as attributes of the `t-call` (20.0). Copy how the sale order of this Odoo
  version does it.
- Print fields with `t-field`, which formats dates and numbers in the document's language. Computed values: `t-out` with
  `t-options`, money with `{'widget': 'monetary', 'display_currency': <the record's currency>}`. Never `t-raw`.
- No business logic in the template: compute in a method or field of the model, or in an `AbstractModel` named
  `report.<module>.<template>` with `_get_report_values(self, docids, data=None)`. That method then also returns `docs`.
- Paper: a `report.paperformat` record of its own, set on this report. Never change the standard or company one.
- Long documents: does the spec want the column titles on every page? A `<thead>` repeats them, but standard Odoo turns
  that off with `style="display: table-row-group"`. `page-break-inside: avoid` on blocks that must stay together (totals,
  signature).
- `attachment` stores the PDF and `attachment_use` prints the stored one again: only when the spec wants the first print
  kept, because later changes to the record or the template then do not show.
- Labels are plain text in the template, so they can be translated. Add `i18n/<language>.po` for the languages the spec
  names.

## Tests

- Render it: `self.env['ir.actions.report']._render_qweb_html('<module>.<action id>', record.ids)` returns the HTML and
  its type. Give the record the sample's data and assert every value in its expected format, not only that it renders.
- Assert that fixed texts and labels are there, and in the right order when the layout depends on it.
- Another language: a customer with that language gets its labels and date format (activate the language in the test).
- Empty optional fields: no error, no `False`, no label without a value.
- Two records at once: both are printed, each in its own language.
- Another currency, and a second company with its own name in the header, when the spec makes a difference.
- Who or what may not print: a user without the group, a state the spec excludes.
- Changed standard document: the standard parts are still there.
- In tests Odoo gives HTML even for a PDF, and Gate 2 does not compare the look with the sample. List in your report what
  a person must check on a real PDF: position, page breaks, fonts, logo, a document of several pages.

## Review

- Compare the template with the sample, block by block: is anything missing, added, or in another order?
- Do the printed totals come from the record's own fields, instead of being computed again in the template?
- Would a customer see something internal: cost, margin, internal notes, another company's data?
- Is every label translatable, and is the document in the customer's language, not the user's?
- Does the change also affect documents or clients' layouts the spec does not mention?
- Does the report say clearly what was not checked by eye?
