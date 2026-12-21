# OCA and Odoo versions: open points

Today: real runs build and test on **Odoo 20.0 only**. The OCA library holds the **latest `20.0` branch** of each repository
(`/refs/oca-20.0/`, Docker volume `code-automation_refs`); the commit used is recorded in the PR and the run report.

## Problems

1. **Not pinned to production.** Gate 2 tests against the latest OCA 20.0, but a client may run an older OCA commit in
   production. A change can pass here and behave differently there.
2. **The library can move during a run.** The weekly or start-up sync can update a repository between analyse and
   build, so stages of one run may see different OCA code.
3. **Python packages are not installed.** An OCA module needing a package the runner image lacks cannot be used; it is
   only reported.
4. ~~**The form offers 16.0 to 20.0.**~~ **Fixed:** the form and the API accept only the versions the runner builds
   (20.0 for now) and say why.

## Fixes (in this order)

- **Problems 1 and 2, a lock file per client:**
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
- Enterprise clients: the agent is told Enterprise modules are not available (Community only); Gate 2 says an unknown
  dependency may be an Enterprise module it cannot install.

## Not affected

- A client without OCA repositories behaves as today.
- Another Odoo version is added the same way: a runner image for it and `/refs/oca-<version>/`.
