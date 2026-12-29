# Category guide: enhancement

Changing or extending what standard Odoo, an OCA module or the client's own module already does: new fields, changed
computations, extra validations, extended standard methods. Not an enhancement: a process with states, roles and approvals
(category workflow), or a repeated exchange of data with another system (category interface).

## Settle in the design (analyse)

- Which module owns the change: a new one, or one of the client's modules in repo/?
- Which exact method or field is extended? Find it in the Odoo source and read that method. Is there a hook made for
  overriding (`_prepare_*`, `_get_*`, `_compute_*`)?
- Which other modules (the client's, its OCA modules) extend the same method, and does the order of `super()` calls
  matter?
- Does it change data that is already stored? Then the spec says how existing records are handled.
- Who may see and use it (groups), and does it differ per company?

## Build

- `_inherit = "<model>"` in `models/<model>.py`. New fields: `string` and `help`; decide `copy=`; `index=True` when
  searched or grouped often; `tracking=True` when the change history matters (the model needs `mail.thread`).
- Override the smallest hook rather than a whole action method. Call `super()` and adjust its result; never copy the
  parent method's body.
- Validations: `@api.constrains` raising `ValidationError` with a translated message that names the record. A rule that
  blocks an action raises `UserError` in the action method.
- Computed fields: `@api.depends` lists every dependency. `store=True` only when the field is searched, grouped or
  reported; on a large table, think about the cost of computing it at installation.
- Views: inherit with `xpath` on named fields.
- Fields holding sensitive data get `groups="..."`.

## Tests

- The changed behaviour, and the standard path without the new condition still working as before.
- Each new validation raises; a limit is tested just below, exactly at and just above its value.
- A computed field recomputes when each dependency changes.
- A second company, and a user without the group, when the spec makes a difference between them.

## Review

- Does every override call `super()` and return its result?
- Could the change alter documents or users the spec does not mention?
- Is anything blocked only by hiding a button, and not in Python?
