# n8n

The framework's n8n workflows: the part that moves a run from the request to the end, asks people for
decisions at the gates, and keeps the record. They are generated from code, deployed by a script and tested
end to end by a script. The n8n instance itself is the existing `n8n-compose` stack.

| Workflow | Framework name | What it does |
|---|---|---|
| **CA – code run** | Workflow A | One execution per run, from intake to the end: stages, gates, record, emails |
| **CA – decision** | gate forms | The decision pages behind the gate emails; checks each answer and wakes the run |
| **CA – GitHub events** | Workflow B | Gate 3 from GitHub: the GitHub App reports every client repo's pull request events to one signed address; merged, changes requested or closed wakes the run by itself |
| **CA – clients** | client register | The Add a client and Change OCA repositories forms (admins) and the clients API: checks the GitHub App can reach the client's repos and that its OCA repositories exist for its Odoo version, registers the client, puts it on the intake form |
| **CA – scheduler** | reminders, stopped runs, OCA library | Every 15 minutes: reminds people about gates waiting longer than `reminder_hours`. Every Monday at 03:00: updates the OCA library and emails the admins about any repository that needs attention. Every 5 minutes: closes runs stopped in n8n, with the closing email and report. Every day at 08:00: one email about runs n8n lost. The form Close a lost run (admins) |
| **CA – error alert** | alerting | When any CA workflow crashes: closes the affected run in the record and emails the team. A run stopped in n8n is closed as stopped, without an alert |
| CA – ping | connection test | n8n to runner and back, no AI (`workflows/ca-ping.json`, imported by hand) |

All names start with `CA – `, to keep them apart from the SAP UAT workflows on the same n8n.

## Layouts: six workflows or one

The same design is generated in two layouts, which can run side by side on one n8n:

| | `split` (standard) | `single` (for comparison) |
|---|---|---|
| Workflows | the six above | **CA – all-in-one**: the same six parts as labelled sections of one canvas (about 300 nodes) |
| Web addresses | `/form/ca-new-run`, `/form/ca-add-client`, `/form/ca-client-oca`, `/form/ca-update-oca`, `/form/ca-close-run`, `/webhook/ca/...` | `/form/ca-all-new-run`, `/form/ca-all-add-client`, `/form/ca-all-client-oca`, `/form/ca-all-update-oca`, `/form/ca-all-close-run`, `/webhook/ca-all/...` |
| Error alert | a separate workflow, so it still works when a run workflow is broken | an Error Trigger inside the same workflow (n8n runs it when that workflow fails) |
| Releasing a change | per part: a new reminder text does not touch running runs | everything at once, so not while any run waits at a gate |
| Execution list | one kind of execution per list | runs, page views, GitHub events, clients added and the 15-minute checks in one list |
| Deploy | `python n8n/deploy.py` | `python n8n/deploy.py --layout single` |
| Tests | `python n8n/tests/run_tests.py` | `CA_LAYOUT=single python n8n/tests/run_tests.py` |

Both use the same data tables. Each layout's decision pages and GitHub part work for any run (they act on the run's
own resume address); each layout's reminders and its check for stopped runs cover only its own runs. Adding a client in either layout puts it on both
layouts' intake forms. In both, every entry point (a run, a gate link, a GitHub event, a client added, the 15-minute
check, a failure) starts its own execution: one canvas is not one execution. The GitHub App has one webhook address:
point it at the split layout's (`/webhook/ca/github`).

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

**Waits have a fixed end.** A stage waits until its time limit, a gate until its link expires, and the node after each
wait checks that time. This matters because n8n (2.48.4 and 3.7.4) keeps the timer of a wait that was answered shortly before its
limit, and that timer wakes the run's next wait. A run woken early with no answer simply goes on waiting.

**Stage time limits:** analyse 60 minutes, build 240, review 90, retro 30 (runner README); n8n waits 10 minutes longer.
The runner works on one stage at a time, so a stage may first wait in its queue behind another run. That time does not
count: when a wait ends without an answer, n8n asks the runner, and goes on waiting while the stage is queued or has not
had its full time since it started.

| After | Goes to |
|---|---|
| intake | analyse |
| any stage asks questions (`needs_input`) | **Questions** gate, then the same stage again with the answers |
| analyse done | **Gate 1**, on draft v1, v2 …: **Approve** → build (continuing the analyse session); **Request changes** + comment → analyse with the feedback, which writes the next draft; **Reject** + comment → run closed as `rejected: Gate 1`, nothing is built. The submitter also confirms or changes the **category** (see below). With Google Drive on, the draft is also saved in the client's Drive folder and attached as Word (see "Google Drive") |
| build done or failed with checks | **Gate 2** (automatic): every check ok → review. A check failed → the submitter decides (see "A failed Gate 2"): **Try again** + optional note → build; **Stop** → `failed: Gate 2`. A build that reports no checks at all fails the run |
| review done | **Gate 3**: Merged → Gate 4 (or retro when Gate 4 is off), after the merge check (see "GitHub events"); Changes requested + comment → build; Closed → run closed |
| | Test runs: the submitter records it on the decision page. Live runs: GitHub reports it (Workflow B); the page stays as a manual fallback |
| | Live runs: a review with comments on lines of code passes those comments to the build with the review's summary |
| Gate 3 merged | **Gate 4** (`gate4_enabled`): Released → retro; UAT failed + defects + comment → build with the feedback, on a run branch started again from the merged base branch, then a new pull request (`runner/README.md`, The run branch after a merge). The page and the email list what the review leaves for a person to check |
| retro done | **Gate 5**: keep, edit (wording, level: client or project) or reject each lesson, and optionally add one → `remember` with the kept and added ones and the as-built spec. No lesson proposed: `remember` at once, without a gate |
| Gate 5 decided, or no lesson proposed | `remember` files the lessons and the as-built spec, with the release notes and what a deployment needs, in the client's memory repo → done. It runs for the spec alone too, also when Gate 5 expired (the run then ends as expired); a run with neither is done at once |
| a temporary failure, or no result in time | **Retry** gate: Retry (same input, new attempt) or Stop. At most 2 retries per stage |
| a permanent failure | run failed |
| a gate not answered within `gate_expiry_hours` | run expired; at Retry, Cost limit and a failed Gate 2: run failed, with the reason (a reminder is sent first, after `reminder_hours`) |
| more than `max_rounds` attempts at analyse or build | run failed (retries, answered questions and tries after a failed Gate 2 do not count as rounds) |
| the run's agent cost has reached its limit (`max_run_cost_usd`) when a stage is due | **Cost limit** gate: Continue with a higher limit for this run (more than already spent) → that stage; Stop → `failed: cost limit`. `remember` calls no agent, so it never waits for money |

**A failed Gate 2.** Nobody can pass a failed check by hand: the only way to the review is a build whose checks all pass.
The email and the page show every check, the branch, the cost so far and the tries left.
- **Try again** sends the build again. It continues its own session and files, gets the failed checks as `feedback`
  (gate `gate2`) and the submitter's note as a note. It may ask questions, and the cost limit applies as for any stage.
