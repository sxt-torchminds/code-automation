# n8n

The framework's n8n workflows: the part that moves a run from the request to the end, asks people for
decisions at the gates, and keeps the record. They are generated from code, deployed by a script and tested
end to end by a script. The n8n instance itself is the existing `n8n-compose` stack.

| Workflow | Framework name | What it does |
|---|---|---|
| **CA – code run** | Workflow A | One execution per run, from intake to the end: stages, gates, record, emails |
| **CA – decision** | gate forms | The decision pages behind the gate emails; checks each answer and wakes the run |
| **CA – GitHub events** | Workflow B | Gate 3 from GitHub: merged, changes requested or closed wakes the run by itself |
| **CA – scheduler** | reminders | Every 15 minutes: reminds people about gates waiting longer than `reminder_hours` |
| **CA – error alert** | alerting | When any CA workflow crashes: closes the affected run in the record and emails the team |
| CA – ping | connection test | n8n to runner and back, no AI (`workflows/ca-ping.json`, imported by hand) |

All names start with `CA – `, to keep them apart from the SAP UAT workflows on the same n8n.

## Layouts: five workflows or one

The same design is generated in two layouts, which can run side by side on one n8n:

| | `split` (standard) | `single` (for comparison) |
|---|---|---|
| Workflows | the five above | **CA – all-in-one**: the same five parts as labelled sections of one canvas (88 nodes) |
| Web addresses | `/form/ca-new-run`, `/webhook/ca/...` | `/form/ca-all-new-run`, `/webhook/ca-all/...` |
| Error alert | a separate workflow, so it still works when a run workflow is broken | an Error Trigger inside the same workflow (n8n runs it when that workflow fails) |
| Releasing a change | per part: a new reminder text does not touch running runs | everything at once, so not while any run waits at a gate |
| Execution list | one kind of execution per list | runs, page views, GitHub events and the 15-minute checks in one list |
| Deploy | `python n8n/deploy.py` | `python n8n/deploy.py --layout single` |
| Tests | `python n8n/tests/run_tests.py` | `CA_LAYOUT=single python n8n/tests/run_tests.py` |

Both use the same data tables. Each layout's decision pages and GitHub part work for any run (they act on the run's
own resume address); each layout's reminders go only to its own runs. In both, every entry point (a run, a gate link,
a GitHub event, the 15-minute check, a failure) starts its own execution: one canvas is not one execution.

## Files

| Path | Purpose |
|---|---|
| `build_workflows.py` | Generates every workflow (standard-library Python). Change this, not the canvas |
| `workflows/laptop/*.json`, `workflows/server/*.json` | The generated workflows, one set per target (see Environments), both layouts (see Layouts) |
| `deploy.py` | Creates/migrates the data tables, fills missing settings, adds missing credentials, imports and publishes |
| `tests/run_tests.py` | The end-to-end path tests (see Testing) |

## How a run moves

