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

Return status "done" with report: a Markdown list of findings, each marked fixed or left open with the reason.
The report becomes part of the pull request description.

Also return code: for every AC-n of the spec, the one to three places that make it work, as `path in the module: Class.method`,
`path: field name` or `path: XML ID` (`models/sale_order.py: SaleOrder.action_confirm`). The runner puts them next to the requirement and
its tests in the pull request, and leaves out a file or a name it cannot find. Leave out a criterion that needed no code.
