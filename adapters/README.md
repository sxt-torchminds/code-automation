# adapters

System-specific scripts and rules, one folder per system (`odoo/` first, `sap/` later).
Every adapter offers the same actions (context, scaffold, build, lint, test, package, deploy),
so the run flow never needs to know which system it is driving.

`odoo/` will hold:

| File | Purpose |
|---|---|
| `check.sh` | Gate 2: lint, install in a fresh database, tests, coverage, no changes outside the module |
| `conventions.py` | Gate 2, called by `check.py`: the rules a script can judge (below) |
| `pre-commit-config.yaml` | Pinned lint hooks (OCA standard, including pylint-odoo) |
| `rules/<version>.md` | Rules that differ per Odoo version (`16.0.md`, `20.0.md`), written into the agent's `CLAUDE.md`; `{source}` becomes the path of that version's Odoo source |
| `rules/common.md`, `rules/oca.md` | Conventions for every version, and where to look for an OCA module first; copied into the run's workspace (`rules/`) |

The rules started from the `odoo-dev` skill and were checked against the Odoo 16.0 and 20.0 source (December 2026).
This folder is the master copy: correct a rule here first, then in the skill. A change reaches the agent when the
runner image is rebuilt.

## The conventions check

Rules the agent only reads can be missed. `odoo/conventions.py` checks the ones a script can judge, on every Gate 2 run
of the agent and once more by the runner, so a broken rule never reaches the pull request:

| Fails Gate 2 | Minor note, never fails |
|---|---|
| Syntax of the other Odoo version (`<tree>` or `attrs` on 20.0, `self.env._` on 16.0 ...) | `sudo()` without a reason in a comment |
| A new model without access rights; the access file of the other version | Portal, public or everyone may change records |
| `cr.commit()`, `cr.rollback()` | Names of fields, views and files |
| A secret, or an address with a password, in the code | Old but working forms (`t-esc`, `from odoo import _` on 20.0) |
| Values formatted into SQL, or into a text before it is translated | Order of the manifest's files |
| `create()` without `@api.model_create_multi`; an extended `create`, `write` ... without `super()` | |
| Files Odoo never loads: not in the manifest, not imported | |

- Only what the change touched counts: old code in an existing module never blocks a run.
- It started from the `odoo-dev` skill's `devcheck.py`. Differences: `cr.commit()` has no `commit-justified` way out
  (the agent would grant it to itself), and rules that correct code can break are minor notes or gone.
- What it cannot see (is the design sensible, does a test prove anything) stays with the AI review and Gate 3.

**Changing a rule.** A rule may fail Gate 2 only when Odoo's own modules of that version pass it. Measured in December
2026 on all 707 modules of 20.0 and 544 of 16.0: leaving Odoo's own commits aside, 40 and 51 findings. Most are true:
files Odoo forgot to load, names formatted into SQL, access rights another module adds. After a change, run
`runner/tests/test_conventions.py`; it checks good and bad examples and a selection of Odoo's modules.
