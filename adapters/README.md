# adapters

System-specific scripts and rules, one folder per system (`odoo/` first, `sap/` later).
Every adapter offers the same actions (context, scaffold, build, lint, test, package, deploy),
so the run flow never needs to know which system it is driving.

`odoo/` holds:

| File | Purpose |
|---|---|
| `check.py` | Gate 2: manifest, lint, conventions, dependencies, install in a fresh database, tests, coverage, no changes outside the module, no secret, a test per acceptance criterion |
| `regression.py` | Gate 2, called by `check.py`: the upgrade of a module the client has, the client's modules that depend on it, and the tests of standard Odoo that the spec names |
| `odoo_side.py` | The part of `regression.py` that runs inside Odoo: makes the test records, looks at them after the upgrade, runs the chosen tests |
| `lint/lint.py` | The lint: OCA's mandatory rules per Odoo version, and which of them do not apply to client modules |
| `lint/requirements-<version>.in`, `.txt` | The lint tools of each version (pylint-odoo, odoo-pre-commit-hooks, ruff), pinned with checksums and built into the images: the sandbox has no internet |
| `conventions.py` | Gate 2, called by `check.py`: the rules a script can judge (below) |
| `licences.py` | Which licences of a module's dependencies a person has to look at. A warning, never a failed check ([runner/README.md](../runner/README.md), Licence warning) |
| `system_map.py` | The lookups in the map of a client's system, for the agent, and the part of `CLAUDE.md` that presents them ([runner/README.md](../runner/README.md), The map of a client's system) |
| `odoo_index.py` | The lookup tool that comes with a map, unchanged, so a newer one can simply replace it. Only `system_map.py` uses it |
| `rules/<version>.md` | Rules that differ per Odoo version (`16.0.md`, `20.0.md`), written into the agent's `CLAUDE.md`; `{source}` becomes the path of that version's Odoo source |
| `rules/common.md`, `rules/domain.md`, `rules/oca.md` | Conventions for every version; the client's words, and the business questions to settle before the code; where to look for an OCA module first; copied into the run's workspace (`rules/`) |

How the checks work and how to renew the lint tools: [runner/README.md](../runner/README.md) (Gate 2, Lint).

The rules started from the `odoo-dev` skill and were checked against the Odoo 16.0 and 20.0 source (December 2026).
This folder is the master copy: correct a rule here first, then in the skill. A change reaches the agent when the
runner image is rebuilt.

## The conventions check

Rules the agent only reads can be missed. `odoo/conventions.py` checks the ones a script can judge and the lint does not
know, on every Gate 2 run of the agent and once more by the runner, so a broken rule never reaches the pull request:

| Fails Gate 2 | Minor note, never fails |
|---|---|
| Syntax of the other Odoo version (`<tree>` or `attrs` on 20.0, `self.env._` on 16.0 ...) | `sudo()` without a reason in a comment |
| A new model without access rights; the access file of the other version | Portal, public or everyone may change records |
| `cr.commit()`, `cr.rollback()` | Names of fields, views and files |
| A secret, or an address with a password, in the code | Old but working forms (`t-esc`, `from odoo import _` on 20.0) |
| Values formatted into a text before it is translated (16.0; on 20.0 the lint says so) | Order of the manifest's files |
| `create()` without `@api.model_create_multi`; an extended `copy_data`, `action_confirm` ... without `super()` | |
| Files Odoo never loads: not in the manifest, not imported | |

- Only what the change touched counts: old code in an existing module never blocks a run. The sandbox has no Git, so the
  module is compared with the copy of the base branch it gets.
- What OCA's tools report already (values formatted into SQL, `name_get()`, `write()` without `super()` ...) is left to the
  lint. Two rules overlap on purpose: a comment cannot switch off the one about `cr.commit()`, and the one about secrets
  also finds short keys and passwords in web addresses, which the secret scan lets through. `self._cr` (20.0) is reported by both,
  as part of a rule that also covers `self._uid` and `self._context`.
- It started from the `odoo-dev` skill's `devcheck.py`. Differences: `cr.commit()` has no `commit-justified` way out
  (the agent would grant it to itself), and rules that correct code can break are minor notes or gone.
- What it cannot see (is the design sensible, does a test prove anything) stays with the AI review and Gate 3.

**Changing a rule.** A rule may fail Gate 2 only when Odoo's own modules of that version pass it. Measured in December
2026 on all 707 modules of 20.0 and 544 of 16.0: leaving Odoo's own commits aside, 40 and 51 findings (before the rules the lint covers were taken out). Most are true:
files Odoo forgot to load, access rights another module adds. After a change, run
`runner/tests/test_conventions.py`; it checks good and bad examples and a selection of Odoo's modules.
