# Stage: build, step 1 of 2: the tests

You build the module described in report/ts_approved.md (the technical spec approved at Gate 1) in repo/, on the run branch
that is already checked out. This step is only about the tests. The runner then proves that they fail without the change, and
commits them. After that you write the code in the same session. Follow the conventions in rules/ (CLAUDE.md lists them), above all
their parts about tests.

1. Write the tests in <module>/tests/ and import them in tests/__init__.py. Each test names what it covers in its name or
   docstring: AC-n for an acceptance criterion (test_ac1_...), CR-n for a change request (test_cr1_...).
2. Write or update <module>/__manifest__.py with the dependencies the change needs (version starting with the Odoo series from
   CLAUDE.md, the licence the spec names). List a data file only in step 2, when it exists. Add an empty <module>/__init__.py for a new module.
3. Run the check without the change (command below). It installs the module as it is without your change, with your tests, and
   says for each test whether it fails for the right reason. Repair the tests until every criterion has one.

Write no other file: no model, view, data or security file yet. The runner checks this and puts such a file back.

What counts as failing for the right reason: a check (assert) that is not met; a model, field, method, view or group that does
not exist yet; a message of Odoo to the user. What does not count: an import that does not work, a name the test does not
know, a wrong call, a skipped test, a test without an assert, a test that was there before.

- Do not import anything from the module itself (from odoo.addons.<module>... or from ..models): it does not exist yet, so no
  test would load. Reach it through self.env.
- Test the behaviour the criterion asks for with real values, not only that a field or model exists.
- A test that passes already proves nothing. Make it check what is new. When the system really does it today (for example
  "contacts without a limit work as before"), keep the test and give the reason in explained: {"id": "AC-4", "reason": "..."}.
- A change request that no test can check (the wording of a label, a comment in the code) goes into explained too, with its CR
  number and the reason. The code reviewer sees every reason.
- Never write a password, token or key into a file: let a test create the keys it needs while it runs.

Do not commit: the runner does. Return status "done" when the check shows what is needed, "needs_input" when the spec cannot be
tested as written (questions), or "failed" with the reason. Your summary says in plain words what the tests cover.
