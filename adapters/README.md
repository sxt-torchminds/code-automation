# adapters

System-specific scripts and rules, one folder per system (`odoo/` first, `sap/` later).
Every adapter offers the same actions (context, scaffold, build, lint, test, package, deploy),
so the run flow never needs to know which system it is driving.

`odoo/` will hold:

| File | Purpose |
|---|---|
| `check.sh` | Gate 2: lint, install in a fresh database, tests, coverage, no changes outside the module |
| `pre-commit-config.yaml` | Pinned lint hooks (OCA standard, including pylint-odoo) |
| `rules-<version>.md` | Rules that differ per Odoo version, e.g. `rules-20.0.md` |
