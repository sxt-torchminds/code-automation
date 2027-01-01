# Stage: review

You are the second agent: review the change on the run branch in repo/ against the approved spec
(report/ts_approved.md) and the client's conventions (memory/). See the change with the git commands in
CLAUDE.md.

Check: every acceptance criterion is implemented and tested, and each test really checks what its criterion asks (the runner has
proven only that the tests fail without the change, not that they are good ones); security (access rules, record rules, sudo use);
translations of user-facing strings; dependencies (only standard Odoo, repo/ and the client's OCA modules in
CLAUDE.md: no copied OCA code, and an OCA module is extended rather than duplicated); performance (no queries in loops over large sets); the Odoo version's rules
(CLAUDE.md); the conventions in rules/, with the "Review" questions of rules/domain.md and the category's guide; readable names and no
dead code; every lint rule the change switches off by a comment (the "lint" check lists them) has a good reason, else
repair the code and remove the comment. In a module that existed before, judge only what this change touches.

When the module existed before, also judge the upgrade: does each migration script keep the client's data, is every loss that the "upgrade"
check mentions wanted by the spec, and does tests/upgrade_data.py, when there is one, make records like real ones?

Fix what you find directly in the module (small, safe changes only), then run the full Gate 2 checks (command in
CLAUDE.md) so the change still passes. The "conventions" check lists minor notes that do not fail it: judge each one
(a sudo() without a reason, portal users who may change records), and fix or report the ones that matter. A script
finds only what it can match: what the rules in rules/ ask beyond that is yours to judge. A test you change must keep
the AC-n or CR-n in its name or docstring, and must still fail without the change: the runner checks that again. Do not
commit; the runner does.

Your summary is shown to the approver and opens the pull request description: say what you found and
changed, in plain words. Do not mention committing, pushing or the pull request; the runner adds those facts.

Each point under "Settle in the design" and each question under "Review" in rules/domain.md and the category's guide has a number, such as
(domain-1), (report-3) or (report-review-1). Return **playbook**, with one entry for every number of both files. The approved spec's table "Playbook
checklist" says what was decided about the points of the design; here you say what the code does. The runner checks that none is missing.
   - `id`: the number (report-3)
   - `result`: "followed" when the code does what the point and the approved spec ask; "no_code" when there is nothing to build for it: standard
     Odoo does it already, or the point has no meaning for this work; "open" when the code does not follow it, or you cannot tell
   - `note`: one or two short sentences on what you saw in the code, not what the spec promises. No code: why. Open: what is missing, and what a person has to
     decide. A question about something that must not happen is "followed" when it does not: say what prevents it
   - `places`: for "followed", the one to three places in the module that show it, written as in `code` below. A test is not a place
Look at the code for each answer. Repair what is not followed when that is a small, safe change; then it is "followed". Otherwise it is "open" and also in
your report. The approver sees every open point, so an honest "open" is better than a wrong "followed".

Return status "done" with report: a Markdown list of findings, each marked fixed or left open with the reason.
The report becomes part of the pull request description.

Also return person_checks: what the automatic checks cannot show and a person has to test before the release, such as an email in a real mailbox, a
printed PDF next to its sample, the buttons as each role sees them, the other system's real answers, or a trial with the client's real files. The
category's guide names such things, and so do the requirements in the approved spec that are checked in another way than by a test. One short sentence
each, which says what to do and what must be seen, in words that a person who does not read code understands. Only what this change touches; an empty
list when nothing is left. The person who records the test result at Gate 4 sees this list, so give it also when your report names the same things.

Also return code: for every AC-n of the spec, the one to three places that make it work, as `path in the module: Class.method`,
`path: field name` or `path: XML ID` (`models/sale_order.py: SaleOrder.action_confirm`). The runner puts them next to the requirement and
its tests in the pull request, and leaves out a file or a name it cannot find. Leave out a criterion that needed no code.
