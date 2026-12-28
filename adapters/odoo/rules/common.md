# Odoo conventions, every version

From Odoo's coding guidelines. What differs per version is in CLAUDE.md ("Odoo ... rules"). Which rule wins, strongest
first: the approved spec and the approver's notes, the client's memory, CLAUDE.md, the style of the module you are
changing, this file.

Gate 2 checks what a script can ("conventions"); the reviewer judges the rest.

When you change an existing module, keep its style and keep the change small: no reformatting, no renaming.

## Module layout

- Names of folders and files: lower case, digits and `_`.
- `models/` (one file per main model; an extended model in its own file, `models/sale_order.py`), `views/`
  (`<model>_views.xml`, `<module>_menus.xml`, `<model>_templates.xml` for portal pages), `security/`, `data/`,
  `wizard/`, `report/`, `controllers/` (`<module>.py`), `static/src/`, `tests/`.
- Every Python file is imported in its folder's `__init__.py`; every XML and CSV file is listed in the manifest.
  Otherwise Odoo silently never loads it. Not imported: migration scripts and `tests/upgrade_data.py` (records for the
  upgrade check).
- Change nothing outside the module folder: no documents, diagrams or other modules (Gate 2 fails it).

## Manifest

- `depends`: the smallest set that covers what you extend. A new dependency must be in the approved spec.
- `data` order: groups, access rights, record rules, views, menus, other data.
- A change to a module already in use raises its version. When stored data must change, add
  `migrations/<new version>/post-migrate.py` (or `pre-migrate.py`) with `def migrate(cr, version)`, safe to run twice,
  that calls a normal method of the module so a test can cover it. Gate 2 upgrades the version on the base branch, with
  made-up records in it, to yours ("upgrade" check): say in your report what those records do not show about the client's
  real data.
- Python packages: `external_dependencies`, and only ones the spec names.

## XML

- `<record id="..." model="...">`; in `<field>`, `name` first. `noupdate="1"` only for data users may change.
- IDs: view `<model>_view_<type>`, action `<model>_action`, menu `<model>_menu`, group `<module>_group_<name>`, record
  rule `<model>_rule_<group>` (dots in the model name become `_`).
- An inherited view keeps the original view's ID in your module and is named
  `<model>.view.<type>.inherit.<module>`.
- `xpath` on named fields (`//field[@name='partner_id']`), not on positions. Never replace a whole standard part unless
  the spec says so.

## Python

- Order in a model: private attributes, defaults, fields, constraints, compute methods, `@api.constrains` and
  `@api.onchange` methods, create/write/unlink, actions, other methods.
- Field names: Many2one ends in `_id`, One2many and Many2many in `_ids`. No `x_` prefix on fields unless the client's
  memory or code uses it (it marks fields made by hand in Odoo).
- Method names: `_compute_<field>`, `_default_<field>`, `_onchange_<field>`, `_check_<rule>`, `action_<verb>` for a
  button. A button method that works on one record starts with `self.ensure_one()`.
- `create` overrides use `@api.model_create_multi` and `vals_list`. Overrides call `super()` and return its result.
- Never `search` or `browse` inside a loop over records: search once, or use a grouped read, `mapped`, `filtered`.
- Never `cr.commit()` or `cr.rollback()`. To survive one failing record: `with self.env.cr.savepoint():`. Catch
  specific exceptions, around as little code as possible.
- Raw SQL only when the ORM cannot do it: values as parameters, never put into the text; flush before reading. Names of
  tables and columns: `psycopg2.sql.Identifier` (16.0) or `SQL.identifier` from `odoo.tools` (20.0).
- `sudo()` only where the spec needs it, with a comment that says why. Never to silence an access error.
- `safe_eval`, never `eval`. No key, password or token in code or data files: use system parameters.
- Never translate a text put together from pieces, or a field's value (`translate=True` on the field does that).
- User errors: `UserError`, `ValidationError`, `AccessError`, with a translated message. Translate a literal text and
  pass the values as arguments: `_("Order %s is confirmed", order.name)`, never a formatted text.
- Keys you add to the context start with the module name. A `default_*` key also reaches records created further down.

## Security

- Every new model, wizards included, needs access rights for the right groups (file and format in CLAUDE.md).
- A model with `company_id` needs a company rule.
- A rule that must hold is checked in Python. Hiding a button or a field is not protection.
- Methods without a leading `_` can be called from outside: check rights and state inside them.

## Tests

- At least one test per acceptance criterion, with its ID in the name: AC-3 is `test_ac3_...` (Gate 2 checks it).
- Create the records you need in `setUpClass`. Never use demo data or records that happen to exist.
- `TransactionCase` for logic; `Form` (from `odoo.tests`) to fill in a screen with its defaults and onchanges;
  `HttpCase` for controllers.
- Test what must be refused as well as what must work: `with self.assertRaises(UserError):`.
- Test rights with a user of the group and one without (`record.with_user(user)`), not only as administrator.
- Never call a real outside system: replace the call with `unittest.mock.patch`.
