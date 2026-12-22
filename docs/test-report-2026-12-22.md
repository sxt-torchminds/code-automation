# Test report: CA n8n workflows, 22 December 2026

## Result

The workflow works from start to finish with the real agent, GitHub, Google Drive and Odoo. The tests found **9 defects**. All were fixed the same day, except one part of defect 3 that needs a setting on n8n itself; see [After the fixes](#after-the-fixes).

The results below are from before the fixes.

| Test | Result |
|---|---|
| Deployed workflows and runner match the repository | Pass (all 7 workflows; the intake form's client list differs, because it is filled in at run time) |
| Workflow expressions and code nodes parse | Pass (317 expressions, 56 code nodes) |
| Runner self-test (Claude, GitHub, network limits, databases, both Odoo sandboxes) | Pass; Enterprise source not configured |
| Existing test suite, split workflows | 27 of 27 pass |
| Existing test suite, single workflow | 27 of 27 pass |
| New extra test suite, split workflows | 7 of 8 pass (defect 3) |
| New extra test suite, single workflow | 7 of 8 pass (defect 3) |
| Runner stage tests | All pass one at a time; 5 fail when checks overlap (defects 5 and 6) |
| GitHub App unit tests | 20 of 20 pass in the container; do not start on Windows (defect 9) |
| Live run, full path | Pass |
| Live run, rejected at Gate 1 | Pass |
| Client forms, signed in, real GitHub checks | Pass |
| Runner stopped and started mid-run | 4 of 5 checks pass (defect 1) |

## Defects

### 1. High, fixed: a gate can close by itself long before its time limit
- **What happens:** a run closes as "nobody answered", although the time limit (14 days) was not reached. In the test the gate closed after 44 seconds.
- **When:** a stage result or an answer arrives in about the last 70 seconds before that wait's own limit (for example minute 39 to 40 of analyse). This should be rare. No live run so far was hit.
- **Cause:** n8n starts a timer shortly before a wait limit and does not cancel it when the answer arrives first (`wait-tracker.js`, n8n 2.48.4). The timer then ends whatever the run waits for next. It can also end a *stage* wait early in the same way.
- **Fix:** each wait now has a fixed end time. A run that wakes without an answer before that time goes back to waiting. Real time limits work as before. The new test `early_timer` fails on the old workflow and passes on the new one.

### 2. High, fixed: agent costs are counted more than once
- **What happens:** the emails, run report, `ca_runs` and the cost limit all use a figure that is too high, so the Cost limit gate also opens too early.
- **Cause:** when a stage continues an earlier Claude session, Claude Code reports the session's running total. The runner passes it on as the stage's cost and n8n adds it up again.
- **Evidence:** in one session the reported figures were 0.53, 0.89, 2.34 and 2.46. The last step used about a third of the tokens of the first.
- **Fix:** the runner keeps each session's last total and reports only the difference (`call_cost` in `runner/stages.py`). The per-stage caps were never affected: in a test with real calls, a resumed session was not stopped by a cap below its earlier total. Figures of earlier runs are not changed.

| Run | Shown (USD) | Real, about (USD) |
|---|---|---|
| R-20261222-5751 | 7.47 | 3.71 |
| R-20261222-5752 | 1.80 | 0.99 |
| R-20261221-3313 | 4.02 | 3.33 |

### 3. Medium, fixed for the form; the API needs an n8n setting: large documents are refused with a raw error
- **What happens:** the intake API promises up to 4 files of 10 MB. Two files of 9.9 MB get `500 There was a problem executing the workflow`. One file of 9.9 MB works.
- **Cause:** n8n's request limit is 16 MB by default (`N8N_PAYLOAD_SIZE_MAX`). The runner's own limit (40 MB) was also below four full-size documents.
- **Fix:** the runner now takes four documents of 10 MB. The form does not have n8n's limit: three files of 9.9 MB went through it in Chrome.
- **Still open:** one API request can carry about 11 MB of files until `N8N_PAYLOAD_SIZE_MAX=64` is set on n8n. On the laptop that n8n is shared with another project, so it was not changed. `n8n/README.md` describes the limit and the setting.

### 4. Medium, fixed: tables and code blocks are unreadable for the approver
- **What happens:** the agent's tables and code blocks show as raw text, such as `| Field | Type | |---|---|`, on the Gate 1 page, in the Google Doc and in the Word file.
- **Cause:** `md()` in `n8n/build_workflows.py` handles only headings, lists, bold and inline code.
- **Fix:** one Markdown converter, `n8n/markdown.js`, now serves the pages, emails and documents. It also handles nested lists, quotes and links, and shows any HTML in a text as plain text. The simulated spec now has a table and a code block, so the suites check them.

### 5. Medium, fixed: two Odoo checks at once make Gate 2 fail falsely
- **What happens:** Gate 2 reports "install failed" for a good module when two checks run in one sandbox.
- **Cause:** in test mode Odoo starts its web server even with `--no-http`, so both checks want the same port. `MAX_PARALLEL_CHECKS` is 2.
- **Not active at the time:** the runner does one stage at a time (`MAX_PARALLEL_JOBS` is 1).
- **Fix:** each check gets its own ports. The new test `test_two_checks_at_once` fails on the old code and passes on the new.

### 6. Low, fixed: compiled Python files can be committed to the client's repository
`git add -A` in the runner includes `__pycache__` when the repository has no `.gitignore`. Once, this also made the retrospective stage fail at `git checkout`. In both live builds the agent added a `.gitignore` itself, which hid the problem. Fix: the runner leaves these files out of every commit, without touching the client's own `.gitignore`, and the checks no longer create them.

### 7. Low, fixed: draft numbers do not match
The page and Drive said "v1" and "v2" while the document's own text said "v2" and "v3", because the agent counts the questions round too. Fix: the runner tells the agent which draft number to write, the same one Gate 1 and Drive show.

### 8. Low, fixed: the reviewing agent was refused `git status` and `git diff`
It said so in its first review and read the files directly instead. The session logs show that the permission existed. The agent used the repository's full path, or joined the command to others that are not allowed, and the whole line was refused. Fix: the read-only git commands now also work with the full path, and the agent is told to run one command per call. Commands that change anything stay refused.

### 9. Low, fixed: a documented test command does not work on Windows
`runner/tests/test_github_app.py` needs `fcntl`, which exists only on Linux. Fix: the documentation now gives the command that runs it inside the runner, on any host.

## Live runs

### R-20261222-5751 "Customer reference code": full path
[Pull request 2](https://github.com/sxt-torchminds/test-client-addons/pull/2), 77 minutes from start to finish, 18 of them agent time.

| Step | What was checked | Result |
|---|---|---|
| Intake form | Real submission with a file, in Chrome | Pass |
| Questions | 6 relevant questions; answers used in the draft | Pass |
| Gate 1 | Draft in Google Drive and as Word; approved with a comment | Pass (defect 4) |
| Build and Gate 2 | 8 of 8 checks; 32 tests; 100% of the code tested | Pass |
| Gate 3, changes requested | Review with a line comment on GitHub, found by the 10-minute check | Pass |
| Rework | Only the requested line changed in the build; Gate 2 passed again; pull request updated | Pass |
| Gate 3, "Check GitHub now" before the merge | A review already handled is not applied twice | Pass |
| Gate 3, merge | Merged on GitHub, then recorded with the button | Pass |
| Gate 4 | Released, 0 defects | Pass |
| Gate 5 | 4 lessons proposed: 2 kept, 1 kept with edits, 1 rejected | Pass |
| Memory | 3 lessons committed to `memory-test-client` (101b4f7) | Pass |
| Closing | Email, run report in Drive and as Word, run record | Pass, except the cost (defect 2) |

### R-20261222-5752 "Customer contact sheet": rejected
| Step | What was checked | Result |
|---|---|---|
| Category "Not sure yet" | The agent suggested Report | Pass |
| Questions | 11 questions on a deliberately incomplete spec | Pass |
| Gate 1, changes requested | Both changes were in draft 2 | Pass (defect 7) |
| Gate 1, rejected | Run closed, no pull request, both people emailed, report saved | Pass |

## Client forms (signed in, in Chrome)
| Scenario | Result |
|---|---|
| Add a client: 4 wrong fields | Pass: refused, all 4 listed |
| Add a client: repository of another client | Pass: refused, client named |
| Add a client: `demo-client`, new repositories with the app installed | Pass: added and listed on the intake forms |
| Add a client: GitHub App not installed | Pass: refused after the real GitHub check |
| OCA repositories: one does not exist | Pass: refused, repository named |
| OCA repositories: `partner-contact` saved, then emptied | Pass: record and email correct; list empty again |

## Runner stopped and started
| Scenario | Result |
|---|---|
| Stage running when the runner stops | Pass: reported as interrupted, Retry gate opens |
| GitHub message while it is down | Pass: 503, "redeliver it later" |
| New stage while it is down | Pass: Retry gate opens; the retry works |
| Stage waiting in the queue | Pass: survives and runs |
| Retry of the interrupted stage | **Fail:** the gate had closed by itself (defect 1), so this retry itself is not proven |

## Paths covered by the simulated suites (both layouts)
- **Intake:** the form, the API, 17 bad-input rules, HTML in text fields, large specs, double clicks, category suggestion, priority.
- **Gates:** approve, request changes and reject; round limits; reminders; expiry of every gate; Gate 4 switched off; notes passed to the agent.
- **Failures:** Gate 2 failure, retry, retries used up, stop, no result in time, late results ignored, invalid results, a workflow crash and its alert email.
- **GitHub:** merge, request changes and close through webhooks, the 10-minute check and the button; missed deliveries; forged signatures; the wrong client's repository.
- **Closing:** no lessons, questions in the retrospective, failed memory commit.
- **Other:** cost limit and no limit, Drive refused, OCA per client, at Gate 1 and in the library, Odoo 16. Drive saving was also tested against the real Drive, on the split layout.

## After the fixes
The fixes are deployed on the laptop, in both layouts.

| Test | Result |
|---|---|
| Runner stage tests, with new ones for costs, two checks at once, compiled files, draft numbers and request size | 17 of 17 pass, also with two halves running at the same time |
| GitHub App unit tests, with the documented command | 20 of 20 pass |
| Markdown tests, including HTML safety and 7 texts from real runs (after defects 2 and 4) | 16 of 16 pass |
| Existing suite, both layouts | 27 of 27 pass on each |
| Extra suite, both layouts, with the new `early_timer` | 9 of 9 pass on each |
| Intake form in Chrome with three files of 9.9 MB, simulated run | Pass: all bytes reached the runner; the run went on to Gate 3 |
| Runner with four documents of 10 MB in one request | Accepted |
| Read-only git with the full path, real Claude Code with the review stage's permissions | Pass; a commit is still refused |
| Drive test against the real Google Drive | Pass on the split layout |

`intake_checks` now sends as many large files as fit in this n8n's request limit: one of 9.9 MB today, four once the limit is raised.

The fixes to what the agent is told (draft number, one command per call) have not been seen in a live run yet.

The corrected cost has not been seen in a live run yet. The next live run shows it: `agent_finished` in the runner log has the stage's own cost (`cost_usd`) and the session's total (`session_cost_usd`).

## Not tested
- Real GitHub webhook deliveries: the GitHub App has no webhook set up, so the 10-minute check does the work. Simulated signed deliveries pass.
- Real email sending: all mail goes to Mailpit.
- An Odoo Enterprise client, and a live run on Odoo 16.
- The client forms as a user who is not an admin.
- A hard crash or power loss of the runner (only a normal stop and start).
- The server installation: everything ran on the laptop.

## Good to know
- The time a stage waits in the queue counts toward its limit, so a long build can make the next run's stage look late.
- Each person sees an n8n permission page the first time they open the client forms.

## Left behind by the tests
- Several hundred test runs in `ca_runs`, plus their emails in Mailpit.
- Eight test folders in Google Drive under *Pilot*: R-20261222-5736, 5791, 5793, 5794, 5795, 6559, 7280 and 8340, and the test client folder with R-20261222-7312. They can be deleted.
- The `x_partner_ref_code` module is now in `main` of `test-client-addons`.
- Settings and clients are back to their earlier values, and no run is open.

## Run the suites again
Run one suite at a time, with no live stage running.

```powershell
python n8n/tests/run_tests.py
```

```powershell
python n8n/tests/run_tests_extra.py
```

Set `CA_LAYOUT=single` to test the single workflow.
