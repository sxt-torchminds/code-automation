# adapters

System-specific scripts and rules, one folder per system (`odoo/` first, `sap/` later).
Every adapter offers the same actions (context, scaffold, build, lint, test, package, deploy),
so the run flow never needs to know which system it is driving.

`odoo/` will hold:

| File | Purpose |
|---|---|
| `check.sh` | Gate 2: lint, install in a fresh database, tests, coverage, no changes outside the module |
| `pre-commit-config.yaml` | Pinned lint hooks (OCA standard, including pylint-odoo) |
| `rules/<version>.md` | Rules that differ per Odoo version (`16.0.md`, `20.0.md`), written into the agent's `CLAUDE.md`; `{source}` becomes the path of that version's Odoo source |
| `rules/common.md`, `rules/oca.md` | Conventions for every version, and where to look for an OCA module first; copied into the run's workspace (`rules/`) |

The rules started from the `odoo-dev` skill and were checked against the Odoo 16.0 and 20.0 source (December 2026).
This folder is the master copy: correct a rule here first, then in the skill. A change reaches the agent when the
runner image is rebuilt.
