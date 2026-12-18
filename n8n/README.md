# n8n

The framework's n8n workflows, exported as JSON. They are versioned here, together with the runner
and the contract they depend on. The n8n instance itself is the existing `n8n-compose` stack.

| Workflow | File | Purpose |
|---|---|---|
| CA – code run | `workflows/ca-code-run.json` | One run, from the intake form to the end: analyse, Gate 1, build, Gate 2, review, Gate 3, retro, Gate 5 |
| CA – decision | `workflows/ca-decision.json` | The approver's decision pages: shows the page behind a gate email's button, checks the answer, wakes the waiting run |
| CA – setup | `workflows/ca-setup.json` | Creates the data tables `ca_runs` and `ca_settings`, and the default settings row. Run once per n8n instance |
| CA – error alert | `workflows/ca-error-alert.json` | Emails the approver when a CA workflow stops with an error. Error workflow of CA – code run |
| CA – ping | `workflows/ca-ping.json` | Connection test: n8n to runner and back. No Claude call |

All names start with `CA – ` (code automation), to keep them apart from the SAP UAT workflows.
Workflow IDs are fixed (`caCodeRun0000001`, `caDecision000001`, `caSetup000000001`, `caErrorAlert0001`), so the
error-workflow link and re-imports work the same on every n8n instance.

The workflow files are **generated** by `build_workflows.py` (standard-library Python):

```
python n8n/build_workflows.py
```

One script keeps the four workflows on one design (emails, decision pages, intake form), one set of
`ca_runs` columns and fixed IDs, and makes every change reviewable as code. Edit the script, build, import.

## How a run moves

```
Intake form ─ Log new run ─ analyse ─┬─ needs_input ─ email: questions ─ answers ─┐
     ▲ (logged-in n8n users only)    │                                          (back to analyse)
                                     └─ done ─ Gate 1 email ─ Approve ─ build ─ Gate 2 (checks) ─ review
                                                         └─ Reject + comment ─ (back to analyse)
review ─ Gate 3 email ─┬─ Merged ─ retro ─ Gate 5 email (keep / reject each lesson) ─ run done
                       ├─ Changes requested + comment ─ (back to build)
                       └─ Closed without merging ─ run closed
Any stage failed, Gate 2 failed, no result in time, too many rounds  →  Run failed ─ log ─ email
```

- Every gate is a branded HTML email to the approver: the run's facts, the content to judge (questions,
  technical spec, checks and pull request, or proposed lessons) and one button. The button opens a
  decision page served by **CA – decision**, in the same design. The answer wakes the waiting run.
- Each decision link carries a one-time random token (160 bits) stored with the run. It works once:
  the run clears it as soon as the decision arrives, and a new gate gets a new token. The page cannot
  wake the run by itself either: only CA – decision holds the `Gate decision` credential that the
  run's Wait node checks.
- The requester gets a "run started" email with the run number, and both requester and approver get
  the final email (done, failed or closed).
- Every step is written to the data table **ca_runs**: one row per run with status, stage, every decision
  per gate (what, when, through which approver's link, comment; oldest first, separated by ` | `), the Gate 2
  checks, rounds, branch, pull request, cost and a link to the n8n execution. The closing email (done, failed
  or closed) repeats the decisions as a table.
- Loops are limited by `max_rounds` in **ca_settings** (default 3): a fourth analyse or build round fails the run.
- Gate 2 is automatic: it passes only when the build stage returns `done` and every check is `ok`.

## Simulation (Milestone 5)

Until the real stages exist (Milestone 6), the form's **Test mode** field picks what the runner answers
(no AI, no cost, results within seconds):

| Test mode | Path it tests |
|---|---|
| Every stage succeeds | The happy path through all gates |
| Analyse asks questions first | The questions email and the answers loop |
| Build fails Gate 2 | Gate 2 failure: run failed, with the failing checks in the email and ca_runs |
| Review stage fails | A stage failure: run failed, marked "may work on a second try" |

Rejections at Gate 1 and "Changes requested" at Gate 3 are tested by answering the decision pages that way.

## One-time setup per n8n instance

1. n8n is on the `code-runner` network (see the top `README.md`).
2. Credentials (names must match exactly; values never go in this repository):

   | Credential | Type | Laptop | Server |
   |---|---|---|---|
   | Code runner | Header Auth: Name `X-Runner-Token`, Value = content of `secrets/runner_token` | yes | yes |
   | Gate mail | SMTP | host `mailpit`, port `1025`, no user, SSL/TLS off, Disable STARTTLS on | the real SMTP server |
   | Gate decision | Header Auth: Name `X-Gate-Token`, Value = a long random string (generate one; nobody needs to know it) | yes | yes |

3. Import the workflows (Workflows, Add workflow, ⋯, *Import from File*), or on the command line:
   `docker exec n8n-local-n8n-1 n8n import:workflow --input=<file>`.
   In each node with a credential warning, select the credential by name.
4. Open **CA – setup** and click *Execute workflow*. It creates `ca_runs` and `ca_settings`.
   On the server, then edit the `ca_settings` row: real approver email, sender address, n8n URL.
5. Publish **CA – error alert**, **CA – decision** and **CA – code run** (open each, click *Publish*).
   n8n 2.x runs an error workflow only when it is published; otherwise failures send no alert. The intake form is then
   at `<n8n URL>/form/ca-new-run`; decision links point to `<n8n URL>/webhook/ca/decision`.

`ca_settings.n8n_url` must be the address the approver's browser reaches n8n at: the decision links in
the emails are built from it. On the server that is the public HTTPS address.

**Upgrading an existing `ca_runs` table:** CA – setup never changes an existing table. When a new version
adds columns (this one adds `approver`, `pending_gate`, `gate_token`, `gate_page`, `resume_url`, all
text), add them in Data tables > ca_runs before importing the new workflows.

On the laptop every email lands in Mailpit, http://localhost:8025 , whatever the address.

## Stopping a run by hand

Stopping a waiting run in n8n (Executions, Stop) is safe: its decision link then shows "This run is no
longer waiting" and changes nothing. n8n does not tell the workflow it was stopped, so set the run's
`status` in **ca_runs** to `stopped` yourself, with the reason in `summary`.

## Still to come

- **Workflow B (server only):** GitHub tells n8n when a pull request is merged, so Gate 3 no longer needs
  the email form. It needs n8n to be reachable from GitHub, which the laptop is not.
- Retrying a failed stage from the failure email (today: start a new run).
- Saving the lessons kept at Gate 5 to the client's memory repository (Milestone 7).

## Changing a workflow

Change `build_workflows.py`, run it, import the changed file, publish, test, commit both the script and
the JSON. A quick experiment in the n8n editor is fine, but port it back to the script: the next build
overwrites the JSON. The JSON holds credential names and IDs, never secret values.

Credential IDs in the script (`CODE_RUNNER`, `GATE_MAIL`, `GATE_DECISION`) are this n8n instance's. On a new
instance either create the credentials with the same IDs (`n8n import:credentials`) or change the IDs at the
top of the script.
