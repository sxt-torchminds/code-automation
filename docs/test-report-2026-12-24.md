# Test report: live runs of every path, 23 and 24 December 2026

## Result

Nine live runs, started at 23:15 on 23 December and finished at 00:30 on 24 December. **Every path that was tested ended the way it is
designed to.** Two problems were found in how the stages share information (see Findings). Nothing was fixed or changed.

| Run | Path tested | End | Cost | Result |
|---|---|---|---|---|
| A · 15582 Contact verification | Longest path: questions, changes at Gate 1, changes on GitHub, failed UAT, memory | `done` | USD 5.38 | **Pass**, finding 1 |
| B · 15570 Service connection check | Gate 2 failed, Try again with a note, then the pull request closed without merging | `closed: not merged` | USD 3.13 | **Pass** |
| C · 15571 Service connection check (with key) | Gate 2 failed, Stop; made-up key in the specification | `failed: Gate 2` | USD 1.18 | **Pass** |
| D · 15572 Service connection check, second | Gate 2 failed, both extra tries used | `failed: Gate 2` | USD 1.93 | **Pass** |
| E · 15573 First and last name | OCA module proposed and refused, approved merge, every lesson rejected | `done` | USD 1.96 | **Pass**, finding 2 |
| F · 15574 Contact internal rating | Three change requests at Gate 1: round limit | `failed: analyse` | USD 0.87 | **Pass** |
| G · 15575 Contact internal rating, duplicate | Rejected at Gate 1 | `rejected: Gate 1` | USD 0.49 | **Pass** |
| H · 15569 Unknown branch | Branch that does not exist | `failed: analyse` | USD 0 | **Pass** |
| J · 15576 Contact internal rating (Odoo 16) | Reminder, then stopped by hand in n8n | `stopped` | USD 0.41 | **Pass** |
| **Total** | | | **USD 15.35** | |

Run ids start with `R-20261223-`. A, C, F, G and H used `test-client` (Odoo 20); B, D, E and J used `test-client-16` (Odoo 16). D, E and F ran
in the all-in-one workflow, the others in the separate workflows.

Version tested: commit `3886864`. All runs used the real Claude agent, the test clients' real GitHub repositories, the real Google
Drive and the real Odoo sandboxes. Emails went to the local test mailbox (Mailpit).

## Before the runs