```
Intake form (people, n8n login) ─┐
Intake API (systems, X-CA-Token) ┴─ checks ─ New run ─ "run started" email ─┐
                                    └─ incomplete: "run not started" email   │
          ┌──────────────────────────────────────────────────────────────────┘
          ▼
     ┌─ Next step ─ Save the run ─ Log the events ─ Route ─┬─ stage:  send to runner ─ wait for its result ─┐
     │  (the state machine)                                ├─ gate:   email + one-time link ─ wait ─────────┤
     │                                                     └─ finish: closing email                         │
     └──────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

**Next step** is the only place that decides. It reads the run's whole history (every step taken, every stage
result, every decision) and returns the next action, the events to append, and the run's `ca_runs` row
recomputed from that history. So the record cannot drift from what happened, and every rule is in one place:

| After | Goes to |
|---|---|
| intake | analyse |
| any stage asks questions (`needs_input`) | **Questions** gate (approver), then the same stage again with the answers |
| analyse done | **Gate 1** (approver): Approve → build (continuing the analyse session); Reject + comment → analyse with the feedback. The approver also confirms or changes the **category** (see below) |
| build done or failed with checks | **Gate 2** (automatic): every check ok → review; otherwise the run fails with the failing checks |
| review done | **Gate 3**: Merged → Gate 4 (or retro when Gate 4 is off); Changes requested + comment → build; Closed → run closed |
| | Test runs: the approver records it on the decision page. Live runs: GitHub reports it (Workflow B); the page stays as a manual fallback |
| Gate 3 merged | **Gate 4** (approver, `gate4_enabled`): Released → retro; UAT failed + defects + comment → build with the feedback |
| retro done | **Gate 5** (curator): keep, edit (wording, level) or reject each lesson → `remember` with the kept ones, or done |
| a temporary failure, or no result in time | **Retry** gate: Retry (same input, new attempt) or Stop. At most 2 retries per stage |
| a permanent failure | run failed |
| a gate not answered within `gate_expiry_hours` | run expired (a reminder is sent first, after `reminder_hours`) |
| more than `max_rounds` attempts at analyse or build | run failed (retries and answered questions do not count as rounds) |

Each attempt has its own `request_id` (`<run_id>-<stage>-<attempt>`), so the runner never runs one twice and a late
result of an earlier attempt is recognised and ignored.

## Gates and links

- Every gate is a branded HTML email to the right person (approver; curator at Gate 5) with the run's facts,
  the content to judge and one button. The button opens a decision page served by **CA – decision**.
- Each link carries a one-time random token (160 bits) stored with the run and compared in constant time. It
  works once, for that gate only, until `gate_expires_at`. The run clears it at the next step.
- Answers are checked on the server: required comments (Reject, Changes requested, UAT failed), the defect count,
  and that a lesson holding client data is never kept as global. A wrong answer shows the page again with the
  problems listed and the person's input kept.
- Only CA – decision and CA – GitHub events hold the `Gate decision` credential that the run's Wait node checks, so
  neither a forwarded email nor the resume URL alone can wake a run.
- If a run was stopped by hand in n8n, the next answer finds that out, tells the person, and marks the run
  `stopped` in the record with an event.

## The record (data tables)

| Table | One row per | Written |
|---|---|---|
| `ca_runs` | run | at every step (the row is recomputed from the run's history) |
| `ca_run_events` | event: run started, stage sent, stage result, gate opened, gate decided, gate expired, reminder sent, GitHub event ignored, run finished | appended, never changed |
| `ca_memory_decisions` | lesson decided at Gate 5: kept / kept, edited / rejected, original and final wording, levels, curator | appended |
| `ca_settings` | the one settings row | by people |

`ca_runs` holds the status, stage, rounds, one column per gate (every decision, oldest first, with who, when and the
comment), the Gate 2 checks, branch, commit, pull request, agent session, cost, the open gate, and links to the n8n
execution. Together with `ca_run_events` it gives the framework's metrics: approvals at first submission, rounds,
time to decision, UAT defects, cost per run, lessons kept.

### Settings (`ca_settings`)

| Column | Default | Meaning |
|---|---|---|
| `approver_email` | | Gates 1, 3, 4, questions, retry; failure emails |
| `curator_email` | the approver | Gate 5 |
| `sender_email` | | From address of every email |
| `n8n_url` | | The address people's browsers reach n8n at; links are built from it (the public HTTPS address on the server) |
| `max_rounds` | 3 | Attempts at analyse or build before the run fails |
| `gate_expiry_hours` | 336 (14 days) | A gate closes the run as expired after this |
| `reminder_hours` | 48 | First reminder after this, then at most one a day |
| `gate4_enabled` | true | Gate 4 (UAT and release sign-off) on or off |
| `github_repos` | from `config/clients.json` | `client=owner/repo;…`: which repositories Workflow B accepts events from |

## Intake API

`POST <n8n>/webhook/ca/runs` with header `X-CA-Token` (value in `secrets/ca_api_token`, created by `deploy.py`):

```json
{"client": "pilot", "project": "Credit limit check on sales orders", "category": "enhancement", "priority": "normal",
 "mode": "live", "requested_by": "someone@example.com",
 "documents": [{"kind": "FS", "name": "FS-SAL-07.md", "media_type": "text/markdown", "content_base64": "..."}]}
