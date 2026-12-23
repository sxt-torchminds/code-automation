# Test report: live runs, 23 December 2026

## Result

| Test | Result |
|---|---|
| Live run, Odoo 20 Community, full path | **Pass**: USD 2.19, 12 minutes from start to finish |
| Live run, Odoo 16 Community, full path | **Pass**, after one retry for a lost GitHub connection: USD 1.87, 12 minutes from start to finish |

Observations 1 and 2 below were fixed after these runs and tested with the simulated suites, not with another live run.

Version tested in the live runs: commit `a04a731`. The runner code is the same as in the commit. The deployed workflows are too, except the
intake form's client list, which is filled in at run time.

Both runs used the real Claude agent (`mode: live`, `simulated: false` in the runner log), the test clients' real GitHub
repositories, the real Google Drive and the real Odoo sandbox of their version. Emails went to the local test mailbox (Mailpit).

## Before the runs

| Check | Result |
|---|---|
| Session "n8n workflow testing" finished, no test still running, no open run | Pass |
| Runner self-test: Claude, GitHub App, network limits, test database, both Odoo sandboxes, stage settings, OCA library | Pass before each run |

## R-20261223-11096 "Preferred contact method" (Odoo 20 Community)

[Pull request 3](https://github.com/sxt-torchminds/test-client-addons/pull/3)

| Step | What was checked | Result |
|---|---|---|
| Intake API | Run accepted, started email sent | Pass |
| Analyse | Draft covers all 6 requirements; no questions; assumptions A1 to A5 listed | Pass |
| Gate 1 | Page, email, Word copy and Google Drive copy; approved | Pass |
| Build | New module `x_partner_contact_method`, first attempt | Pass |
| Gate 2 | 8 of 8 checks; 12 of 12 tests; 100% of the module's code ran in the tests | Pass |
| AI review | All 6 acceptance criteria built and tested; no bugs found, nothing changed | Pass |
| Gate 3 | Merged on GitHub, then confirmed with Check GitHub now | Pass |
| Gate 4 | Recorded as released, 0 defects, with the note that no client UAT was done | Pass |
| Gate 5 | 4 lessons proposed: 3 kept, 1 rejected (it made a general client rule out of one small specification) | Pass |
| Memory | 3 lessons committed to `memory-test-client` (6195661) | Pass |
| Closing | Email, run report in Drive and as Word, run record, 24 events in the log | Pass |

## R-20261223-11223 "Preferred contact method (Odoo 16)" (Odoo 16 Community)

[Pull request 1](https://github.com/sxt-torchminds/test-client-addons-16/pull/1). Same feature as the Odoo 20 run, so the two versions
can be compared.

| Step | What was checked | Result |
|---|---|---|
| Add a client | `test-client-16` added through the clients API, with the real GitHub check; both intake forms and the email updated | Pass |
| Intake form | Real submission with a file, in Chrome; the new client was in the list | Pass |
| Analyse, attempt 1 | GitHub did not answer within 30 seconds, before Claude was called. The Retry gate opened with an email; nothing was spent | Failed, handled as designed |
| Retry | GitHub and the self-test checked first, then Retry on the decision page | Pass |
| Analyse, attempt 2 | Draft written for Odoo 16; one assumption to confirm (Phone or Mobile counts as a phone number) | Pass |
| Gate 1 | Page, email, Word copy and Google Drive copy; approved with the assumption confirmed | Pass |
| Build | New module `x_partner_preferred_contact`, first attempt; the Gate 1 answer is in the code and the tests | Pass |
| Gate 2 | 8 of 8 checks in the Odoo 16 sandbox; 6 of 6 tests; 100% of the module's code ran in the tests | Pass |
| AI review | All 6 acceptance criteria built and tested; no problems found, nothing changed | Pass |
| Gate 3 | Merged on GitHub, then confirmed with Check GitHub now | Pass |
| Gate 4 | Recorded as released, 0 defects, with the note that no client UAT was done | Pass |
| Gate 5 | 4 lessons proposed, 4 kept | Pass |
| Memory | 4 lessons committed to `memory-test-client-16` (20ba909); both lesson files were created in the empty repository | Pass |
| Closing | Email, run report in Drive and as Word, run record, 28 events in the log | Pass |

### The agent used each version's own rules

| | Odoo 20 | Odoo 16 |
|---|---|---|
| Phone number | `phone` only (there is no `mobile` field) | `phone` or `mobile` |
| Contacts list | `<list>` view syntax | `<tree>` view syntax |
| Field below Email | Inherits the base contact form | Inherits the mail module's form, which wraps Email in its own row |
| Messages | `self.env._()` | `_()` |
| Module version | 20.0.1.0.0 | 16.0.1.0.0 |

## Cost and time

| Stage | Model | Odoo 20 | Odoo 16 |
|---|---|---|---|
| Analyse | Opus 5.5, high | USD 0.58 | USD 0.43 (2 attempts, the first free) |
| Build | Opus 5.5, high | USD 1.00 | USD 0.87 |
| Review | Opus 5.5, high | USD 0.44 | USD 0.41 |
| Retro | Sonnet 5.5, medium | USD 0.17 | USD 0.16 |
| **Total** | | **USD 2.19, 8 agent minutes** | **USD 1.87, 7 agent minutes** |

Together USD 4.06. Each self-test also makes one small Claude call (about USD 0.02).

### Earlier fixes, now seen in a live run

- **Cost counted once (defect 2 of 22 December):** each build continued the analyse session. The session totals were 1.57 and
  1.30; the builds were recorded as 1.00 and 0.87.
- **Draft number (defect 7):** v1 on the page, in Drive and in the document itself.
- **Tables (defect 4):** the draft's field table on the Gate 1 page has no raw Markdown left in it (checked in the page's text, not
  by eye).

## Observations

Observations 1 and 2 were fixed later the same day (see "Fixes after the live runs"). Nothing was changed for 3.

1. **Low, fixed: one lost GitHub connection stops a stage until someone answers.** The runner asks GitHub once, with a 30-second limit. When
   that failed, the stage ended and waited at the Retry gate for a person. At night, that could cost hours. Trying again two or three
   times inside the runner would avoid most of these.
2. **Low, fixed: lessons carry the UTC date.** Lessons kept on 23 December at 00:45 and 06:37 are dated 2026-12-22 in the memory
   repositories, while the run records and the emails say 23 December. This happens to anything kept before 08:00 local time.
3. **Information: small differences from the approved drafts.** Odoo 20: another icon next to the field (`forum`). Odoo 16: the
   form change is attached to the mail module's view. Both reviews reported them and gave a good reason to keep them.

## Fixes after the live runs

Only the runner was changed, not the n8n workflows.

| Fix | What happens now |
|---|---|
| Lost GitHub connection (observation 1) | In a stage, a GitHub call or a git command that loses its connection, or gets a server error (5xx), is tried again after 2, 10 and 30 seconds. If it still fails, the Retry gate opens as before. Refusals (no permission, no such branch) are not tried again |
| Lost connection during a git download or upload (found while fixing) | This used to end the stage as a failure that could not be retried. Now it is tried again, then offered at the Retry gate |
| Cost of a stage that fails after the agent has finished (found while fixing) | The agent's cost was missing from the result. Now it is kept, so the run's total and cost limit are right |
| Pull request whose answer is lost | It is found again and updated, never opened twice |
| Date of the lessons (observation 2) | The runner's own time zone, as in the emails. Lessons already filed keep their old date |

The calls n8n waits for (pull request status, review comments, client check) still ask GitHub once, so they stay within n8n's time limits.

| Test after the fixes | Result |
|---|---|
| Runner tests: GitHub (26) and stages, with the real Odoo 20 and 16 sandboxes (19) | 45 of 45 |
| n8n main suite, split and all-in-one workflows | 27 of 27 on each |
| n8n extra suite, split and all-in-one workflows | 11 of 11 on each |
| Runner self-test after the rebuild | Pass |

The lost connections in these tests were staged. No real one happened during them.

## Not tested

- The fixes in a live run with the real Claude agent, or against a real GitHub outage.
- Questions, Request changes, Reject, UAT failed and the Cost limit gate in these live runs. The simulated suites cover them, and
  the live runs of 22 December covered questions, changes at Gates 1 and 3, and rejection.
- A real stage longer than the old time limits, and a real stage waiting in the runner's queue.
- How the new field looks on screen in Odoo, and both modules in a real client's database.
- Odoo Enterprise, on either version.
- Real email sending and real GitHub webhook deliveries.

## What changed outside the laptop

| Where | What |
|---|---|
| `code-automation` and `code-automation-backup` | Commit `a04a731` pushed to `main` |
| `test-client-addons` | Branch `run/R-20261223-11096`, pull request 3, merged into `main` (706412e) |
| `memory-test-client` | Commit 6195661 with 3 lessons |
| `test-client-addons-16` | Branch `run/R-20261223-11223`, pull request 1, merged into `main` (919ecc2) |
| `memory-test-client-16` | Commit 20ba909 with 4 lessons |
| Google Drive | A folder for each run with the specification draft and the run report |

No branch was deleted.

## What changed on the laptop

- The client `test-client-16` was added. That also republished CA – code run and CA – all-in-one with the new client in their
  intake form. Nothing else in them changed.
- Settings, the three existing clients and the other 9 n8n workflows: no difference before and after.
- After the live runs: the runner image was rebuilt with the fixes, and the runner, `odoo-check` and `oca-sync` were restarted.
