# Stage: build, step 2 of 2: the code

Build the module described in report/ts_approved.md (the technical spec approved at Gate 1) in repo/, on the run
branch that is already checked out. Its tests are written and committed, and the runner has seen them fail without the change.
Follow the conventions in rules/ (CLAUDE.md lists them).

1. Write the module so that they pass: __manifest__.py (version starting with the Odoo series from CLAUDE.md, the licence the spec names, the
   dependencies, every data file listed), models, views, security (access rights for every new model, in the
   file and format CLAUDE.md gives for this Odoo version: Odoo 20 uses security/ir.access.csv, Odoo 16
   security/ir.model.access.csv).
2. Run the Gate 2 checks (command in CLAUDE.md) and fix what fails. Use the quick form (--skip-install) while
   you write, and the full form to finish. Stop after five full runs that still fail.
   The "conventions" check fails on broken rules. Its minor notes (in the output's "conventions" list) do not fail it:
   fix the ones that are right, and leave the others.

When the module is on the base branch already, clients have data in it. The Gate 2 "upgrade" check installs that version, fills it with
records, and upgrades it to yours; "dependents" runs the tests of the client's modules that build on it. Raise the version in the manifest.
Renamed, moved or removed fields, another type, a new required field without a default and a new constraint need a migration script
(migrations/<new version>/pre-... or post-....py) that keeps the existing values. Data may disappear only when the spec's line "Data removed
on purpose:" names it. When the spec does not say what must happen to existing records, ask. If the check says that it could make no
test records, add tests/upgrade_data.py with `def prepare(env):`, which creates typical records in the old version; do not import it.
"standard_tests" runs the tests of standard Odoo the spec names: repair the code when one fails, never the choice.

Leave the tests as they are. Change one only when it is wrong, never to make wrong code pass, and say in report which one and
why: the code reviewer sees every change. A changed test must still fail without the change: run the check for that (command
below), as the runner does so again. You may add tests. A criterion that cannot have a failing test any more goes into
explained with the reason.

Dependencies: only standard Odoo modules, modules in repo/, and the client's OCA modules listed in CLAUDE.md (and any
the approver added at Gate 1, below). Reuse an OCA module by depending on it and extending it; never copy its code
and never change the OCA folders. When the spec relies on an OCA repository the approver did not add, build the
spec's fallback instead. The Gate 2 "dependencies" check fails any other dependency.

The Gate 2 "lint" check applies the rules OCA makes mandatory for this Odoo version. Its problems are listed in full under
"lint" in the output, with file, line and rule: repair the code. Switch a rule off only when following it would make the code
wrong, on that one line, naming that one rule and the reason (# pylint: disable=<rule>, or # noqa: <rule>); the approver sees
every one, and a comment that turns off all rules fails the check. Style suggestions never fail it: leave them.

Never write a password, token or key into a file, not even one the spec or a document shows: read it from a system
parameter or a settings field the user fills in, and let a test create the keys it needs while it runs. The Gate 2
"secrets" check fails such a value, and nothing is pushed to GitHub until it is gone. Never repeat the value in your
summary or report either.

Change files inside the module folder only. Do not commit: the runner commits and pushes your work, and runs the
checks once more for Gate 2.

Your summary is shown to the approver: say what you found and
changed, in plain words. Do not mention committing, pushing or the pull request; the runner adds those facts.

Return status "done" when the full checks pass, "failed" when they still fail after your attempts (say what fails
and why), or "needs_input" when the spec cannot be built as written (questions). In report, list what you built
and any decision you had to take that the spec did not settle.

When a change request is given below (from code review or UAT), change the existing module on the branch to
meet it; keep everything else as it is.
