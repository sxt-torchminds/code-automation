# OCA and Odoo versions: open points

Today: real runs build and test on **Odoo 16.0 and 20.0, Community and Enterprise**, each on its own Odoo source and
Gate 2 sandbox. The OCA library (`/refs/oca-16.0/`, `/refs/oca-20.0/`, Docker volume `code-automation_refs`) holds the latest
branch of each version, and a copy of every commit a client is fixed at; the commit used is recorded in the PR and the run report.

## Problems

1. ~~**Not pinned to production.**~~ **Fixed 2026-12-25 for OCA** (below); still open for Odoo itself and Enterprise. Gate 2 tests against the latest OCA commit of the client's version, but a client may
   run an older OCA commit in production (the same holds for Odoo itself and Enterprise: the image or branch is the
   latest, not the client's exact build). A change can pass here and behave differently there.
2. ~~**The library can move during a run.**~~ **Fixed 2026-12-25.** The weekly or start-up sync can update a repository between analyse and
   build, so stages of one run may see different OCA code.
3. **Python packages are not installed.** An OCA module needing a package the runner image lacks cannot be used; it is
   only reported.
4. ~~**The form offers 16.0 to 20.0.**~~ **Fixed:** the form and the API accept only the versions the runner builds
   (16.0 and 20.0) and say why.
5. **Odoo 16.0 is past Odoo's support window.** Its official image (Debian 11) is no longer updated; the sandbox has no
   internet and no secret, but clients on 16.0 should plan an upgrade.
6. **Real Odoo Enterprise is untested here.** The Enterprise path is tested with a stand-in repository; it needs a
   company token (`secrets/odoo-enterprise/token`) to fetch the real one.

## Fixes (in this order)

- **Problems 1 and 2, a lock file per client. Built 2026-12-25 as below** (`runner/README.md`, Fixed commits; `n8n/README.md`, OCA), with
  two differences: the copies are at `/refs/oca-20.0/pinned/<repo>/<commit>/`, next to the moving copy, and a commit must be given in full:
  - each OCA repository of a client carries a commit, for example `partner-contact@9c28e78`;
  - pinned automatically to the current commit when added; an admin can enter the production commit instead;
  - moved only by an admin action "Update OCA pins" (old and new commit, logged, emailed);
  - the library keeps one copy per pinned commit (`/refs/oca-20.0/<repo>/<commit>/`); the weekly sync never moves a pin;
  - a run copies the pins when it starts and uses them in every stage.
  - Later: read the pins from the client's own repository (`repos.yaml`, git-aggregator) when it has one, so the
    tested commit is the deployed commit.
- **Problem 3:** an approved `runner/requirements-oca.txt` with exact versions and hashes, built into the image. Never
  installed during a run. The weekly email says which line to add.

## Related, fixed

- Gate 1 adding an OCA repository now emails the admins (before and after, the run, who decided).
- Odoo 16.0 and Enterprise added: per-version source, sandbox, OCA library and agent rules; Enterprise per version
  when a token is given (otherwise Community only, said plainly); a Community client may not depend on Enterprise.

## Not affected

- A client without OCA repositories behaves as today.
- Another Odoo version is added the same way: its source in the runner image, a sandbox, its rules
  (`adapters/odoo/rules/<version>.md`), an entry in
  `runner/stages.py` `ODOO_VERSIONS` and `n8n/build_workflows.py` `ODOO_VERSIONS`; the library paths follow.
