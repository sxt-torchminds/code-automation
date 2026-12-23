# OCA modules: where to look first

Before designing something new, check whether an OCA module already does it. CLAUDE.md ("OCA modules") lists the OCA
repositories this client runs: only their modules may be dependencies. A useful module from another repository is a
proposal for Gate 1 (`oca_proposals`), never a dependency.

The names below are places to look, from experience. They do not say that a module exists on this client's Odoo
version: the runner checks every proposal and shows the result at Gate 1.

| Need | OCA repository | Modules |
|---|---|---|
| Background jobs, retries | `queue` | `queue_job` |
| REST services | `rest-framework` | `fastapi`, `base_rest` |
| Excel reports | `reporting-engine` | `report_xlsx` |
| Financial reports on Community | `account-financial-reporting`, `mis-builder` | `account_financial_report`, `mis_builder` |
| Approval levels | `server-ux` | `base_tier_validation` and the `*_tier_validation` modules in the area's repository |
| Blocking rules people can configure | `server-tools` | `base_exception` |
| Audit trail | `server-tools` | `auditlog` |
| Screen helpers | `web` | `web_responsive`, `web_widget_*` |

- Extend an OCA module like standard Odoo (`_inherit`, view inheritance). Never copy or change its code.
- Name in the spec what is reused from each module, or why none fits.
- Most OCA modules are AGPL-3. Name the licence in the spec when the design depends on one.