- At most **two** more builds per round (`MAX_GATE2_TRIES`), then the run ends as `failed: Gate 2`. A new round (Gate 3
  or UAT sent the work back) has two again.
- When the secret scan stopped the build, nothing is on GitHub; the page says so, and the next build goes on from the
  files kept in the run's workspace (`runner/README.md`, Secret scan).
- `ca_runs.gate2` holds the latest automatic result, then the decisions.

**Notes for the agent.** Every page has a comment box, except Gate 5, which has *Add your own lesson*. A comment that
sends work back (Request changes, Changes requested, UAT failed) reaches that stage as `feedback`; the review and the
retro after a build get the build's too, so neither takes a requested change for one nobody asked for. A comment given
with an answer that sends nothing back (Approve, Merged, Released, Retry, Try again) is a **note**: it goes with every later
stage as `input.notes` (gate, outcome, note, who, when), including retries, so a person can tell the agent how to do
something without rejecting the work. A Reject comment closes the run and is the reason in the closing email.

Each attempt has its own `request_id` (`<run_id>-<stage>-<attempt>`), so the runner never runs one twice and a late
result of an earlier attempt is recognised and ignored.

## Gates and links

- Every gate is a branded HTML email to the person who submitted the run, with the run's facts,
  the content to judge and one button. The button opens a decision page served by **CA – decision**.
- Each link carries a one-time random token (160 bits) stored with the run and compared in constant time. It
  works once, for that gate only, until `gate_expires_at`. The run clears it at the next step.
- Answers are checked on the server: required comments (Gate 1 Request changes and Reject, Changes requested, UAT failed), the defect count, a new cost limit above what was spent,
  and that a lesson has a level, client or project. A wrong answer shows the page again with the
  problems listed and the person's input kept.
- Only CA – decision and CA – GitHub events hold the `Gate decision` credential that the run's Wait node checks, so
  neither a forwarded email nor the resume URL alone can wake a run.
- If a run was stopped in n8n, its links show "no longer waiting" and close the run ("Stopping a run by hand").

## Who gets which email

The person who submits a run decides everything about it. The admins (`admin_emails`) are kept informed.

| Email | Submitter | Admins |
|---|---|---|
| Run started, run ended (with the run report), run not started | Yes | Copy |
| Questions, Gates 1, 3, 4 and 5 | **Decides** | No |
| Cost limit | **Decides** | Copy |
| Retry (a stage failed) | **Decides** | Copy |
| Gate 2 failed: try again or stop | **Decides** | Copy |
| Reminder | Yes, with the link | Copy |
| Run stopped in n8n, or closed by an admin (with the run report) | Yes | Copy |
| Runs n8n lost, or n8n cannot be asked (once a day) | | Yes |
| Workflow error (the run is closed) | What happened, and to start a new run | Own alert, with the link to the execution |
| Client added or deactivated, OCA repositories changed | Yes | Yes |
| Weekly OCA library problems | | Yes |

- **A copy has no button and no link** and says that no action is needed. It is made from the submitter's email by
  taking them out (`adminCopy`), so nobody can decide with it.
- **One email per person:** an admin who submits a run gets the submitter's email only.
- **No submitter** (an API run without `requested_by`): the first address in `admin_emails` decides; other admins get
  the copies.
- **Every form asks for the person's company email**, because people may share one n8n login. The address must be on a
  domain in `email_domains`. One that is not is refused with the reason and gets no email: the client forms show the
  reason on the page; the intake form answers before the checks run, so the first admin gets *Run not started*.
- **The address is what the person typed, not proof of who they are.** The n8n login is recorded next to it: in the
  *run started* event, and in the client emails.
- **Peer review:** the submitter approves the spec, so a different developer should review and merge the pull request
  at Gate 3. GitHub decides who may merge.

## The record (data tables)

