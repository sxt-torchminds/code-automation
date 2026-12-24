# adapters

System-specific scripts and rules, one folder per system (`odoo/` first, `sap/` later).
Every adapter offers the same actions (context, scaffold, build, lint, test, package, deploy),
so the run flow never needs to know which system it is driving.

`odoo/` holds:

| File | Purpose |
|---|---|
| `check.py` | Gate 2: manifest, lint, dependencies, install in a fresh database, tests, coverage, no changes outside the module, no secret, a test per acceptance criterion |
| `lint/lint.py` | The lint: OCA's mandatory rules per Odoo version, and which of them do not apply to client modules |
| `lint/requirements-<version>.in`, `.txt` | The lint tools of each version (pylint-odoo, odoo-pre-commit-hooks, ruff), pinned with checksums and built into the images: the sandbox has no internet |

How they work and how to renew the tools: [runner/README.md](../runner/README.md) (Gate 2, Lint).

Planned: `rules-<version>.md`, the rules that differ per Odoo version. Today they are in `runner/stages.py`.
