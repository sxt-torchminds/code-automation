# Test report: n8n 3.7.4 in the browser, with the real Claude, and the upgrade of the main n8n, 30 December 2026

Second part of `test-report-2026-12-30-n8n-3.7.4.md` (the suites, 116 of 116). Code: `3905f09`, no change since. Forms, editor and live run on
`code-automation-test` (http://127.0.0.1:5680). The rehearsal used a copy of the main n8n's data.

## Result

**Everything tested passed.** Nothing had to be repaired. The main n8n (port 5679) was then upgraded from 2.48.4 to 3.7.4, see "The upgrade".

| Test | Result |
|---|---|
| Automatic checks on GitHub for the latest commit on main | Green (`n8n workflows` #22; `Runner and Gate 2` was not needed for this commit, its last run is green) |
| Intake form in Chrome: look, empty form, wrong email domain, wrong module name, wrong file type | Pass: refused with a clear message or email |
| Simulated run with two files, sent with the form, every gate answered from the emails, wrong answers included | Pass (`R-20261230-19393`) |
| Add a client: not an admin, bad names, repositories that do not exist, then `demo-client` | Pass: three refusals, then added, email sent |
| Change OCA repositories: a made-up name, then `partner-contact` | Pass |
| Update OCA versions: nothing to update, then an older commit | Pass |
| Close a lost run: a run number that does not exist, then a simulated lost run | Pass, with the closing email |
| The five forms of CA – all-in-one | Open and look right (not sent: the suites cover them) |
| The seven CA workflows in the n8n editor | Pass: 13 to 322 nodes, no unknown node, no error mark |
| Executions in the editor | Pass. CA – clients and CA – scheduler keep only failed executions, on purpose |
| One live run with the real Claude, `test-client` | Pass (`R-20261230-19446`): 29 minutes, USD 4.02 of 10, 12 of 12 tests, pull request 10 approved and merged, 3 lessons kept |
| Upgrade rehearsal on a copy of the main n8n's data | Pass, see below |

## Upgrade rehearsal

| Step | Measured |
|---|---|
| Main n8n stopped, 19 GB copied, started again | Down for 96 seconds; same files and sizes; the copy's database is intact |
| 3.7.4 on the copy, no network, no port, same key and settings | Ready after 55 seconds, 69 database steps, no error |
| CA workflows (9, of which 7 published), 11 credentials, 7 tables with their columns and rows (`ca_runs` 7,599; `ca_run_events` 91,994) | All the same; every credential can still be decrypted |
| The 4 waiting runs | Still waiting |
| n8n API with the key of today, and the five forms | Answer |

New after the upgrade, by n8n itself: a built-in "Assistant" account. The history of each workflow keeps only its current version (18 entries became 11).

## The upgrade of the main n8n

| Step | Result |
|---|---|
| Old n8n stopped, fresh full copy to the volume `n8n-local_n8n_data_v3` | 3,647 entries, every byte compared |
| 3.7.4 started on it: same key, port, networks and settings | Ready after 23 seconds, 69 database steps, no error. About 4 minutes without n8n in all |
| Compared with before: CA workflows, credentials, tables with rows, settings, waiting runs | All the same; 11 of 11 credentials can be decrypted; `uat-runner` was not restarted |
| The four old simulated runs of 24 December | Stopped in n8n and closed by CA – scheduler, with the user's yes |
| `deploy.py`, split and single layout, `--check` first, no `--force` | Pass, 0 problems |
| `run_tests.py`, then `run_tests_extra.py` (split layout) | 40 of 40 and 18 of 18 |
| All ten forms and all seven workflows in Chrome | Pass |
| One simulated run in Chrome, from the form to the end (`R-20261230-70141`) | Pass |

**Back to 2.48.4:** in `final-sap-uat-automate/n8n-compose`, put `backup-20261230-n8n-3.7.4/docker-compose.local.yml` back and run
`docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --no-deps n8n`. It starts on the old volume `n8n-local_n8n_data`, as it was on
30 December at 11:11. Everything done on 3.7.4 is then missing. The settings were checked, the way back itself was not tried.

## Worth knowing

1. **The cost limit of a run works between the stages, not inside one.** With a limit of USD 10, the build stage alone may spend up to its own cap of USD 70.
   This is the same on 2.48.4. In this live run the cost was watched from outside, with a stop at USD 9.
2. The page shown right after Gate 1 still names the old category when the approver has just changed it. The record, the emails and the later pages are right. Not checked on 2.48.4.
3. Every form asks a signed-in person once to press "Allow access". An access given on 2.48.4 still counts.
4. **Google Drive has to be reconnected** on the main n8n (credential "CA - Google Drive"). It was so before the upgrade: a run of 29 December has the
   same message. Until it is reconnected, no draft or run report is saved in Drive; the emails show the draft and say why there is no copy.

## Not tested

- Saving to a real Google Drive folder, and sending through the real mail server.
- A live run with questions, Request changes or UAT failed on 3.7.4 (tested with simulated runs).
- The old SAP UAT workflows on port 5679 (left out on purpose). None of them is published.
- The all-in-one layout with the suites on the main n8n. It is deployed, its forms open, and it passed both suites on the test stack.
- The Lenovo server.

## Left behind, nothing was deleted

- Volume `n8n-local_n8n_data`: the data of 2.48.4, unchanged. Keep it as the way back.
- Volume `n8n-local_n8n_data_rehearsal` (19 GB, holds the credentials in encrypted form) and the stopped container `n8n-rehearsal-374`.
- `demo-client` in the register of the test n8n, inactive.
- `admin_emails` and `max_run_cost_usd` of the test n8n have their old values again.
