# Test report: the workflows on n8n 3.7.4, 30 December 2026

## Result

**The workflows run on n8n 3.7.4 without any change.** Every scenario of both suites passed, in both layouts: 116 of 116. No workflow file is different: the same
files run on 2.48.4 (the laptop's main n8n) and on 3.7.4 (the version of the server, the Lenovo mini PC).

Tested in `code-automation-test` (its own n8n, http://127.0.0.1:5680) at `0ffc5ae`, with simulated stages: no AI, no cost. The main stack, its n8n and the server were not touched.

| Test | Result |
|---|---|
| Update of the n8n data (13 GB database) from 2.48.4 to 3.7.4, on a copy | Pass: ready after 18 seconds, no error; logins, credentials, tables and workflows kept |
| Two runs opened on 2.48.4 (one at Gate 1, one at Gate 3), answered on 3.7.4 with the links of the old emails | Pass, before the workflows were deployed again |
| `deploy.py`, both layouts, with its check of every expression and Code node | Pass |
| `run_tests.py`, split layout | 40 of 40 |
| `run_tests_extra.py`, split layout | 18 of 18 |
| `run_tests.py`, all-in-one layout | 40 of 40 |
| `run_tests_extra.py`, all-in-one layout | 18 of 18 |
| A run waits at Gate 1 while n8n 3.7.4 restarts | Pass |
| Gate 1 page opened and answered in a browser | Pass; the intake form sends a visitor who is not signed in to the login page |
| The server build imported into an empty n8n 3.7.4 | Pass, all seven files (import only, not published) |

## What is different in n8n 3

| Change | What it means here |
|---|---|
| Removed nodes, expression helpers and settings | None of them is used |
| Code nodes may work 60 seconds, not 300 | No risk: the slowest one in 75 executions took 0.13 seconds |
| The timer of a wait that was answered just before its limit is still not cancelled | The fixed end of every wait stays necessary; `early_timer` proves it on 3.7.4 |
| `/healthz` answers while the database is still being changed | Use `/healthz/readiness`. An `n8n import:workflow` sent too early failed twice on an empty n8n (`SQLITE_ERROR: duplicate column name`) and worked a moment later |
| `WEBHOOK_URL` is named as outdated | It still works. The new name is `N8N_WEBHOOK_URL` |
| The database is changed in one direction only | Back up the whole data folder before the update |

The messages in n8n's log during the suites are the ones 2.48.4 writes too.

## Not tested

- A live run with the real Claude on 3.7.4. It costs money and needs its own approval.
- A form filled in and sent by a signed-in person (new run, add a client, OCA, close a run). The suites check the forms, their login and the API behind them.
- Saving to a real Google Drive folder.
- The server itself: its own data, the public address through Cloudflare, the real mail server, and publishing the server build.
- The SAP UAT workflows, which share the laptop's main n8n. They have to be tested on 3.7.4 before that n8n is updated.