| Table | One row per | Written |
|---|---|---|
| `ca_runs` | run | at every step (the row is recomputed from the run's history) |
| `ca_run_events` | event: run started, stage sent, stage result, gate opened, gate decided, gate expired, reminder sent, cost limit raised, document saved / not saved (Google Drive), GitHub event ignored / caught up / check failed, run finished | appended, never changed |
| `ca_memory_decisions` | lesson decided at Gate 5: kept / kept, edited / rejected / added (the submitter's own, `OWN1`), original and final wording, levels, curator | appended |
| `ca_client_events` | change to one of a client's OCA repositories: added, removed, commit fixed (for the first time), updated; old and new commit, who, when, the run (Gate 1) | appended, never changed |
| `ca_settings` | the one settings row | by people |
| `ca_clients` | client: short name, name, code repo, memory repo, default branch, Odoo version and edition, OCA repositories (`oca_repos`, comma-separated, each with its commit), active, who added or changed it and when | by CA – clients, and by CA – code run when Gate 1 adds an OCA repository; by people for small edits |

`ca_runs` holds the status, stage, rounds, one column per gate (every decision, oldest first, with who, when and the
comment, and at Gate 1 the draft version it judged), the Gate 2 checks (of the final commit, with the reviewer's fixes), branch, commit, pull request, files changed, the client's OCA repositories and the OCA modules the change depends on (`oca_repos`, `oca_dependencies`), agent session, cost (total, per stage, the run's limit), agent minutes, the open gate, the run's Google Drive folder, and links to the n8n
execution. `closing` is filled only while a stopped run is being closed.

Three columns serve the comparison of runs (`runner/README.md`, Which code ran). `runner_versions`: every version of the runner that worked on the run, with
its stages, for example `v1.0.0 (65c3f31eecac): analyse, build · v1.1.0 (0f9e8d7c6b5a): build, review`. `build_checks_each`: how often the agent ran the
full Gate 2 checks in each build attempt, for example `3 · 1`, and `build_checks`: the total. When a value is not known the text says `not recorded` and the
total is empty, never 0. They are empty in runs from before 2026-12-25, whose reports say `not recorded`.

`ca_runs` and `ca_run_events` together give the framework's metrics: approvals at first submission, rounds,
time to decision, UAT defects, cost per run, build attempts to green, lessons kept.

**How long n8n keeps the documents.** A run's execution holds the uploaded documents. n8n deletes finished executions by
its own setting, `EXECUTIONS_DATA_MAX_AGE` (n8n's default: 336 hours, 14 days; not set on the laptop, so the default
counts). It applies to every workflow of that n8n, so check it on the server and agree the time with the clients. The
runner's copies are deleted after 30 days (`runner/README.md`, Cleanup).

### Settings (`ca_settings`)

| Column | Default | Meaning |
|---|---|---|
| `sender_email` | | From address of every email |
| `n8n_url` | | The address people's browsers reach n8n at; links are built from it (the public HTTPS address on the server) |
| `max_rounds` | 3 | Attempts at analyse or build before the run fails |
| `gate_expiry_hours` | 336 (14 days) | A gate closes the run as expired after this |
| `reminder_hours` | 48 | First reminder after this, then at most one a day |
| `gate4_enabled` | true | Gate 4 (UAT and release sign-off) on or off |
| `admin_emails` | | The admins (comma-separated): they get the copies and alerts ("Who gets which email"). An n8n login may use the client forms only when its email is in this list. With one shared login in the list, everyone who has that login can change clients |
| `email_domains` | the domains of `admin_emails` | The company's email domains (comma-separated), for example `company.com`. Every address typed on a form or sent by API must be on one of them |
| `approver_email`, `curator_email` | | No longer used: the submitter decides. `approver_email` stands in only while `admin_emails` is empty |
| `max_run_cost_usd` | 350 | Agent cost limit per run, in USD (0: none). When a run has reached it, the next stage waits at the Cost limit gate. Each stage also has the runner's own cap (`--max-budget-usd`), so one stage cannot run away either |
| `drive_enabled` | false | Save each Gate 1 draft in Google Drive and attach it to the email (see "Google Drive") |
| `drive_root_folder_id` | | The Drive folder that holds one folder per client: the last part of its address in the browser |

## Google Drive

With `drive_enabled`, each Gate 1 draft is saved as a Google Doc and attached to the Gate 1 email as a Word file,
and so is the run report when the run ends:

```
<root folder> / <client name> (<client>) / <run id> · <project> / TS draft v1 · <run id> · <project>
                                                                 TS draft v2 · …   (after Request changes)
                                                                 Run report · <run id> · <project>
```

Folders are found by app properties set on them (`ca_client`, `ca_run`), not by name, so renaming one never makes a
duplicate. The document has the run's facts, a "draft, not approved" status, the summary and the spec with real
headings, lists, tables and code blocks. People may read and comment on it in Drive; the decision is still made on the decision
page, and its record names the draft version and the Drive revision it judged. The run's folder link is kept in
`ca_runs.drive_folder` and each save is logged (`document saved`).

If Drive fails (not connected, no access, Google down), the gate still goes out with the full draft in the email and a
note saying why there is no copy, and the failure is logged (`document not saved`). Drive never holds up a decision.

The calls go to the Drive API with n8n's **Google Drive OAuth2** credential (the Google Drive node cannot convert a
page into a Google Doc or export it as Word). Set it up once:

1. In Google Cloud Console (a project of the company's Google Workspace): enable the **Google Drive API**; set up the
   OAuth consent screen (Internal for a Workspace); create an **OAuth client ID** of type *Web application* with the
   redirect URI `<n8n_url>/rest/oauth2-credential/callback` (laptop: `http://localhost:5679/rest/oauth2-credential/callback`;
   server: the public HTTPS address).
2. In n8n: **Credentials → Google Drive** (created empty by `deploy.py`, ID `caGoogleDrive001`): paste the client ID
   and secret, **Sign in with Google** with the account that owns the folders (a shared service mailbox is better
   than a person's account), save.
3. In Google Drive: make the root folder (for example *Code automation – clients*), share it with the reviewers, and
   copy its ID from the address bar.
4. In `ca_settings`: `drive_root_folder_id` = that ID, `drive_enabled` = true.
5. Prove it: `CA_DRIVE_ROOT=<folder id> python n8n/tests/run_tests.py drive` (saves two drafts and a run report in
   a test run's folder under *Pilot (pilot)*; delete that folder afterwards). The other test scenarios never write to
   Drive: the test runner turns `drive_enabled` off while they start and puts it back at the end.

## Intake API

`POST <n8n>/webhook/ca/runs` with header `X-CA-Token` (value in `secrets/ca_api_token`, created by `deploy.py`):

```json
{"client": "pilot", "project": "Credit limit check on sales orders", "category": "enhancement", "priority": "normal",
 "mode": "live", "requested_by": "someone@company.com", "module_name": "tm_sale_credit_limit",
 "documents": [{"kind": "FS", "name": "FS-SAL-07.md", "media_type": "text/markdown", "content_base64": "..."}]}
```

Answers `202 {"accepted": true, "run_id": "R-…"}`, or `400 {"accepted": false, "errors": [...]}` listing every
problem. `requested_by` is the person who decides at every gate; without it the first admin does. The form and the API go
through the same checks: a company email (`email_domains`), an active client in `ca_clients`, category, priority, a valid branch name, an
FS document, at most 4 documents of different kinds, .pdf/.docx/.md/.txt only, no path characters, at most 10 MB each.

One API request must also fit n8n's own limit, `N8N_PAYLOAD_SIZE_MAX` (16 MB unless set): about 11 MB of files in
total, because base64 adds a third. Past it n8n answers a plain `500` before the workflow runs. To accept 4 files of
10 MB by API, set `N8N_PAYLOAD_SIZE_MAX=64` on the n8n container and restart it; it applies to every workflow of that
n8n. The form does not have this limit.

`category` is `enhancement`, `report`, `form` (a printed document for one record, such as an invoice), `workflow` (a business process in Odoo: states, approvals, reminders), `interface` (a repeated exchange with another system), `conversion` (data of another system, loaded once) or `auto`. With `auto` (the form's "Not sure, let the AI suggest") the analyse
stage decides which category the specification fits and says why. Gate 1 shows the category with where it came from
(the requester, or the agent and its reason; the agent's view is shown when it disagrees with the requester). The
submitter is asked to confirm or change it only when something is open: the requester was not sure, or the agent
disagrees. When requester and agent agree, the category is a fact on the page, not a field (Request changes with a
comment can still change it). Later stages get the confirmed category, which picks their playbook. `ca_runs.category`
always holds the current value; `ca_run_events` records "category suggested" and "category changed".

`priority` (`low`, `normal`, `high`) orders the runner's queue: a free runner takes the highest-priority waiting stage
first (oldest first among equals; a stage that has waited an hour moves up a level). A running stage is never interrupted.

`base_branch` is optional: without it the run starts from the client's `default_branch` in `ca_clients`
(`main` when not set). The form has no base branch field, so form runs always use the client's default branch.
Each run keeps a copy of its client's repositories, Odoo version and edition (`ca_runs`), and sends them to the runner
with every stage (`client_profile`); editing the client later does not change a run already started.

`module_name` is optional, as on the form (*Module name, optional*): the technical name of the module, which is also its folder in the client's repository.

- **Empty:** the agent chooses the name, by the rules and the client's memory.
- **A name:** the agent has to use exactly this one, also when the client's memory has another rule for names. It is 2 to 63 characters: letters a to z, digits and `_`, a letter
  first. Capital letters and spaces are tidied (`TM Sale Credit Limit` becomes `tm_sale_credit_limit`), and the *run started* email shows both. Anything else is refused with
  the reason, like every other mistake in a request.
- **The name of a module the client has already:** the change is made in that module. Gate 1 says so.
- **A name that is taken** (a module of standard Odoo, of Odoo Enterprise where its source is configured, or of the client's OCA repositories): the runner says so before the agent
  starts, so the run ends as `failed: analyse` with the reason and costs nothing (`runner/README.md`, The module's name).
- **Another name later:** ask for it at Gate 1 with *Request changes*. That counts more than the form; the next draft's page names both and says why.
- `ca_runs` has the name asked for (`module_asked`) and the module the run builds (`module`, known after analyse). Gate 1, the *run started* email and the run report show the name only
  when one was asked for. The branch (`run/R-…`) and the repository keep their names.
- Two open runs with the same new name do not see each other: the pull request that is merged second has a conflict on GitHub.

`mode` (optional, default `live`) is `live` or a test scenario (`sim-pass`, `sim-questions`, `sim-build-questions`, `sim-gate2-fail`, `sim-gate2-retry`,
`sim-review-retry`, `sim-slow`, `sim-github`): test scenarios are answered by the runner's simulation (no AI, no cost).

## Clients

The client register is the `ca_clients` table. A client is added once its GitHub side is ready: the Code automation
GitHub App (README, "GitHub App") is installed on the client's code repository and on its memory repository. Nothing
secret is entered anywhere: GitHub access is the app's, with a token limited to the run's repositories each time.

**People:** the **Add a client** form (`/form/ca-add-client`, n8n login, only `admin_emails`): your company email, client name, short name,
code repository, memory repository, default branch (optional, `main`), Odoo version, edition, and the OCA repositories
the client runs in production (optional). The form offers only the Odoo versions the runner builds and tests on (20.0
and 16.0: `ODOO_VERSIONS` in `build_workflows.py`), Community or Enterprise; the API refuses any other version with the
reason. The page then says "Client added" or lists every problem. For an Enterprise client the *Client added* email
also says whether Odoo Enterprise is available to the checks (it needs a read-only token on the runner,
`secrets/odoo-enterprise/token`); without it the client's runs are checked with Community only. The **Change OCA
repositories** form (`/form/ca-client-oca`, same people) replaces a client's OCA list, and the **Update OCA versions** form (`/form/ca-update-oca`, same people)
moves its repositories to other commits.

**Systems:** `POST <n8n>/webhook/ca/clients` with header `X-CA-Admin-Token` (value in `secrets/ca_admin_token`):

```json
{"action": "add", "client": "acme", "display_name": "Acme Sdn Bhd", "code_repo": "acme-co/acme-odoo-addons",
 "memory_repo": "our-company/memory-acme", "default_branch": "main", "version": "20.0", "edition": "community",
 "actor": "admin@company.com"}
```

| Answer | When |
|---|---|
| `201` | Added: saved in `ca_clients`, on the intake form(s), confirmation email sent |
| `400` | A field is wrong (all problems listed) |
| `409` | The short name exists, or the code repo already belongs to another client |
| `422` | The GitHub App cannot reach a repo: not installed, a missing permission, an archived repo, or no such branch |
| `502` / `503` | GitHub could not be asked (unreachable), or the GitHub App is not set up on the runner yet |

`"oca_repos"` (optional) is a list or comma-separated text of OCA repositories, by name
(`partner-contact`), `OCA/partner-contact` or GitHub address, each alone (fixed at its current commit) or with the commit production
runs (`partner-contact@<40 characters>`). `{"action": "set_oca", "client": "acme", "oca_repos":
"partner-contact, server-ux"}` replaces the list (`200`; an empty list removes them all). Each repository is checked on
GitHub before it is saved (it exists under OCA and has a branch for the client's Odoo version; `422` with the reason
otherwise), that version's OCA library fetches it at once, and the admins get an email with the list before and after. The commit of a
repository the client has already does not change this way (`400` when another one is typed).

`{"action": "update_oca", "client": "acme", "oca_repos": "partner-contact@<40 characters>, server-ux"}` moves these repositories to the
commit given, or to the current one; without `oca_repos`, every repository of the client to its current one. `200` with
`oca_changes` (`[{repo, commit_before, commit_after}]`), `400` a repository the client does not have or a commit that is not a full one,
`409` nothing would change, `422` the commit is not on the branch of the client's Odoo version.

`{"action": "deactivate", "client": "acme"}` takes a client off the intake form and refuses new runs for it (`200`);
runs already started go on, and its history stays. Small edits (name, default branch, version) can be made in the table;
for another repository, deactivate the client and add it again under a new short name.

What happens on add: the request is checked, the runner asks GitHub as the app whether it is installed on both repos
with the permissions runs need (contents and pull requests: write) and whether the default branch exists, the client
is saved, every intake form on this n8n gets the new client list (through the n8n API: the `n8n API` credential), and
the admins get a confirmation email. The intake form's list is also rewritten from the table at every deploy.

Upgrading from `config/clients.json`: the first deploy copies its clients into `ca_clients` (repositories only; the
GitHub App replaces their tokens, so revoke those once the app is installed).

## OCA

How OCA modules fit in is described in the root README ("OCA modules"); the runner side in `runner/README.md` ("OCA").
In n8n:

- **Fixed commits.** `ca_clients.oca_repos` names each repository with its commit: `partner-contact@<40 characters>, server-ux@...`.

  | When | Which commit |
  |---|---|
  | A repository is added (Add a client, Change OCA repositories, `set_oca`) | The one typed with it (`partner-contact@<full commit>`), or the current one. A repository the client has already keeps its commit |
  | Gate 1 adds a proposed one | The one the page showed, for this run and the client |
  | **Update OCA versions** form (admins; API action `update_oca`) | The one typed, or the current one; empty: every repository to its current one. The only way to move a commit |
  | Weekly sync | Never moves one. A client from before commits were fixed gets its first one here, and the admins an email |

  A short, unknown or wrong commit (another branch, a fork) is refused with the reason and nothing is saved. Every change is one
  row in `ca_client_events` (who, when, old and new commit) and an email to the admins with a link that compares the two on GitHub.
- **The client's list travels with the run.** At intake the client's `oca_repos` go into the run's profile, which
  every stage request carries (`client_profile.oca_repos`, only when the client has some: a client without OCA sends
  exactly the same request as before). The run keeps the commits it started with, also when an admin updates the client meanwhile.
  The run's record keeps the list (`ca_runs.oca_repos`); for names without a commit, with the ones the runner fixed at analyse.
- **Gate 1.** The page shows the client's OCA repositories with the commits the agent read, and any repository the
  agent proposes, with the modules, why, the fallback if it is not added, and whether the runner found it for the
  client's Odoo version.
  Each proposal found is a required choice with Approve: *Add to the client* or *Do not add* (one that was not found
  cannot be added). An added repository is saved to the client in `ca_clients` (`changed_by` names the run), the
  library fetches it, and the build may depend on it; a declined one reaches the build and review as a decision to
  follow (`input.oca_decisions`). Both are logged (`oca repo added` / `oca repo declined`) and recorded in `gate1`.
  An addition changes the client register, so the submitter and the admins get the same "OCA repositories changed" email as for a
  change made with the form (the run, what was added, the list before and after, who decided); if that email cannot
  be sent, the run goes on.
- **Gate 3 and the run report** list every OCA module the change depends on, with its repository, commit and licence
  (`ca_runs.oca_dependencies`); the run report also lists the client's repositories and the Gate 1 proposals.
- **The client's glossary.** The "Client added" email says whether the client's memory repository has a glossary, and otherwise what to do, with the starter
  to fill in. Gate 1 has one line about it on a run's first draft, only when somebody has something to do (`runner/README.md`, The client's glossary).
- **Licences to check.** Gate 1, Gate 3 and the run report show a yellow box (in the report a section) when the module's licence may not fit one of its
  dependencies, for example LGPL-3 on an AGPL-3 module; at Gate 1 also what adding a proposed repository would mean. The sentences are the
  runner's (`runner/README.md`, Licence warning). It asks nothing and stops nothing, and is not there without a finding.
- **Weekly sync.** CA – scheduler, every Monday at 03:00, asks the runner to update the library once per Odoo version in
  use (20.0 always), each time with the repositories of the active clients on that version (`POST /refs/sync` with
  `version`; `prune`: problems of repositories no client uses are forgotten, and copies of commits that no active client and no open run uses are removed; `enterprise: true` when the version has
  Enterprise clients). It emails the admins once, with a section per version ("[OCA library] Repositories need
  attention"), only when a repository could not be synced, an OCA module needs a Python package the image lacks, or a
  configured Odoo Enterprise could not be updated. Run it now: `POST <n8n>/webhook/ca/admin/oca-sync` with `X-CA-Token`
  (`{"simulate": true}` in tests; it then fixes missing commits only for the clients in `fix_clients`).

## Requirements at Gate 1

The Gate 1 email and page say how many requirements of the document have acceptance criteria, and list each one that has none, or is covered only in part,
with the agent's reason. The whole table is at the end of the draft. When the agent's list still has mistakes after one correction, a yellow box names them.
Nothing is shown for a run without a list. The checks are the runner's (`runner/README.md`, From requirement to test).

## Run report

Every run that ends (done, rejected, closed, expired, failed) gets a run report, as the framework asks: what changed,
the decisions made, time and token cost. The closing email carries a summary (files changed, release notes, time and
cost by stage, every decision) and the full report as an attachment: a web page, or a Word copy with a Google Doc link
when Google Drive is on. The report holds the run's facts and outcome, lead time and agent time, what a deployment needs with the release notes in one
section (`runner/README.md`, Deployment; only for a run that reached the retro), the files changed and
the Gate 2 checks, the table from every requirement of the document to its criteria, tests and code (`runner/README.md`, From requirement to test; a run that
ends before the review shows the requirements and criteria of its last draft), every decision with its comment, the model and effort, attempts, time and cost per stage (from the
runner's result, `agent`; see `runner/README.md`, "Stages"), the Gate 5 lessons, the review
findings and the as-built spec. The email and the report also say where the as-built spec is kept in the client's memory
repository (a link to that commit on a live run), or that it is only in the report. When `remember` fails, the run ends as `failed: remember`: the
change is finished, and the email says that the lessons and the spec are in the attached report. `ca_runs` keeps the figures (`cost_usd`, `cost_by_stage`,
`agent_minutes`, `files_changed`) for the metrics. On test runs the costs are sample figures and say so.

## GitHub events

GitHub sends the pull request events of every repository the app is installed on to one address,
`<n8n>/webhook/ca/github`. CA – GitHub events hands the exact bytes and GitHub's signature (`X-Hub-Signature-256`)
to the runner, which holds the app's webhook secret and checks it (HMAC-SHA256, constant-time compare). An unsigned
or wrongly signed delivery is refused with `401` before anything is read; when the runner cannot check, `503` (GitHub
shows the failed delivery, which can be redelivered from the app's settings). A signed event decides Gate 3 only when
its repository is a client's code repo in `ca_clients` and its branch is a run branch (`run/R-…`).

GitHub's review event holds only the review's summary. When a review requests changes, CA – GitHub events asks the
runner for the review's comments on lines of code (`POST /github/review-comments`) and passes them to the build as
`path:line (who): comment` under the summary. If they cannot be read, the run still goes on, with a note to read them
on the pull request.

**Was the merge approved?** GitHub Free cannot lock a private repository's main branch, so anyone who may write to it can
merge without a review, or add a commit after the checks. Every merge is therefore checked with GitHub, whichever way it
is learned (runner `POST /github/pr-status`, `merge_check`): a person approved it in a review, that review and the merge
are of the commit Gate 2 checked last (`ca_runs.commit`: the build's, then the review's), it went into the run's base
branch, and nobody's change request was still open.

- Verified: the run's record says "approved by …; the commit Gate 2 checked", and the Gate 4 page names both.
- Not verified: the run goes on, since a merge cannot be taken back from here, but the record says `NOT VERIFIED` with
  the reasons, `merge not verified` is logged, the admins get an email at once (no link to decide), and the Gate 4 page
  shows the reasons above the answer. With Gate 4 off, the record, the log and the email remain.
- GitHub cannot be asked at that moment: nothing is decided; `github check failed` is logged and the 10-minute check
  asks again.

The check reports, it does not prevent: only branch protection (a paid GitHub plan) does. It also cannot see whether the
reviewer is the submitter, because GitHub knows logins and the run knows email addresses; the names are shown instead.

**Missed deliveries.** GitHub does not resend a delivery that failed (n8n or the tunnel down). Every 10 minutes
CA – GitHub events compares each live run that has waited at Gate 3 for more than 10 minutes with GitHub itself
(runner `POST /github/pr-status`): merged, closed, or a review that requested changes after the gate opened (and was
not followed by an approval) decides Gate 3 as the webhook would have, with the line comments, and the run log says
`github event caught up`. When GitHub cannot be asked, `github check failed` is logged at most every 6 hours per run
and the run keeps waiting (the Gate 3 reminders still go out).

**Check GitHub now.** On a live run, the Gate 3 page records nothing by hand: Merged typed on a page while the pull
request is still open would let the run go on with code that is not in the client's branch. Its one button,
**Check GitHub now**, asks GitHub at once (the same runner call); merged, closed or a change request decides Gate 3
right away ("confirmed with Check GitHub now" in the record), an open pull request shows the page again with what
GitHub says, and nothing is recorded. Test runs without GitHub (`sim-pass`) keep the outcome form.

## Environments

The laptop build mirrors the server build; they differ only where they must:

| | Laptop | Server |
|---|---|---|
| GitHub App webhook `ca/github` | the same; GitHub reaches it only through a tunnel (A real run, step 5), so the tests send signed deliveries | the public HTTPS address |
| Intake form run mode | a field, defaulting to a test mode | no field: every form run is live |
| Email | Mailpit, http://localhost:8025 | the real SMTP server (`Gate mail` credential) |
| IDs of the `Code runner`, `Gate decision` and `Gate mail` credentials | the ones at the top of `build_workflows.py` | `SERVER_CREDENTIAL_IDS` in `build_workflows.py`: the ones on the server's n8n |

### Versions of n8n

Every n8n here is on **3.7.4** since 2026-12-30: the server, the laptop's main n8n and the test stack. The same workflow files also run on **2.48.4**, the
version before. Both suites passed on 3.7.4 in both layouts (`docs/test-report-2026-12-30-n8n-3.7.4.md`); the forms, a live run and the update of the
main n8n are in `docs/test-report-2026-12-30-n8n-3.7.4-live.md`. Fix the version of the image, never
`latest`, and run both suites on a new version before the server gets it.

- **There is no way back.** n8n 3 changes its database when it first starts, and 2.x cannot read it afterwards. Before the update, stop n8n and
  copy its whole data folder (the database and `config` with the encryption key belong together).
- **Wait until n8n is ready, not only up.** `/healthz` answers while the database is still being changed; `/healthz/readiness` answers 200 only after
  that. An `n8n import:...` command before then can collide with the change and fail (`SQLITE_ERROR: duplicate column name`).
- **Runs that wait at a gate go on after the update**: the links in the emails already sent still work.
- **Code nodes** may work 60 seconds in n8n 3, not 300 (`N8N_RUNNERS_TASK_TIMEOUT`). The slowest one here took 0.13 seconds in the tests.
- n8n 3 names `WEBHOOK_URL` as outdated and wants `N8N_WEBHOOK_URL`. The old name still works in 3.7.4.

## A real run

A live run uses the real Claude (it costs money) and the client's real GitHub repositories. The first one, step by
step:

1. **Start everything**, from the repository folder: `docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --build`
   (server: without the local file). It starts the runner, the Gate 2 sandbox (`odoo-check`), the test database
   (`odoo-test-db`) and the egress proxy.
2. **Self-test**: `docker exec code-automation-runner-1 python3 /runner/app.py selftest`. Every part must say
   `"ok": true`: `claude` (a tiny real call, under USD 0.01), `github` (the app and where it is installed), `egress`
   (a site off the allowlist is refused), `test_db`, `gate2_sandbox` (one sandbox per Odoo version), `odoo_versions`,
   `secret_scan` (without it nothing is pushed).
3. **The client**: registered in `ca_clients` (the Add a client form checks it), the GitHub App installed on its
   code repository and its memory repository, the client's Odoo version (`20.0` or `16.0`) and edition. For the first
   run use `test-client` (`test-client-addons`, `memory-test-client`), not a real client.
4. **The cost limit**: `max_run_cost_usd` in `ca_settings` (USD 350). Each stage also has its own cap (runner
   README, Stages). When the run reaches the limit, the next stage waits for a Cost limit decision.
5. **Gate 3 from GitHub** (pick one):
   - **No tunnel (simplest):** nothing to set up. The missed-delivery check asks GitHub every 10 minutes, so a merge
     or a change request on the pull request decides Gate 3 within about 10 to 20 minutes.
   - **Webhook (instant):** GitHub needs a public https address. On the laptop, a temporary Cloudflare tunnel:
     `winget install --id Cloudflare.cloudflared`, then `cloudflared tunnel --url http://localhost:5679` (it prints
     `https://<random>.trycloudflare.com`), then
     `python scripts/github_app_setup.py webhook --url https://<random>.trycloudflare.com/webhook/ca/github`.
     On GitHub, the app's settings: General, tick **Active** under Webhook; Permissions & events, subscribe to
     **Pull request** and **Pull request review**. The app's Advanced tab lists every delivery and its answer.
     While the tunnel runs, the whole n8n is reachable on that address (its sign-in page and every webhook,
     each with its own credential); stop it (Ctrl+C) after the test. The address changes at every start, so set the
     webhook again each time. On the server, use its own https address instead.
6. **Start the run**: the intake form (`/form/ca-new-run`; all-in-one: `/form/ca-all-new-run`), Run mode
   **Live: the real agent (costs money)**, client `test-client`, a short functional spec (Word, PDF or Markdown).
7. **Follow it** in Mailpit (http://localhost:8025): the run started, questions (if the agent has any), Gate 1 with
   the technical spec draft, then the pull request on GitHub after Gate 2 and the AI review. Review it on GitHub:
   **Request changes** (with comments on lines) sends it back to the build; **Merge** goes on to the retro and Gate 5.
   The closing email has the run report with the real costs per stage.

What to watch: `docker compose logs -f runner odoo-check` (`agent_started`, `agent_finished` with the cost of each
stage, `check_finished`). The run's workspace is `/work/<run-id>/` in the runner (spec, repo, report with the
drafts and the Gate 2 logs). A stage that fails says why in the email and in `ca_runs.summary`; Retry sends it again.

## Deploy

```
python n8n/build_workflows.py          # after changing the script
python n8n/deploy.py --check           # what would change
python n8n/deploy.py                   # laptop
python n8n/deploy.py --target server --url https://<n8n address> --container <n8n container>
```

`deploy.py` needs an n8n API key in `secrets/n8n_api_key` (n8n: Settings > n8n API) and docker access to the n8n
container. A Member's key is enough when that user can edit the CA workflows. It is safe to run again: it only adds what is missing (tables, columns, settings values, credentials),
never drops or overwrites, and it refuses to replace CA – code run while a run waits in it (`--force` overrides).
Credentials keep fixed IDs; their values come from `secrets/` and are never printed. The three original credentials
(`Code runner`, `Gate mail`, `Gate decision`) are created by hand once per instance, so the server has its own IDs for
them (`SERVER_CREDENTIAL_IDS` in `build_workflows.py`; change it there if one is ever created again). `deploy.py` creates
the others: `CA API` and `CA admin API` (random values in `secrets/ca_api_token` and `secrets/ca_admin_token`) and
`n8n API` (the key in `secrets/n8n_api_key`; CA – clients uses it to update the intake form's client list. On the
server, create a separate n8n API key for it).

n8n runs an error workflow only when it is published; `deploy.py` publishes all six.

Before anything is imported, `deploy.py` (also with `--check`) parses every `{{ }}` expression and every Code node of
the workflows it is about to deploy (`n8n/check_expressions.js`, run with the n8n container's Node.js). A broken one
stops the deploy with the workflow, node and error: it would otherwise fail only when its path first runs, in the
middle of a run.

## Testing

```
python n8n/tests/run_tests.py                       # all scenarios, about 20 minutes
python n8n/tests/run_tests.py happy github           # some of them
```

Each scenario starts a real run through the Intake API, reads the real emails in Mailpit, opens and submits the real
decision pages, sends GitHub webhook deliveries signed with the app's webhook secret (as GitHub does) and checks the
record through the n8n API. `python n8n/tests/run_tests_extra.py` (about 40 minutes) covers the rarer paths: a merge that is not
verified, by all three ways it is learned (record, log, Gate 4 page, admin email), and one that cannot be checked at that moment; who
gets which email, every expiry (the as-built spec is filed although nobody answered Gate 5), results the simulation cannot give (among them a retro without a spec, and a memory repository that refuses), size limits, a stage waiting in the runner's queue,
n8n waking a run too early (below), runs that two versions of the runner worked on, and stopped runs: n8n's Retry, a record from before the version was kept, a stage that had just ended, a runner that does not answer, a mail server that is away, the daily email about lost runs and a refused API key. Run one suite at a time. The runner has its own tests (runner README, Tests).

- **The tests wait for what they need, not for a time.** n8n saves a run's status first; the events, the link and the email follow, and last the execution
  goes to sleep. So a gate counts as open only when n8n waits there, and its link is the one with the run's current token: a gate that opens again sends a new
  one. A run counts as finished when its execution has ended (`wait_for`, `decision_link` and `wait_until` in `run_tests.py`). Use these three in a new
  scenario too, not a longer sleep.
- **Address:** `http://127.0.0.1:5679`, and `http://127.0.0.1:8025` for Mailpit. On Windows `localhost` costs about 2 seconds for each request, because it tries
  IPv6 first, where Docker does not listen. `N8N_URL` and `MAILPIT_URL` change them. With `localhost` the tests pass too: the first suite then took 54 minutes, not 18.
- **Measured on the laptop:** 18 and 36 minutes in the split layout, 23 and 39 in the all-in-one layout. Before, with `localhost`, each took about 50.
- Each suite first waits until the runner has no stage at work or in its queue, at most 20 minutes, and starts nothing if it stays busy.

The agent's Markdown (spec drafts, findings, release notes) is turned into HTML by one file, `n8n/markdown.js`, which
`build_workflows.py` puts into the nodes that need it: one parser, with one style for pages and emails and one for
Google Docs and Word. It escapes everything first, so HTML in a text is shown and never run. Its tests need only
Node.js; name Markdown files to check them too:

```
node n8n/tests/test_markdown.js [file.md ...]
```

| Scenario | Proves |
|---|---|
| `glossary` | A client without a glossary, with the untouched starter, with examples left in it, and with one that cannot be read: each is added; the email says which, and has the steps, the link and the starter when somebody has to write it; Gate 1 has one line on the first draft and none on the second |
| `form` | The generated forms: the categories of the contract, each explained; no base branch field, run mode on the laptop form only, "Project name"; the Add a client form (with its OCA field, offering Odoo 20.0 and 16.0) and the Change OCA repositories form need a login and ask for no secret; the deployed intake form lists exactly the active clients; the API's own base branch is used |
| `clients` | Admin token required; every bad field listed; an Odoo version the runner cannot build refused with the reason; duplicate name or repo refused; a repo the app cannot reach refused; a new client is saved, put on the intake form, confirmed by email, and starts runs from its own branch with its own profile; deactivated, it is off the form and refused (GitHub check simulated) |
| `category` | "Not sure": analyse suggests the category, Gate 1 shows why and preselects it, the submitter changes it, the build gets the confirmed one; a chosen category the agent agrees with is a fact, not a field; one it disputes is asked, the requester's preselected |
| `category_form`, `category_workflow`, `category_interface`, `category_conversion` | One category each, on every way in: chosen by the requester, suggested by the agent and confirmed, and chosen at Gate 1 instead of another one; Gate 1 offers every category, the Gate 1 email, the record, the events and the run report show this one, and the build is sent it |
| `module_name` | A module name written with capitals and spaces is tidied, shown in the *run started* email and at Gate 1, and sent to every stage; another one asked for with Request changes replaces it, and the page, the record, the report and the as-built spec have the new one; a module the client has is named as such; a name that is taken ends the run before it costs anything, without a retry; without a name no email, page or report speaks of one (the rules for a name: `intake_checks`) |
| `happy` | The release notes and what a deployment needs go to the memory with the as-built spec, and are one section of the report; Gate 1 lists each requirement without a criterion or only partly covered, with the reason, and the report has the table from requirement to test; Gate 3 says how many points of the playbook the code follows and lists the open ones, and the report has them all; every gate by its page, Gate 4 lists what a person must check and is released, a lesson kept with edited wording and one added by the submitter; record, events, memory decisions, closing email with the run report summary and the full report attached (every section), cost per stage in the record; the FS file reaches the runner byte for byte (SHA-256); the spec's field table and code block are real ones on the page, in the email and in the report |
| `questions_reject` | Questions loop; the answers reach analyse; Gate 1 Request changes needs a comment, reaches analyse as feedback (not a note), the next draft is v2 and the record names v1; closed at Gate 3 |
| `requirements` | A draft without a list of requirements (project name with `[no-list]`): Gate 1 and the report say nothing about it. A list with mistakes (`[wrong-list]`): Gate 1 names each one; rejected there, the report shows the planned table without tests and code. A review whose playbook checklist has gaps (`[review-gaps]`): Gate 3 and the report name each one |
| `gate1_reject` | Gate 1 Reject needs a comment; the run closes as `rejected: Gate 1` without building; the page and the email give the reason |
| `notes` | A note with Approve, Retry, Merged and Released reaches every later stage (build, the retried review, retro, remember), in order, and not the attempt before it; a lesson added at Gate 5 is saved when every proposed one is rejected |
| `build_loops` | Questions at build; Gate 3 changes requested; Gate 4 UAT failed with a defect count; all lessons rejected, and the as-built spec is filed all the same, once and with the last commit; the change requests of Gates 3 and 4 reach every later build and review, and the retro |
| `round_limit` | A fourth spec round fails the run with the reason |
| `gate2_fail` | Failing checks open the Gate 2 decision: email and page list them with the branch, cost and tries left; the admins get a copy without links; an answer without a decision is refused. Stop ends the run with the reason, the cost by stage and a run report showing the failed checks. Try again twice, then the run ends by itself; the tries are not rounds and every note reaches the build |
| `gate2_retry` | Try again: the build continues its session with the failed checks and the note, passes, and the run goes on to review; a later change request is a new round without the old failures |
| `secret_stop` | A build stopped by the secret scan (project name with `[secret]`): the Gate 2 email, the last email and the run report name file and line and say that nothing was pushed; no branch is shown |
| `retry` | A temporary review failure: Retry continues with a new attempt; Stop fails the run |
| `slow` | No result within the wait limit opens the retry gate; the late result of the first attempt is ignored |
| `live_preflight` | Live mode reaches the real runner stages: for a client whose repository the GitHub App cannot reach, analyse stops before Claude is called (nothing spent) and the run fails with the plain reason |
| `security` | API token required; every bad field reported; forged, other-gate and used links refused; a second answer right after the first refused; the resume URL alone cannot wake a run; bad answers re-shown; a level other than client or project refused |
| `github_missed` | Missed deliveries (the merge check of the extra scenario `merge_not_verified` covers unapproved merges): a gate opened moments ago and an open pull request are left alone; a change request found on GitHub (with its line comment) decides Gate 3, recorded as found by the check and logged as caught up; the merge is then found at once with Check GitHub now |
| `cost_limit` | The limit reached before review opens the Cost limit gate (review not sent); a limit at or below the amount spent, or none, is refused; Continue goes on with the new limit (logged, the comment reaches the agent); Stop ends as `failed: cost limit` with an email; reached when a person asks for another build after a failed Gate 2, Continue sends that build with what failed; past the limit after the retro, the lessons and the spec are still filed |
| `github` | The Gate 3 page offers no hand-made outcome, and a Merged posted to it anyway is refused while the pull request is open; GitHub's ping answered; unsigned, wrongly signed and malformed deliveries refused (401); events from other repos, other branches, unknown runs and approvals ignored and logged; changes requested (with the review's line comments, simulated) and merge wake the run; a late event is ignored |
| `stopped` | Stopped at Gate 3: closed by the check with nobody answering; one email, one copy, one report with cost, branch and pull request; no reminder; old links show "no longer waiting"; a run that waits is left alone |
| `stopped_answer` | The old link opened, and two answers with six checks at the same moment: still one email, one copy, one report |
| `stopped_not` | Runs whose execution was deleted stay open until an admin closes them, four at once included; a waiting run cannot be closed that way; the admin token is required |
| `stopped_stage` | Stopped while a stage works and while one waits in the queue: the runner ends them, not the stage of another run; a later stage is refused. Needs the runner to itself |
| `large_spec` | A 240 KB technical spec draft renders in the email and on the page |
| `reminders` | One reminder after `reminder_hours`, at most one a day, logged, link works |
| `priority` | With the runner busy, a high-priority stage that arrived later starts before a waiting low-priority one |
| `expiry` | An unanswered gate: the link says expired and the run closes as expired |
| `oca_client` | A client's OCA list: bad names and OCA on another Odoo version refused (400); a repository with no branch for the client's version refused with the reason (422) and nothing saved; names cleaned (`OCA/x`, GitHub address, duplicates); saved, in the confirmation email with each check; in every stage request and the run's record; Gate 1 lists it and asks nothing; Gate 3 and the run report list the OCA dependencies; Gate 1 (page and email), Gate 3 and the report warn about the licences; `set_oca` changes it (checked, emailed before and after), refuses an unported one, 404 for an unknown client, empties it, after which runs send no OCA list |
| `oca_versions` | The commits of a client's OCA repositories: a typed commit is saved; short, unknown and contradicting ones are refused with the reason (400, 422, 409) and nothing is saved; `set_oca` never moves one; `update_oca` moves one or all, with the log, the email and the answer naming old and new; a run keeps the commits it started with, in every stage, its record and its report, also when the client is updated meanwhile; a client without commits: its run uses the ones fixed at analyse, the weekly sync fixes the client once, logged and emailed, and never moves a commit that is there |
| `oca_gate1` | The agent proposes OCA repositories: Gate 1 shows them, with what adding one means for the module's licence (nothing for a module under AGPL-3, `[agpl]`), only the one found for the client's version can be added, Approve without the choice is refused; *Do not add* reaches build as a decision, leaves the client unchanged, is logged and emails no one; *Add to the client* saves it to the client (named after the run), emails the admins (before and after, who decided), reaches build and review, is logged and in the run report; the next run starts with it and is not asked again |
| `oca_sync` | The weekly OCA sync run now: one sync per Odoo version in use, with that version's clients' repositories, in one email with a section per version; a repository a client uses that cannot be synced is emailed to the admins with the reason; nothing to report sends nothing; the webhook needs its token |
| `odoo16` | An Odoo 16.0 Enterprise client: OCA checked on the 16.0 branch (unported refused with the 16.0 reason), the *Client added* email shows 16.0 and whether Enterprise is available to the checks, runs reach the runner as 16.0 Enterprise with the OCA list, Gate 1 shows the client's OCA and a proposal checked for 16.0, `set_oca` checks on 16.0 |
| `drive` | Drive on without a folder ID, and with Google refusing: the gate still goes out, says why there is no copy, logs it, no attachment; the closing email says the same for the run report and attaches it as a web page. With `CA_DRIVE_ROOT` set and the credential connected: the draft is saved, linked, attached as Word (v1, then v2) with its field table and code block, the folder is kept and the decision names the Drive revision |

Not covered by these tests (check by hand): the Drive success path until the Google credential is connected (then
run `drive` with `CA_DRIVE_ROOT`), real line comments from GitHub (the runner's code for them is unit-tested), GitHub itself (a real delivery to the webhook, and the runner's checks
against real repositories, once the GitHub App exists), a real SMTP server, the intake **form**'s file upload and the
Add a client and Change OCA repositories forms while signed in (submit them yourself in a browser; the APIs behind
them are covered), the OCA checks against GitHub itself (simulated here; the runner's tests and a real install cover
them), and
CA – error alert after a real crash.

## Stopping a run by hand

Stop it in n8n: Executions > the run's execution > **Stop**. Nothing else is needed, at a gate or while a stage works.
Nobody has to answer an old email first. Within 5 minutes CA – scheduler finds it and closes the run; opening or
answering an old gate link does the same at once.

| What | After the stop |
|---|---|
| The run | Status `stopped`. One email to the submitter with the run report, one link-free copy to the admins |
| Reminders | None: before each reminder n8n is asked whether the run still waits |
| Old gate links | "This run is no longer waiting for a decision" (HTTP 410); an answer changes nothing |
| A stage at work or in the queue | The runner ends it, with its Claude process and its Gate 2 check, and refuses every later stage of the run |
| Cost | Finished stages count in full. The cost of a call that was cut off is not known: the email says "at least USD x" and that the stopped stage is not included |
| Branch and pull request | Stay as they are, linked in the email. Close the pull request on GitHub if it is not needed |

**When a run is closed.** Only when n8n itself reports the execution as `canceled`. A run that is waiting, working or slow
is never closed, however long it takes. The email and the record say "stopped in n8n", not that a person did it, because
n8n does not tell: it reports `canceled` also for an execution that hit n8n's own time limit (`EXECUTIONS_TIMEOUT`, or the
workflow's *Timeout* setting; measured on 2.48.4) and for one that was at work while n8n shut down. The CA workflows set no time limit.
Look for `EXECUTIONS_TIMEOUT` on the server: it counts from the start of the run, days at the gates included.

**Do not use Retry on a stopped run; start a new one.** A Retry made before the check has closed the run goes on
in a new execution, and the run stays open. After the closing, the runner refuses its stages.

**The runner does not answer.** The run stays open and the check tries again every 5 minutes. After an hour it closes the run and
the email says that the stage could not be stopped.

**The mail server does not answer.** The run is closed; the next check sends the email. If n8n crashes between sending the
email and noting that it was sent, it can go out a second time.

### A run n8n lost

When the execution was deleted, or crashed without an error alert, n8n cannot confirm a stop, so the run is not closed by itself. Once a day, at
08:00, the admins get **one** email that lists all such runs, each with a link to the form **Close a lost run**
(`/form/ca-close-run`; n8n login of an admin, company email). The form asks n8n once more. It closes only a run whose execution is
really gone, never one that waits or works. The closing is the same: one email, one copy, one report, status `closed by an admin`.

If n8n does not answer or refuses the API key, the daily email says that and what to do, instead of listing every run.

For scripts: `POST /webhook/ca/admin/close-run` with `X-CA-Admin-Token` and `{"run_id": "...", "closed_by": "..."}`
(without `closed_by`: the check of one run, now). The answer has `state`: `closed`, `open`, `lost`, `stopping`,
`unknown`, `not found` or `other layout`.

## Changing a workflow

Change `build_workflows.py`, run it, deploy, run the tests, commit the script and the JSON together. An experiment in
the n8n editor is fine, but port it back: the next deploy overwrites it. The JSON holds credential names and IDs,
never secret values.