| Check | Result |
|---|---|
| Session "Code automation framework analysis" finished; its work committed and pushed to both GitHub repositories | Pass |
| Runner self-test; no open run; runner files and deployed workflows the same as the repository (except the intake form's client list, which is filled in at run time) | Pass |

## What was checked, gate by gate

| Part | What was checked | Run | Result |
|---|---|---|---|
| Intake | Missing or wrong token (403); unknown client, outside email, no FS, category that does not fit, .exe file (400), each with its reason | | Pass |
| Intake form | Submitted in Chrome with a Word file that contains a picture; the picture was used in the draft | A | Pass |
| Priority | High: arrived 8th, taken next. Low: waited until the others were through | A, F | Pass |
| Category | Left on automatic: suggested by the agent, with a reason | A, G | Pass |
| Questions | 9 questions answered, the answers are in the draft | A | Pass |
| Gate 1 | Request changes without a comment refused (400); with a comment, a new draft with the changes; Approve; Reject with a reason | A, F, G | Pass |
| Gate 1, OCA | Approve without a choice about the proposed OCA module refused (400); "Do not add" recorded and followed | E | Pass |
| Round limit | After the third change request the run ends, with the reason in the email and the report | F | Pass |
| Gate 2 | Passed: A, B, E. Failed honestly when a test needs the internet: the agent did not fake the test | A to E | Pass |
| Gate 2, a person decides | Try again with a note (the note was followed, then all checks passed); two tries, then the run ends; Stop with a reason. The tries do not count as rounds | B, C, D | Pass |
| Secrets | The made-up key is not in any email, run record, event or code; only in the uploaded specification itself | C | Pass |
| Gate 3 | Check GitHub now while the pull request is open: nothing recorded. Changes requested on GitHub, with a line comment, found by the automatic check | A | Pass |
| Gate 3, merge | Merged after an approving review: verified. Merged without one: "merge not verified" and an email to the admins | A, E | Pass |
| Gate 3, closed | Closed on GitHub without merging; the automatic check found it at 00:27 and closed the run | B | Pass |
| Gate 4 | UAT failed without a comment refused (400); with a comment, a new build that fixes exactly that defect; Released | A, E | Pass |
| Gate 5 | Keep, keep edited at project level, reject, add an own lesson; Keep with empty wording refused (400); reject all | A, E | Pass |
| Memory | 3 lessons committed to `memory-test-client` (53d2fa1), each in the right file with the right date. All rejected: no commit. Run D used a lesson from an earlier run | A, D, E | Pass |
| Reminder | None after 10 hours, one after 49 hours, no second one after 60 hours; its link works (checked with a pretended time) | J | Pass |
| Stopped in n8n | The next answer is refused (409) and explains why; the run is marked as stopped | J | Pass |
| Decision links | A used link and a changed link are refused (410) | A | Pass |
| Closing | Email, run report as Word and in Google Drive. A run stopped by hand (J) gets neither: only the answer page and the run record say so. *Changed later on 2026-12-24: it gets both (`n8n/README.md`, Stopping a run by hand)* | All but J | Pass |

## Findings

1. **Medium: only the build hears about changes requested at Gate 3 and defects reported at Gate 4.** The review and the retro do not get
   them (`FEEDBACK_TO` in `n8n/build_workflows.py`; confirmed in the job files of run A). They see new code that is not in the approved
   specification and do not know that a person asked for it. Seen in run A:
   - The review called the requested "Group by Verified by" not in the specification and asked whether to remove it. A review may also
     change code, so it could undo a requested change.
   - The retro proposed a **false lesson** (M5): that this group-by and the hidden button were "unrequested" additions. Both had been
     requested. I rejected it; kept by mistake, it would have misled later runs for this client.

   Notes given with an approval do reach every later stage. Suggested fix: send these change requests to the review and the retro too.
2. **Low: the Gate 3 email and page show the checks from before the review's fixes.** When the review changes something, the table still shows
   the build's numbers. Run E: 17 tests and 96% in the table, 18 tests and 98% in the review's text. Run A: 27 against 28 tests.

## Not tested live

These need a changed setting, a changed container, a public address or a long wait, or cannot be forced with the real agent. This test was
not allowed to change settings. The session that built this version reported all its simulated suites as passed; they were not run again here.

| Path | Why |
|---|---|
| Cost limit gate, Gate 4 switched off | Need a changed setting |
| Gate expiry | Takes 14 days with the current setting |
| Retry gate (lost connection, no result in time) | Needs a disturbed container or network |
| Instant message from GitHub | Needs a public address; the automatic check covers it here |
| Adding an OCA repository at Gate 1, changing clients | Changes the client list |
| Questions during the build, a stop by the secret scan | The agent asked no questions while building, and kept the key out by itself |

Separate admin copies of the emails could not be seen, because the submitter is also the only admin.

## What the runs left behind

- **This laptop:** settings, clients and workflows are the same as before the runs (0 differences). Only run records, test emails and this
  report were added. No run is open.
- **`test-client-addons`:** pull requests 4 and 5 merged (Contact verification).
- **`test-client-addons-16`:** pull request 3 merged (First and last name), pull request 4 closed without merging.
- **GitHub reviews:** made with the `sxt-torchminds` account: a change request on 4 and an approval on 5 in `test-client-addons`, and an approval on
  3 in `test-client-addons-16`.
- **`memory-test-client`:** one commit with 3 lessons (53d2fa1).
- **Google Drive:** the drafts and run reports of these runs.
- "Released" at Gate 4 was a test answer. No client UAT was done and nothing was deployed.