```

Answers `202 {"accepted": true, "run_id": "R-…"}`, or `400 {"accepted": false, "errors": [...]}` listing every
problem. The form and the API go through the same checks: known client, category, priority, a valid branch name, an
FS document, at most 4 documents of different kinds, .pdf/.docx/.md/.txt only, no path characters, at most 10 MB each.

`category` is `enhancement`, `report` or `auto`. With `auto` (the form's "Not sure, let the AI suggest") the analyse
stage decides which category the specification fits and says why. Gate 1 shows the category with where it came from
(the requester, or the agent and its reason; the agent's view is shown when it disagrees with the requester), and the
approver confirms or changes it. Later stages get the confirmed category, which picks their playbook. `ca_runs.category`
always holds the current value; `ca_run_events` records "category suggested" and "category changed".

`priority` (`low`, `normal`, `high`) orders the runner's queue: a free runner takes the highest-priority waiting stage
first (oldest first among equals; a stage that has waited an hour moves up a level). A running stage is never interrupted.

`base_branch` is optional: without it the run starts from the client's `default_branch` in `config/clients.json`
(`main` when not set). The form has no base branch field, so form runs always use the client's default branch.

`mode` (optional, default `live`) is `live` or a test scenario (`sim-pass`, `sim-questions`, `sim-build-questions`, `sim-gate2-fail`,
`sim-review-retry`, `sim-slow`, `sim-github`): test scenarios are answered by the runner's simulation (no AI, no cost).

## Environments

The laptop build mirrors the server build; they differ only where they must:

| | Laptop | Server |
|---|---|---|
| GitHub Trigger (Workflow B) | disabled (GitHub cannot reach a laptop) | enabled: n8n registers a signed webhook (secret generated by n8n, `X-Hub-Signature-256` checked) |
| GitHub replay webhook `ca/test/github` | enabled, for the tests (needs `X-CA-Token`) | disabled |
| Intake form run mode | a field, defaulting to a test mode | no field: every form run is live |
| Email | Mailpit, http://localhost:8025 | the real SMTP server (`Gate mail` credential) |

## Deploy

```
python n8n/build_workflows.py          # after changing the script
python n8n/deploy.py --check           # what would change
python n8n/deploy.py                   # laptop
python n8n/deploy.py --target server --url https://<n8n address> --container <n8n container>
```

`deploy.py` needs an n8n API key in `secrets/n8n_api_key` (n8n: Settings > n8n API) and docker access to the n8n
container. It is safe to run again: it only adds what is missing (tables, columns, settings values, credentials),
never drops or overwrites, and it refuses to replace CA – code run while a run waits in it (`--force` overrides).
Credentials keep fixed IDs; their values come from `secrets/` and are never printed. The three original credentials
(`Code runner`, `Gate mail`, `Gate decision`) are created by hand once per instance, as before; on the server also
put a GitHub token with `admin:repo_hook` in `secrets/github_webhook_token` for `GitHub webhooks`.

n8n runs an error workflow only when it is published; `deploy.py` publishes all five.

## Testing

```
python n8n/tests/run_tests.py                       # all scenarios, about 10 minutes
python n8n/tests/run_tests.py happy github           # some of them
```

Each scenario starts a real run through the Intake API, reads the real emails in Mailpit, opens and submits the real
decision pages, replays real GitHub payloads and checks the record through the n8n API.

| Scenario | Proves |
|---|---|
| `form` | The generated forms: no base branch field, run mode on the laptop form only, "Project name"; the API's own base branch is used |
| `category` | "Not sure": analyse suggests the category, Gate 1 shows why and preselects it, the approver changes it, the build gets the confirmed one; a chosen category is shown as the requester's |
| `happy` | Every gate by its page, Gate 4 released, a lesson kept with edited wording; record, events, memory decisions, closing email; the FS file reaches the runner byte for byte (SHA-256) |
| `questions_reject` | Questions loop; the answers reach analyse; Gate 1 reject needs a comment and its feedback reaches analyse; closed at Gate 3 |
| `build_loops` | Questions at build; Gate 3 changes requested; Gate 4 UAT failed with a defect count; all lessons rejected |
| `round_limit` | A fourth spec round fails the run with the reason |
| `gate2_fail` | Failing checks stop the run; the email lists them |
| `retry` | A temporary review failure: Retry continues with a new attempt; Stop fails the run |
| `slow` | No result within the wait limit opens the retry gate; the late result of the first attempt is ignored |
| `live_refused` | Live mode on a runner without real stages fails with a clear reason |
| `security` | API token required; every bad field reported; forged, other-gate and used links refused; the resume URL alone cannot wake a run; bad answers re-shown; client data never global |
| `github` | Events from other repos, other branches, unknown runs and approvals are ignored and logged; changes requested and merge wake the run; a late event is ignored |
| `stopped` | A run stopped in n8n is detected by the next answer and marked stopped |
| `large_spec` | A 240 KB technical spec draft renders in the email and on the page |
| `reminders` | One reminder after `reminder_hours`, at most one a day, logged, link works |
| `priority` | With the runner busy, a high-priority stage that arrived later starts before a waiting low-priority one |
| `expiry` | An unanswered gate: the link says expired and the run closes as expired |

Not covered by these tests (check by hand): the real GitHub delivery (server only), a real SMTP server, the intake
**form**'s file upload (submit it yourself in a browser; the API covers the same checks), and CA – error alert after
a real crash.

## Stopping a run by hand

Stop it in n8n (Executions > Stop). The record is corrected the next time someone uses the run's link; to correct it
at once, set `status` to `stopped`, `finished_at`, and clear `pending_gate` and `gate_token` in `ca_runs`.

## Changing a workflow

Change `build_workflows.py`, run it, deploy, run the tests, commit the script and the JSON together. An experiment in
the n8n editor is fine, but port it back: the next deploy overwrites it. The JSON holds credential names and IDs,
never secret values.
