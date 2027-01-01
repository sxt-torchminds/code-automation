# runner

The Docker service that runs Claude Code for each stage of a run.
n8n calls it over HTTP inside Docker (`http://runner:8000`); no port is published outside Docker.

| File | Purpose |
|---|---|
| `Dockerfile` | Builds the image: Odoo 20 base, the Odoo 16 source (read-only, at `/opt/odoo/16.0/odoo`, from the pinned `odoo:16.0` image), Claude Code, git, GitHub CLI, pandoc, coverage, the lint tools, the secret scanner, plus the contract files, the stage prompts, `playbooks/` and `adapters/` |
| `Dockerfile.gate2-16` | The Odoo 16.0 Gate 2 sandbox (service `odoo-check-16`): the pinned official `odoo:16.0` image with coverage, OCA's lint tools for 16.0 and the same check scripts |
| `app.py` | Small web service, Python standard library only (endpoints below) |
| `stages.py` | The real stages: analyse, build, review, retro (Claude Code, headless) and remember |
| `deployment.py` | What a person needs to bring a merged change to production, and what is filed below the as-built spec (below, Deployment) |
| `checklist.py` | The playbook checklist: every point a design has to settle has an answer, and the review says where the code follows it (below, The playbook checklist) |
| `traceability.py` | The table from the customer's requirements to criteria, tests and code (below, From requirement to test) |
| `prompts/` | Built-in instructions for each stage, used where `playbooks/<category>/` has none ([prompts/README.md](prompts/README.md)) |
| `check_server.py` | The Gate 2 sandboxes (services `odoo-check` for 20.0, `odoo-check-16` for 16.0): run `adapters/odoo/check.py` on a copy of the files, away from every secret and every run's workspace |
| `code_version.py` | Which code is in the image: the Git commit, and whether the files differ from it (below, Which code ran). The image build runs it |
| `agent_checks.py` | How often the agent ran the full Gate 2 checks in a build, as the sandbox counted it (below) |
| `git_guard.py` | The image's `git` command: refuses the options that would let the agent's read-only Git commands write a file or read outside the repository, then starts the real Git |
| `secret_scan.py`, `secret-scan.toml` | The secret scan before anything goes to GitHub, and its rules (below) |
| `refs_sync.py` | The shared library (service `oca-sync`): clones and updates OCA repositories per Odoo version, keeps a copy of every fixed commit, and Odoo Enterprise when a token is given, into the `refs` volume |
| `simulate.py` | Sample results for test runs (request field `simulate`): no AI, no repository, no cost |

## Endpoints

| Call | Token | What it does |
|---|---|---|
| `GET /health` | no | `{"ok": true, "version": "dev", "runner_version": "dev (65c3f31eecac)", "jobs": {"running": n, "queued": n}}`; used by the Docker healthcheck |
| `POST /selftest` | yes | Checks Claude, the GitHub App (accepted by GitHub, where it is installed), the egress allowlist, each version's Gate 2 sandbox (`gate2_sandbox`: healthy and isolated) and Odoo source (`odoo_versions`), the test database, the stage settings, the secret scanner (`secret_scan`: it must find a made-up token), and the library per version (`oca_refs`, with Enterprise: held, not configured, or its problem) |
| `POST /stage` | yes | Starts a stage job (`contract/request.schema.json`). Answers `202` at once |
| `GET /jobs/<request_id>` | yes | State and result of one job, for troubleshooting |
| `POST /runs/<run_id>/stop` | yes | Stops a run for good: its queued stages never start, its running stage ends with everything it started (Claude, git, the Gate 2 check), and every later stage is refused (`409`). Waits up to 30 s for the stage to end. `200 {run_id, stopped_at, working, jobs}`: which stages were at work, and per job state, cost (`cost_complete: false` when the cost of a cut-off call is unknown), branch and pull request. Safe to repeat. `400` bad ID; `500` the stop could not be saved. Used by CA – scheduler |
| `POST /clients/check` | yes | `{code_repo, memory_repo, default_branch, oca_repos?, version?, edition?}`: can the app reach both repos with the permissions runs need, is the branch there, does each OCA repository exist with a branch for the client's version (default `20.0`), and any commit named with it on that branch? For an Enterprise client also `enterprise: {present, commit, problem}` (information, never a refusal). `glossary: {state, examples, url, problem, path, starter?}`: does the memory repo have a glossary (information too; below, The client's glossary)? `200 {ok, problems, …, oca_repos}`; `503` when the app is not set up. Used by CA – clients |
| `POST /refs/check` | yes | `{repos, version?, simulate?}`: does each OCA repository exist on GitHub with a branch for that Odoo version (default `20.0`; `400` for one the runner does not support), and is the commit named with it (`partner-contact@<commit>`) on that branch? Each answer has `commit` (the one named, or the current one) and `latest`. `200 {ok, problems, repos}`. Used by CA – clients (Change OCA repositories) |
| `POST /refs/sync` | yes | `{repos, version?, all?, wait?, prune?, enterprise?, simulate?}`: that version's OCA library (default `20.0`) fetches or updates these repositories, makes a copy of each commit named with one (`partner-contact@<commit>`, several per repository allowed), and with `enterprise: true` that version's Odoo Enterprise (`all`: and every one it holds; `prune`: the list is complete, forget problems of others and remove the fixed copies nobody uses). `wait: false` answers `202` at once. `200` the report `{synced: {repo: {commit, changed, modules}}, problems: {repo: reason}, python_packages}`; `503` when the library service cannot be reached. Used by CA – clients, CA – code run (Gate 1) and CA – scheduler (weekly) |
| `POST /refs/status` | yes | `{repos?, version?}`: what that version's library holds, and its Enterprise copy (commit and module count per repository, what is missing, Python packages not installed) |
| `POST /github/verify` | yes | `{signature, body_base64}`: was this webhook delivery signed with the app's webhook secret? `200 {valid}`. Used by CA – GitHub events |
| `POST /github/pr-status` | yes | `{repo, pull_number, branch, since, commit?, base?, simulate?}`: the pull request now (open, merged, closed; who) and the latest change request submitted after `since` with its line comments; for a merged one also `merge_check: {ok, problems, approved_by, commit, expected}`: approved in a review by a person, on the commit that was merged, which is `commit` (the last one Gate 2 checked), into `base`, with no change request left open. Refused (`409`) when the pull request is not on the run branch. Used by CA – GitHub events (every merge, and the missed-event check) and CA – decision (Check GitHub now) |
| `POST /github/review-comments` | yes | `{repo, pull_number, review_id, simulate?}`: the review's comments on lines of code (`pull_requests: read`, at most 50). `200 {simulated, comments:[{path, line, user, body}]}`; `422` app not installed; `503` not set up; `502` GitHub error. Used by CA – GitHub events |

Token = header `X-Runner-Token` with the value of `secrets/runner_token`.

The body may be up to 40 MB (specification documents travel base64 in `analyse` requests, at most 10 MB each).
Answers of `POST /stage`: `202` accepted (also for a repeated `request_id`, with `"duplicate": true`, and no second job),
`400` the request breaks the contract (the reasons are listed), `401` wrong token, `409` the run was stopped, `501` unknown stage,
`503` queue full or runner stopping (try again later).

## A stage job, start to end

1. n8n sends the request with its resume URL. The runner checks it against the contract, stores any documents in
   `/work/<run_id>/spec/<kind>-<name>` (the request then keeps only their name, size and SHA-256), saves the request to
   `/work/jobs/<request_id>.json` and answers `202`.
2. A worker runs the stage. `MAX_PARALLEL_JOBS` (in `docker-compose.yml`) run at the same time; the rest queue.
   A free worker takes the waiting stage with the highest `priority` (high, normal, low), the oldest first among
   equals. A stage that has waited `PRIORITY_AGING_MINUTES` (default 60) moves up one level, so low-priority work
   is never stuck behind a stream of high-priority work. A running stage is never interrupted.
3. The result (`contract/result.schema.json`) is posted to the resume URL with `X-Runner-Token`.
   The n8n Wait node checks that token, so nothing else can wake the workflow.

The resume URL starts with n8n's public address (`N8N_PUBLIC_URL`). The runner swaps that part for
`N8N_INTERNAL_URL` (`http://n8n:5678`) and refuses any resume URL that does not start with `N8N_PUBLIC_URL`,
so a request can never make the runner call another host. (n8n signs only the path of a resume URL,
not the host, so the swap keeps the signature valid.)

## GitHub App

The runner is the only part that holds the GitHub App's key and webhook secret (`secrets/github-app/`, mounted
read-only at `/run/github-app`; written by `scripts/github_app_setup.py`). For GitHub it signs a short-lived JSON
Web Token with the key (RS256, 9 minutes), finds the app installation that covers a repository, and asks for an
installation token limited to that repository and to the permissions needed (code repo: contents and pull requests
write; memory repo: contents write). Tokens last an hour, are kept in memory only and reused until 5 minutes before
they expire. A stage can take longer than that, so no stage keeps a token: it asks for a valid one right before each
clone, fetch, push and call to GitHub, and before each further try of a git command (`Token` in `stages.py`). The app
reaches only repositories it is installed on. Without the app files the runner still serves simulations; the GitHub
checks answer "not set up". Its unit tests use a pretend GitHub (Tests, below).

## Safety nets

| What goes wrong | What happens | n8n receives |
|---|---|---|
| A stage runs past its limit (`timeout_minutes`, or the default below) | The watchdog stops the stage's process and everything it started | `failed`, `error.code: timeout` |
| `docker restart` / `docker stop` / server reboot | Running stages are stopped and reported before the container exits (30 s grace) | `failed`, `interrupted` |
| Crash or power loss (no time to report) | Docker restarts the runner; at start-up it finds the unfinished job and reports it | `failed`, `interrupted` |
| Jobs still waiting in the queue during a restart | Started again after the restart | the normal result |
| n8n unreachable when the result is ready | Retried after 5 s, 15 s, 1 min and 5 min; at the next start-up if the runner restarted meanwhile | the result, late |
| The stage ends before n8n waits for it (n8n sends the stage first, then goes to sleep, and answers `409` "is running already" until then) | Retried like the line above. Safe: n8n takes a result only for the stage it waits for, and a gate refuses the runner | the result, some seconds late |
| n8n refuses the result (execution stopped or finished, or its wait limit passed) | Not retried; logged as `callback_gave_up`; the result stays readable at `GET /jobs/<id>` | nothing |
| The run is stopped in n8n | The stop is saved in `/work/jobs/stopped/<run_id>.json` before anything else, so it also counts after a restart. It is checked before every program a stage starts, every push, every call to GitHub and every new try. What was already on GitHub stays | nothing; the answer of `POST /runs/<run_id>/stop` |
| The connection to GitHub is lost during a stage, or GitHub answers with a server error (5xx) | The call, or the git command, is tried again after 2, 10 and 30 seconds (`GITHUB_RETRY_DELAYS`; git also gives up on a connection that is silent for 2 minutes). A refusal (no permission, no such branch) is never tried again, and a pull request is never opened twice | nothing, when a further try works; else `failed`, `retryable: true`, with the agent's cost if it had finished |
| The same request is sent twice (n8n retry) | Only one job runs | one result |

`retryable: true` in the error means sending the stage again (with a new `request_id`) may succeed.

Default time limits (minutes): ping 5, analyse 60, build 240, review 90, retro 30, remember 10 (`STAGE_TIMEOUT_MINUTES` in
`app.py`). The agent stops 10 minutes earlier (build and review: 30), so the runner can finish its own work and checks. n8n waits 10 minutes longer than
the limit (`STAGE_WAIT_MINUTES` in `n8n/build_workflows.py`), for the call-back retries: change both together. Time in
the queue does not count.

Job files are deleted 30 days after delivery (see Workspace, Cleanup).

## Stages

| Stage | Does | Claude | Spending cap |
|---|---|---|---|
| `ping` | Connection test: a child process sleeps `input.delay_seconds` (0 to 3600), then answers `pong` | no | - |
| `analyse` | Reads the spec documents and the client's memory; asks questions, or writes the technical spec draft (`details.ts_draft`, module name, acceptance criteria, requirements, category) | reads only | USD 40 |
| `build` | Two steps in one agent session, on branch `run/<run-id>`. **Tests:** the agent writes only the tests; the runner proves that they fail without the change, commits and pushes them. **Code:** the agent writes the module and runs the Gate 2 checks itself until they pass (at most five full runs); then the runner runs them once more, commits and pushes. See Tests first | edits `repo/` only | USD 70 |
| `review` | A second agent (new session) reviews the change against the spec and fixes small things; the runner keeps the fixes only if Gate 2 still passes, then opens (or updates) the pull request with the checks, the review and the spec | edits `repo/` only | USD 45 |
| `retro` | After the merge: as-built spec, release notes, what a deployment needs (from the runner), at most five lessons for the client's memory | reads only | USD 35 |
| `remember` | Files the lessons kept or added at Gate 5 (`client/` or `projects/<project>/lessons.md`) and the run's as-built spec with its release notes in the memory repo, in one commit. See As-built specs | no | - |

The caps are Claude Code's `--max-budget-usd` per stage (`STAGE_BUDGET_ANALYSE`, `_BUILD`, `_REVIEW`, `_RETRO`); n8n's
cost limit (`max_run_cost_usd`, USD 350) covers the whole run. A stage that hits its cap fails with the cost kept, and
n8n counts it.

**Cost of a stage.** A stage that continues an earlier Claude Code session gets the session's running total back
(`total_cost_usd`). The runner keeps the last total per session in the workspace's `run.json` (`session_costs`) and
reports only the difference, so a run's cost is the sum of its stage results. The cap needs no such correction: Claude
Code counts only the new call toward `--max-budget-usd`. `agent_finished` logs both figures (`cost_usd`,
`session_cost_usd`).

**Model and effort per stage.** Thinking and checking need the strongest model, and so does the code: a weaker
build costs more rounds of Gate 2 fixes and review findings than it saves.

| Stage | Model | Effort | Setting to change it |
|---|---|---|---|
| `analyse` | `claude-opus-5-5` | high | `STAGE_MODEL_ANALYSE`, `STAGE_EFFORT_ANALYSE` |
| `build` | `claude-opus-5-5` | high | `STAGE_MODEL_BUILD`, `STAGE_EFFORT_BUILD` |
| `review` | `claude-opus-5-5` | high | `STAGE_MODEL_REVIEW`, `STAGE_EFFORT_REVIEW` |
| `retro` | `claude-sonnet-5-5` | medium | `STAGE_MODEL_RETRO`, `STAGE_EFFORT_RETRO` |

Set them in `.env` (compose passes them on); effort is `low`, `medium`, `high`, `xhigh` or `max`. `CLAUDE_MODEL`, when
set, replaces the default model of every stage without a `STAGE_MODEL_` of its own. Models are pinned ids, so a new
Claude model is a deliberate change, tested before it reaches a client; an alias (`opus`) follows the latest instead.
The self-test lists each stage's settings (`agent_settings`), each result carries the model and effort the stage
ran with (`agent`), and the run report shows them per stage.

**As-built specs.** The client's memory repository keeps the as-built spec of every run that reaches the end, also when no lesson is kept:

- `projects/<project>/specs/<run-id>.md`: the spec as the retro wrote it, under a short header (run, date, project, client, module and its
  version, Odoo version and edition, category, pull request, commit). Below it: the release notes, and what a deployment needs. A value that is
  not known, or a part that is missing, says `not recorded`.
- `projects/specs.md`: one line per spec, newest first, made again from the headers each time. When a later run changed the same module,
  the older line names that run and says that the later one counts. Text people write above the marked line stays.
- **What a run reads:** `CLAUDE.md` names the list and tells the agent to search it for its module and open only the specs it needs. The specs are
  records, not instructions. They are part of the memory clone, but nothing puts them in front of the agent.
- **Secrets:** the scan takes them out of the spec, its header, the release notes and the deployment part first, as for the lessons.
- **Two pushes at once:** when another run or a person pushed in between, the runner starts again from their state (at most 6 times, then a retry is
  offered). A push GitHub refuses for another reason fails the stage with that reason. The run report holds the lessons and the spec in every case.
- **Sent twice:** a retry files no lesson twice, and the same run's spec replaces its earlier one. Specs filed before 2026-12-26 have no release notes and stay as they are.

**Deployment** (`deployment.py`). After the merge a person installs the change in production. The retro stage tells them what that takes, in the run
report ("Deployment and release notes", near the top) and below the as-built spec:

- **Read by the runner,** not told by the agent: the module in the base branch now, compared with the commit the run's first build started from. After a failed
  UAT that is still the state before the first merge, so nothing of the first round is missing.
- **What it says:** the module and its version; install or upgrade, with the version before and new migration scripts; new Python packages and programs
  (`external_dependencies`); new user groups, because somebody has to give them to people; the OCA modules to install first, with their commits and Python
  packages, and Enterprise modules, as the last review found them.
- **The agent's release notes** add what the code cannot say: settings to make, data to enter.
- **Not known** is said, never guessed: a run whose first build was before the test-first proof does not say what was there before. A module that is not in the
  base branch gets no such text. A problem while reading it is logged (`deployment_not_known`) and never fails the stage.
- **Not covered:** the version production really has, groups made by Python code, access that existing groups gain (the as-built spec
  has that), and the deployment itself.

**The run's workspace**, `/work/<run-id>/`, carries the run across gates (days apart):

| Path | What |
|---|---|
| `spec/` | The spec documents (saved at analyse), with a Markdown copy of each Word file (pandoc) and its pictures (`<document>.images/`, linked in the copy). The agent opens PNG, JPEG, GIF and WebP; other formats (EMF, WMF drawings) are named to it as not readable, so it asks when one matters. CLAUDE.md lists them |
| `repo/` | The client's code repository: cloned at analyse, fetched again at every stage |
| `memory/` | The client's memory repository (read-only for the agent) |
| `report/` | `ts_draft_v<n>.md` per draft, `ts_approved.md` (the last draft, fixed when the first build starts), `ts_asbuilt.md`, Gate 2 logs |
| `rules/` | The conventions for this run, rewritten before every stage: `common.md`, `domain.md`, `oca.md` (from `adapters/odoo/rules/`) and the category's guide (from `playbooks/<category>/guide.md`; every category's while it is still open). Read-only for the agent |
| `CLAUDE.md` | The run's facts for the agent, rewritten before every stage: client, versions, paths, the Gate 2 command, the rules of the client's Odoo version and edition |
| `run.json` | What the runner keeps between stages: module name, agent sessions, build and review counts, the test-first proof (`test_first`) |

**Cleanup.** At start-up and then once a day the runner deletes what is older than 30 days (`JOB_RETENTION_DAYS`): the
workspace of a run whose last stage is that long ago, the agent's sessions of that run (they quote the same code and
documents), and delivered jobs. A run with a stage waiting, running or not yet delivered is never touched. Keep the
number of days well above n8n's `gate_expiry_hours` (14 days): a run can wait that long at a gate, and its next stage
needs the workspace. Log events: `workspace_deleted`, `sessions_deleted`, `cleanup_failed` (tried again a day later).

**Sessions.** Answers to questions and Gate 1 change requests continue the analyse session; the first build continues
analyse's session (it knows the spec); a retry, another try after a failed Gate 2, a Gate 3 change request or a failed UAT continues the build's own
session. Review and retro start fresh. Sessions live in the `claude_data` volume.

**The run branch after a merge.** When UAT fails, the pull request is merged already. The build then starts the run
branch again from the base branch as it is now, tells the agent so, and the review opens a new pull request that holds
only the repair. Without this, the repair of a squash-merged change could never be merged (a conflict in every file).
The runner takes a branch as merged when the base branch holds its last commit, or when GitHub says that a pull request
that ended at exactly this commit was merged into it. Only then is the branch on GitHub replaced
(`--force-with-lease`, for that one commit); its commits stay visible in the merged pull request. A branch with a later
commit is never replaced.

**Change requests after Gate 1.** The review and the retro get the change requests of Gate 3 and Gate 4 too, with the
rule that they count like the spec: the review checks that they are met and never undoes one, and the retro never
calls one unrequested. `review` also returns `checks`, of the final commit with the reviewer's fixes.

**What the agent may do** (`--permission-mode dontAsk`: anything not listed is refused, nobody is asked):

| Allowed | Refused |
|---|---|
| Read, Glob and Grep inside the workspace and the Odoo source | Every other path: `/run/secrets`, the GitHub App key, the job store, other runs' workspaces, `/tmp`, `/etc`, home |
| Edit and Write inside `repo/` (not `repo/.git`); in the tests step only the module's `tests/`, `__manifest__.py` and `__init__.py` | Writing anywhere else |
| `git -C repo status / diff / log / show` (also with the repository's full path), and the Gate 2 checks; one command per call | Every other command (no commit, push, curl, python), web fetch and search, sub-agents |

Checked against the real Claude Code: reads and searches outside the workspace, writes outside `repo/`, and other
commands were all refused. **The agent never gets a GitHub token**: the runner clones, commits, pushes and opens the
pull request with an installation token that is valid at that moment. It reaches git through the environment, never a URL
or a file.

**Git and the agent's files.** Git can be told to start programs, by its settings and by hooks, so the runner never trusts
what it finds in a clone the agent worked in: it writes the clone's settings anew before it uses it (`clean_git_settings`),
reads no settings of the machine or a home folder, and runs with hooks and file watchers off. The memory repository is
cloned afresh for every stage. The agent's own `git` goes through `git_guard.py`: `--output`, `--no-index`, files outside
the repository and similar are refused, since Claude Code allows a command by its beginning only.

**Gate 2** (`adapters/odoo/check.py`): manifest,
lint (what Odoo can read, and OCA's rules: below), conventions (the rules a script can judge that OCA's tools do not know:
[adapters/README.md](../adapters/README.md), "The conventions check"), install in a fresh database, the module's own
tests, coverage of the module's code of 80% or more, no file changed outside the module, no secret in the change (below), and a test for every AC-n of
the approved spec: a `test_…` function that names it in its name or docstring (AC-10 does not count for AC-1, nor does a
comment) and that ran (not skipped, and imported in `tests/__init__.py`). The runner adds one more check, `test_first` (below).

Installing a module runs code the agent wrote, so the checks run in the **Gate 2 sandbox** of the client's Odoo version
(service `odoo-check`, same image, for 20.0; `odoo-check-16`, the official 16.0 image, for 16.0). Each has no secret but
the test database's password, no internet, a read-only file system and **no access to any run's workspace**: `check.py`
sends it a copy of the client's repository (without `.git` and without links that lead out of it), the module as it is on
the base branch, the spec and the OCA list, and gets the results and the log back. A sandbox checks one build at a time. When the caller leaves (its run was stopped, or its time was up), a waiting check gives up its turn and a running
one ends within seconds, its test database included; another run's check is never touched. After every check, every process that is
left is ended and every folder it could write to is emptied, so nothing passes from one client's check to the next.
What changed outside the module, and whether it holds a secret, is judged with Git in the runner, never by the sandbox. The self-test fails when a
sandbox is not isolated like this. The agent and the runner call it through the same script (`ODOO_CHECK_URL`, or `ODOO_CHECK_URL_16` for a 16.0 client). Gate 2 reports which Odoo it ran on
(`details.odoo`); the runner refuses a result from the wrong version.

**Tests first** (`tests_step` and `judge_proof` in `stages.py`; `check.py --before <commit>`). A test written after the code can be
made to fit the code. So every acceptance criterion, and every change request of Gate 3 and 4 (numbered CR-1, CR-2 … in the
order they were made), needs a test that failed before its code was written.

1. The agent writes the tests. **The runner checks with Git** that only the module's `tests/`, `__manifest__.py` and
   `__init__.py` changed, whatever the agent was allowed to do. Any other file is put back, and the agent has to correct its work.
2. The runner installs the module *without the change* with the new tests, in the sandbox of the client's Odoo version: an empty
   module, or the client's current version of it. For a change request: the code as it was when the request was made.
3. When the proof holds, the tests are scanned for secrets, committed on their own ("tests first …") and pushed. Then the agent
   writes the code.

| A test without the change | Counts as |
|---|---|
| Fails on its own assert; on a model, field, method, view or record that does not exist; or on a message of Odoo to the user | Proof |
| Fails on an import, an unknown name, a wrong call or another mistake; is skipped; does not run; has no assert; was there before | No proof. An import or name that is wrong stops the judging of all tests |
| Passes already | No proof. The agent repairs it, or gives the reason (`explained`): the system does this today. The reviewer judges the reason. A change request that no test can check (a label, a comment) may be explained without a test |

- **The proof fails:** the agent gets one round to correct the tests. After that no code is written, and the build fails Gate 2 with the
  check `test_first`: a person decides (try again with a note, or stop). The tests stay in the workspace for the next try.
- **Every criterion is met already:** the submitter is asked once whether there is something to build.
- **Tests that change later,** by the build or the reviewer: when a proven test or code the tests share changed, the runner runs the
  tests without the change again. A proven test that is gone or did not run fails the check. Comments and layout do not count.
- **A build that is interrupted after the tests step** goes on with the code. The proof is kept in `run.json` just before the push;
  if the push did not happen, the next build does it. The tests step is not repeated and not paid twice.
- **No proof, no pass.** "Not recorded" is accepted only for a run with a build that passed Gate 2 before this check existed. The runner's
  own job files say so (30 days), and it is then kept in `run.json` (`built_before`). Change requests of such a run do need their tests.
- **Limits:** both steps share the stage's time limit and its spending cap. The result has the cost of both.
- **Where to see it:** the check `test_first` in the emails, gate pages and run report; the table "Tests written first" in the pull request
  (criterion, test, how it failed, whether it changed later); the logs `report/check-tests-<build>.log` and `check-…-first-<n>.log`.
- **What it does not prove:** that a test is a good one. The reviewer is told to judge that.

**The playbook checklist** (`checklist.py`). The agent answers every point that the playbook tells the design to settle, and nobody has to guess what it
left out.

1. **The points** are the list items under "Settle in the design" in `rules/domain.md` and the guide of the category. The runner numbers them in the
   run's copy: (report-3). While the category is open, the guide of the category the agent suggests counts.
2. **Analyse** returns one answer per number, with a draft and with questions: answered, asked, or not applicable, each with a note.
3. **The runner checks** that every number has an answer with a note. What is missing goes back to the agent once, together with the other mistakes of a
   draft.
4. **The runner writes the table** at the end of the draft. Gate 1 lists the points that do not apply or have no answer (`details.playbook`,
   `details.playbook_problems`). A point that stays open does not stop the run, as a person decides there.

- **A new draft without answers** never keeps the table of the draft before, when the agent copied it along. A checklist that the agent wrote into the draft
  itself stays.
- **What it does not prove:** that an answer is right or complete. The person at Gate 1 judges that.

**The same checklist in the review.** The reviewer answers every point again, now about the code, and every question under "Review" in the same two files, numbered
(report-review-1) for this stage only.

1. **Each answer** is followed, with one to three places in the module; needs no code, with the reason; or open, with what a person has to decide.
2. **The runner checks** that no point is missing and that a followed point names a place that exists: a file of the module, not a test. What is missing goes back to
   the reviewer once, in the same session and before the last Gate 2 checks, so that a repair is checked too.
3. **Gate 3** lists the points that are open or have no answer (`details.playbook`, `details.playbook_problems`). The pull request and the run report have every point.
   An open point does not stop the run, as a person decides there.

- **When the reviewer's fixes are not kept** (they broke Gate 2), the checklist says so, and code that is gone is taken out of it.
- **What it does not prove:** that the code at that place does what the point asks. The developer who reviews the pull request judges that.

**What a person must check.** The review also returns what the automatic checks cannot show (`details.person_checks`): an email in a real mailbox, a printed PDF, the
buttons as each role sees them, the other system, a trial with real files. Gate 4 lists it above the answer, so that it is tested before somebody records Released.

**From requirement to test** (`traceability.py`). Every change can be followed from a requirement of the customer's document to the criteria, tests and
code that answer it.

1. **Analyse** returns the list of requirements with the draft: the document's own IDs, otherwise FS-01, FS-02 … in reading order, and ADD-01 … for what
   comes from an answer, a change request or the client's memory. Each has its criteria, or the reason why it has none or is only partly covered.
2. **The runner checks the list both ways:** every criterion it names is in the draft, and every criterion of the draft belongs to a requirement. An
   ID is there once and is no AC-n or CR-n. Something wrong or missing goes back to the agent once, together with wrong standard tests.
3. **The runner writes the table** at the end of the draft, so Gate 1, the build, the Google Drive copy and the pull request have the same one. What is still wrong
   does not stop the run: Gate 1 says it in plain words, as a person decides there (`details.requirements`, `details.requirements_problems`).
4. **After the review** the runner completes it for the pull request and the run report (`details.traceability`). The tests come from the runner's own
   test-first proof. The code comes from the reviewer; a file that is not in the module, a test, or a name that is not in the file is left out.

- **The table never adds a criterion.** Gate 2 asks a test for every AC-n anywhere in the approved spec, so the table holds only numbers of the agent's
  own text, and a number in the customer's words is written without the dash (AC 12).
- **A new draft without a list** never keeps the table of the draft before, when the agent copied it along: a criterion that only the old table names would
  make Gate 2 ask for a test of it. A section that the agent wrote itself stays, as it can hold the draft's only criteria.
- **Without a table, as before:** a run without a specification document, and a run whose draft was written before there was one.
- **What it does not prove:** that the list has every requirement of the document, or that a criterion really answers it. The person at Gate 1 judges
  that. Change requests (CR-n) are in the table "Tests written first", not in this one. The report of a run that was stopped in n8n does not have the table.

**The module's name** (`name_taken`, `name_section` and `wrong_name` in `stages.py`). Without `module_name` in the request the agent chooses the name, as `prompts/analyse.md` says. With it:

- **Before Claude is called** the runner looks whether the name can work. Taken are the modules of standard Odoo, of Odoo Enterprise (also for a Community client, when its source is
  configured) and of the client's OCA repositories, the words of the Python language, and a folder in the client's repository that is no module. The stage then fails with the
  reason, costs nothing and is not offered for retry. A module the client's repository has is fine: the change is made in it.
- **The agent is told** to use exactly this name, before the rule for names in the client's memory, and to ask when the documents change another module of the client.
- **The runner checks the draft:** the field `module`, and that the text people approve names it too. A mistake goes back once, together with the other corrections. After that the
  stage fails, so a draft with another name never reaches Gate 1 unnoticed.
- **A person who names another module later** (an answer, a change request, a note) counts more. The draft then has to say who and where (`module_reason`), and Gate 1 shows it with the
  first name. The runner cannot judge whether that reason is true: the person at Gate 1 does. The new name must be free as well.
- **Later stages** use the module of the approved draft (`run.json`), as always. The rules for how a name is written are n8n's (`n8n/README.md`, Intake API) and the contract's.

**Which code ran, and how often the agent checked** (`code_version.py`, `agent_checks.py`). Two facts for the run record (`ca_runs`, `n8n/README.md`),
so that runs before and after a change of the framework can be compared.

- **`runner_version`** in every result: `FRAMEWORK_VERSION` and the code in the image, for example `v1.0.0 (65c3f31eecac)`. When the files differ from the
  commit it says `dev (65c3f31eecac + uncommitted changes 3fa21b9c)`; the second number is a fingerprint of the files, so two builds with it were made from
  the same files. The image build finds this out by itself, from the repository it is built in: nothing to set, and `FRAMEWORK_VERSION` and the image names
  stay as they are. What is not in the image (documentation of the runner, its tests, n8n) does not count. A folder without Git builds too: `commit not known`.
- **An interrupted stage** keeps the version that worked on it, also when a newer runner reports it. A stage an older runner had started is `not recorded`.
- **`details.agent_checks`** of a build: how often the agent ran the full checks itself. The sandbox counts, not the agent: its calls carry the
  stage's id. Not counted: quick checks (`--skip-install`), the check of the tests without the code (`--before`), and the runner's own final check. The runner
  reads the count every 3 seconds and keeps it in the job file, so an interrupted build still reports it. When the sandbox does not answer, it
  is `null`, never a number that may be wrong. This never stops a build.

**Upgrade and regression** (`adapters/odoo/regression.py`, `odoo_side.py`). A new installation does not show what a change does to a client who
has the module already. So three more checks run once the module installs and its own tests pass:

| Check | What it does | Fails when |
|---|---|---|
| `upgrade` | The base branch has the module: that version is installed, with the client's modules that depend on it. In one copy of the database test records are made, then both copies are upgraded to the new version, as production does. The module's tests run in the copy without test records | The upgrade fails; existing data is lost or does not fit (a required field without a value, a choice that is gone, a constraint Odoo had to leave out); a test passes on a new database and fails on an upgraded one |
| `dependents` | The tests of the client's modules that depend on this one, after the upgrade | A test fails or no longer runs that was fine before the change |
| `standard_tests` | The tests of standard Odoo that the approved spec names, with the change installed | One fails that passes without the change; one does not exist, was skipped or did not run |

- **A new module** has nothing to upgrade. The check says so and takes no time.
- **A check that could not run fails**, with the reason: main's version does not install, no test record could be made, a time limit.
- **A test that failed before the change too** is named, but not blamed on it. For this the failing tests run once more without the change.
- **The test records:** every stored field of the old version gets a value, every choice of a selection is used, and one record is there twice, as old data
  often has it. Where the module refuses made-up values, it brings its own records in `tests/upgrade_data.py` (`def prepare(env):`, run in the
  old version, not imported). A field without a value is named; if the change touched that field, the check fails.
- **Data that disappears** fails the check, unless the approved spec has it on the line `Data removed on purpose:` or a migration script of the new version
  names the field. The result shows both cases to the reviewer.
- **The spec** has two lines for this, written at analyse and approved at Gate 1: `Standard tests:` (`/module:TestClass` or
  `/module:TestClass.test_name`, at most ten) and `Data removed on purpose:` (`model.field`). A named test that does not exist goes back to the
  agent once, before Gate 1. The labels may be plain, bold or written as code. A line about standard tests that cannot be read goes back in the same way, and
  is never taken for "none". A spec from before this check has neither line: then no standard test is run.
- **Time.** Only for a module the client has already. Measured on the test clients' eight modules: 30 seconds to 2 minutes more for each full run of the
  checks, about half as long again on Odoo 20.0 and up to twice as long on 16.0. Limits: 20 minutes for
  `upgrade` and `dependents` together (`CHECK_UPGRADE_TIMEOUT`), 10 for the standard tests (`CHECK_STANDARD_TIMEOUT`).
- **Isolation** is as for the other checks: the same sandbox, throwaway databases that are dropped afterwards, no Git, no secret.
- **What it does not show:** how the client's real data behaves, or how long a large database takes. A new rule written in Python (`@api.constrains`) is not
  tried on old records, as Odoo itself does not either. Browser tests cannot run here. The upgrade starts from the version the run branch started from.
- The steps and the logs of all of them are in the check's log, each under its own title; `regression` in the output has every problem in full.

**Lint** (`adapters/odoo/lint/lint.py`). OCA's own tools with the rules OCA makes mandatory for the client's Odoo version
([oca-addons-repo-template](https://github.com/OCA/oca-addons-repo-template)): pylint-odoo, odoo-pre-commit-hooks for XML, CSV and
translations, and ruff for undefined or unused names, common mistakes and too complex functions.

| Result | What | Effect |
|---|---|---|
| Problem | A mandatory rule is broken, for example an SQL injection, an undefined name, a text that cannot be translated; or one of a few security rules added to OCA's (text run as code or as a shell command, unsafe loading, no certificate check) | The build fails Gate 2, with file, line and rule. The agent sees it while it builds and repairs it |
| Style suggestion | Line length, import order, newer syntax, XML and PO layout: what OCA's tools repair by themselves | Counted, never fails. Nothing here rewrites a file |
| Rule switched off by a comment | `# pylint: disable=<rule>`, `# noqa: <rule>`, `<!-- oca-hooks:disable=<rule> -->` | Allowed, and named in the check's result for the approver and in the pull request. A comment that switches off all rules, or a whole group, is a problem |

- **Only what the change adds counts.** A problem the module already had on the base branch is counted as older and left as it
  is, so an old client module can be extended without repairing it first.
- **Left out of OCA's list:** the rules about publishing at OCA (its name as author, its README, its categories and licence
  list; the manifest check judges the licence). For 16.0, two rules that OCA's 16.0 tools do not have are suggestions only.
- **No setting in a client's repository counts** (`.pylintrc`, `ruff.toml`, `.oca_hooks.cfg` …): one could switch rules off, or start a program.
- **A broken rule does not stop the install and the tests,** so one run shows everything there is to repair. Only what Odoo
  cannot read at all does.
- **When a tool is missing or fails,** the check fails. The self-test names the tools of each sandbox.
- It runs in the sandbox: a file of the module could be started while it is read.

*Lint tools.* `adapters/odoo/lint/requirements-<version>.in` names the tools at the versions OCA pins; the `.txt` next to it
adds every package they need with its checksum, and the images install exactly that. To renew one: change the `.in`, install it
in the sandbox image of that version, put the versions `pip freeze` shows into one list, run `pip-compile --generate-hashes
--strip-extras --allow-unsafe` on it with that image's Python, compare the rules in `lint.py` with OCA's template, rebuild both
images and run `test_lint.py`.

**Secret scan** (`secret_scan.py`). A secret that reached GitHub once stays in every clone's history, so it is stopped
before the push. The scanner is Betterleaks, the successor of gitleaks by the same author, pinned by digest in the
`Dockerfile`; it has no internet here and never tries whether a credential works.

| What goes to GitHub | When a secret is found |
|---|---|
| The module's code: as the Gate 2 check `secrets`, which the agent sees and can repair, and again on exactly the files of the commit before every push | The push does not happen. The build fails Gate 2 and names file, line and rule; no branch or commit is reported. The files stay in the run's workspace, and the next build of the run goes on from them (unless the run branch on GitHub has moved since). Tests that were pushed before stay on GitHub. A reviewer's fix with a secret is dropped like one that breaks Gate 2 |
| The pull request's title and text (they quote the spec), commit messages, the lessons and the as-built spec for the memory repository | The value is replaced by `[removed by the secret scan]`; the rest is sent |

- **Stops a push:** a credential of a known kind anywhere; a password, key or token that looks real outside tests and
  demo data, including Odoo's own places (`res.users` passwords, `ir.config_parameter`, `set_param`); any of the
  runner's own secrets, compared exactly.
- **Only mentioned** in the check's result, for the code reviewer: such a password in tests or demo data, a weak one like
  `password = "admin"`, and a secret that the base branch already had in the changed files.
- **When the scan cannot run,** nothing is pushed. The value itself is never in a result, a log or an email.
- **It cannot be switched off from a client's repository:** settings files, ignore files and `gitleaks:allow` comments
  there are not read. To accept a value it stops wrongly, add a filter to `secret-scan.toml` and rebuild the runner.
- **Not covered:** pictures, lock files and well-known libraries such as jQuery (the scanner's own exceptions); what people
  push themselves (switch on GitHub's push protection where the plan offers it); emails and Google Drive documents.

**Versions and editions** (`stages.py` `ODOO_VERSIONS`). The client's `version` picks the Odoo source the agent reads
(`--add-dir`), the sandbox, the OCA library and the rules in `CLAUDE.md` (from `adapters/odoo/rules/<version>.md`; Odoo 16: `<tree>`, `attrs`/`states`,
`security/ir.model.access.csv`, `from odoo import _`; Odoo 20: `<list>`, `invisible="..."`, `security/ir.access.csv`,
`self.env._`). A version the runner does not have fails at analyse with the reason. For an Enterprise client, when the
Enterprise source is configured, the runner fetches that version's Enterprise into `/refs/enterprise-<version>/`,
gives the agent read access to it, and Gate 2 installs the Enterprise modules the build depends on; the pull request
lists them ("Odoo Enterprise dependencies", `details.enterprise_dependencies`). Without it the agent is told the checks
have Community only. A Community client never sees the Enterprise folder, and Gate 2 refuses a dependency on an
Enterprise module with a plain message.

**Odoo Enterprise source.** Private and licensed: `oca-sync` fetches it only with a read-only GitHub token in
`secrets/odoo-enterprise/token` (mounted into `oca-sync` only; sent as an HTTP header, never in a URL or log), from
`https://github.com/odoo/enterprise.git` or `ODOO_ENTERPRISE_GIT_URL` (a company mirror). The token's absence is not
an error: Enterprise clients are then checked with Community only. Each install uses its own database on
`odoo-test-db` (PostgreSQL 16), dropped afterwards.

**OCA** (`refs_sync.py`, service `oca-sync`). The shared library `/refs/oca-<version>/<repo>/` (16.0 and 20.0) is a
Docker volume that only `oca-sync` writes; the runner and the Gate 2 sandboxes mount it read-only. `oca-sync` clones
each repository with `--depth 1 --branch <version>` through the egress proxy and records in `manifest.json` its commit, its modules (name,
summary, licence, dependencies, installable) and the Python packages they need (`external_dependencies`: reported,
never installed; whether the image has them is known for 20.0 only, and the 16.0 install reports a missing one). A
repository with no branch for the version, or one that does not exist, is reported with the reason and
never stops the others; an update that fails keeps the copy already there. An update waits until no Gate 2 install
is reading the library (a file lock across containers). It syncs at runner start-up (everything it holds), when a
stage needs a repository it does not hold yet, and weekly from CA – scheduler. Only the runner can reach `oca-sync`
(network `refs-sync`); it holds no secret. `OCA_REFERENCE_REPOS` (`.env`) adds repositories every agent may look up by
module name, to propose at Gate 1; never a dependency unless the client runs them.

*Fixed commits.* That copy moves with every sync, so nothing is built on it. A client's list names each repository with the commit
the client runs (`partner-contact@<40 characters>`), and the library holds a copy of exactly that commit at
`/refs/oca-<version>/pinned/<repo>/<commit>/` (2 to 30 MB, without Git data; `<commit>.json` next to it lists its modules):

- **Every stage of a run uses the same commits.** What the agent reads, what `CLAUDE.md` lists, what Gate 2 installs, the pull
  request, the record and the report all name them. Two clients may run different commits of one repository at the same time.
- **A name without a commit** (a client or a run from before commits were fixed) is fixed at the run's first stage, at the
  commit the library has then. It is kept in the run's `run.json` (`oca_pins`) and reported by analyse (`details.oca.repos`).
- **Never another commit instead.** A copy that is missing is fetched before the stage starts. A commit that is wrong or that
  GitHub no longer serves stops the stage with the reason, before Claude is called. It must be on the repository's branch for the
  Odoo version: GitHub also hands out commits of other branches and of anyone's fork. The branch's history decides (about 1 MB, 2 seconds).
- **Clean-up.** The weekly sync removes the copies that no active client, no open run and no run with a workspace here uses. It
  never waits long: while a Gate 2 check reads the library, nothing is removed until the next week. A copy needed again is fetched again.
- **Not fixed to a commit:** Odoo itself and Odoo Enterprise (the image, or the latest commit of the branch).

For each stage the runner takes the client's OCA repositories from `client_profile.oca_repos` (none: everything is as
before), at their fixed commits, fetches any copy the library does not hold (one that cannot be fetched fails the stage with
the reason, before Claude is called), and then:

- gives the agent Read, Glob and Grep on exactly those folders (`--add-dir` per repository; never the whole library);
- lists them in `CLAUDE.md` with their commit and ported modules, with the rule "depend only on these";
- writes `oca.json` into the workspace, which Gate 2 reads: the agent cannot change it;
- after analyse, checks each repository the agent proposes (`details.oca.proposals`: fetched, the modules exist and
  are installable on the client's version) so Gate 1 can offer it; a proposal is only probed, so a wrong one leaves no trace;
- after build and review, reports every OCA module the change depends on with its commit (`details.oca_dependencies`)
  and lists them in the pull request ("OCA dependencies", with the licences: most OCA modules are AGPL-3).

**The client's glossary** (`glossary.py`). `client/glossary.md` in the client's memory repository says what the client's own words mean. A client works
without one, so nobody noticed when it was missing. The runner now says it, and people write it: the framework never creates or changes the file.

- **Where people see it:** in the "Client added" email (`POST /clients/check`), with the steps, a link and the starter to fill in; and at Gate 1 on the
  first draft of a run (`details.glossary` of analyse), in one line. Both say nothing more when the client has its own words.
- **States:** `there`, `missing` (no file), `empty` (only the starter, headings or empty rows), `unknown` (it could not be read, with the reason; never a
  refusal). `examples` names the starter's example words that are still in it.
- **The example rows never count as the client's words.** A row that is still word for word the starter's (`templates/memory/client/glossary.md`, in the
  image) is taken out of the run's copy of the memory, with the sentence that calls the two rows examples. When nothing else is in it, the agent sees no
  glossary. A changed row is the client's. The repository itself stays as it is.
- **The link** opens GitHub's page for a new file with the starter in it. GitHub does not document this, so the email also has the text and says what to do
  when the page opens empty.
- **Not judged:** whether the words are right or enough. Words kept as lessons ("Term: ...") work without a glossary, and do not count as one.

**The map of a client's system** (`adapters/odoo/system_map.py`). A client's production has more modules than its repository: standard Odoo, OCA and older
modules of its own that override the same methods. A map of them, made outside this framework for one release, can be put in `system-maps/<client>/`
([system-maps/README.md](../system-maps/README.md)). It is optional: a client without one gets exactly the `CLAUDE.md` and the tools it always got.

- **What the agent gets, in every stage:** nine lookups (`model`, `method`, `field`, `view`, `views`, `module`, `find`, `code`, `file`) and a section in
  `CLAUDE.md` that says how to use them. They answer the point "Other modules" of `rules/domain.md`.
- **Only its own client's.** The runner picks the map by the client's key, `client.txt` in it must name the same client, and its Odoo version must be the
  client's. The run's `system-map.json` names the map; the agent cannot choose another one, and never hears that there are others.
- **Only lookups.** The tool of a package can do more (show the first line of any file, write folders, open another map), so the agent cannot start it.
  The copy in the image is used, never the program in the package.
- **`code` and `file`** download from the public repositories the map names, at the release's commit, through the egress proxy and without any key or
  token. The copies stay in the `claude_data` volume, per client. The code of a private repository cannot be read; the answer says so.
- **A map that cannot be used** (damaged, another client's, another Odoo version) never stops a run. The agent is told, and says it in its summary; the
  self-test names it (`system_maps`), and the log has `system_map` for every stage of a client with a map.
- **A module name the map knows** is refused when a requester asks for it and the client's repository does not have it: it would replace that module.
- **Not covered:** Gate 2 does not install the modules of the map, so a clash with one that is neither in the repository nor in the client's OCA list only
  shows when a person tests. Nothing checks how old a map is, and Gate 1 has no field of its own for it.

**Licence warning** (`adapters/odoo/licences.py`). A module under LGPL-3 (what the rules give a new one) or a proprietary licence that depends on an
AGPL-3 module may have to be under AGPL-3 too. The framework finds this in the manifests and tells a person; it never decides, and nothing fails.

- **Where people see it:** at Gate 1, from the dependencies the draft names (and what adding a proposed OCA repository would mean), so before anything is
  built; in the pull request, at Gate 3 and in the run report, from the manifest Gate 2 read. The same sentence everywhere. Without a finding, nothing.
- **Which dependencies:** all of them, also through the client's own modules, OCA and Enterprise; the way is named. The nearest one counts. What was so
  before the change is said, at the end.
- **Which combinations** (the table and its sources are in the file):

  | Dependency | Named for a module under | Not named for |
  |---|---|---|
  | AGPL-3 | LGPL-3, GPL-2, OPL-1, OEEL-1, Other proprietary, Other OSI approved licence | AGPL-3, GPL-3, "or any later version" of GPL-2 and GPL-3 |
  | GPL-3 | the same | the same |
  | No licence, or one Odoo does not know | every licence: "states no licence" | |

- **Who decides the module's licence:** the person at Gate 1. The page shows the one the draft names (for a module that is there already: its manifest's).
  Request changes to name another. The agent is told not to choose one because of a dependency, and does not see the warning. When the build
  gives the module another licence than the approved one, that is named too.
- **Not judged:** standard Odoo, dependencies under GPL-2, whether the software is passed on to anybody (which decides a lot), and the client's
  other modules that depend on the changed one. At Gate 1 the runner looks up what the draft names; a dependency the draft forgot shows after the build.

Gate 2's **dependencies** check resolves every dependency of the module, all the way down, the way the install will:
standard Odoo, then the client's repository, then the client's OCA repositories. Anything else fails before installing,
with what to do, for example "partner_firstname is in OCA repository partner-contact, which is not one of this
client's OCA repositories (none). Do not depend on it: build what is needed inside x_module, or propose
partner-contact at Gate 1". A module marked not installable, or one needing a Python package the image lacks, fails
the same way. A module that only a later commit of a client's repository has fails too, and the message says so. For an Enterprise client without the Enterprise source, the message says the module may be an Odoo
Enterprise module, which the checks cannot install (they have Odoo Community only), and `CLAUDE.md` tells the agent so
before it designs anything: an Enterprise need becomes an open point at Gate 1. Only the OCA repositories the module needs go on the addons path; coverage and "no change outside the
module" still judge only the client's module. The self-test's `oca_refs` lists the synced repositories with their
commits, the fixed commits held (`fixed_commits`) and anything missing.

**Simulation.** A request with `"simulate": "done" | "needs_input" | "failed" | "slow"` gets a realistic sample result
of that kind after 2 seconds (`slow`: a `done` result after 135 seconds, to test n8n's wait limit), through the same
queue, job file and call-back as a real stage. It calls no AI, touches no repository and costs nothing. It echoes what
it received (documents with their checksums, answers, gate feedback, the continued session), so tests can prove that
n8n sent the right input. Every simulated result carries `details.simulated: true`, "(simulated)" in its summary, and
a sample `cost_usd`.

**Tests.** GitHub runs those that need no Odoo for every push (`README.md`, Automatic checks; by hand all at once: `scripts/ci.py runner`). Alone, and
the ones that need Odoo: all run inside the runner, on any host. Gate 2's rules, the copy a sandbox gets, the agent's Git and the
clone's settings (under a minute):

    docker cp runner/tests/test_gate2.py code-automation-runner-1:/tmp/test_gate2.py
    docker exec -e RUNNER_DIR=/runner code-automation-runner-1 python3 /tmp/test_gate2.py

The upgrade and regression checks: the rules (seconds), and real upgrades on real Odoo, broken in many ways (about 2 minutes each; `SERIES=16.0` for
Odoo 16.0; each test can run alone, by its name):

    docker cp runner/tests/test_regression.py code-automation-runner-1:/tmp/test_regression.py
    docker exec -e RUNNER_DIR=/runner code-automation-runner-1 python3 /tmp/test_regression.py

The GitHub App code, against a pretend GitHub (seconds):

    docker cp runner/tests/test_github_app.py code-automation-runner-1:/tmp/test_github_app.py
    docker exec -e RUNNER_DIR=/runner code-automation-runner-1 python3 /tmp/test_github_app.py

The client's glossary: the states, the example rows and the link, in a throwaway container (a second). How a run uses it is `Stages.test_9l`:

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_glossary.py

The licence warning: the table, the way through other modules, and what Gate 2 reports, in a throwaway container (seconds). How the stages use it is in
the stages' tests (`Stages.test_9j`, `9k`, `7`):

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_licences.py

The map of a client's system, with a small map made on the spot (seconds):

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_system_map.py

The conventions check, on small good and bad modules and on some of Odoo's own (under a minute):

    docker cp runner/tests/test_conventions.py code-automation-runner-1:/tmp/test_conventions.py
    docker exec -e RUNNER_DIR=/runner code-automation-runner-1 python3 /tmp/test_conventions.py

The cleanup of old client data, in a temporary folder (under a second):

    docker cp runner/tests/test_cleanup.py code-automation-runner-1:/tmp/test_cleanup.py
    docker exec -e RUNNER_DIR=/runner code-automation-runner-1 python3 /tmp/test_cleanup.py

Stopping a run, with real processes and the runner's own web service, in a throwaway container (under a minute). What a stop does between
the steps of a real stage and to a Gate 2 check is in the stages' tests (`StopRun`, `Sandbox.test_a_check_nobody_waits_for_is_ended`):

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_stop.py

The fixed commits of OCA repositories: the library, the clean-up and the runner's `/refs` endpoints, with local git repositories in place of
GitHub, in a throwaway container (seconds). What a run does with them is in the stages' tests (`Stages.test_7_oca_client`, `7a`, `7b`):

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_oca_pins.py

What `remember` writes to the client's memory repository (lessons, as-built specs, their list; two pushes at once, a refused push), with a local
git repository in place of GitHub, in a throwaway container (seconds). That the next run finds the spec is in the stages' tests (`Stages.test_2g`):

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_memory.py

What a deployment needs and what is filed below the as-built spec, in a throwaway container (a second). How the stages use it: `Stages.test_2h`, `3a`:

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_deployment.py

The playbook checklist, in a throwaway container (seconds). How the stages use it: `Stages.test_9p`, `9q`, `9s`:

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_checklist.py

The table from requirement to test, in a throwaway container (seconds). How the stages use it is in the stages' tests (`Stages.test_9h`, `9i`, `1`):

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_traceability.py

What the run record says (which code ran, the agent's checks), in a throwaway container (seconds):

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" -v "$PWD/runner/Dockerfile:/Dockerfile:ro" code-automation/runner:dev /t/test_run_record.py

The lint, with the real tools, once per Odoo version (under a minute each; no running stack needed):

    docker run --rm --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_lint.py
    docker run --rm --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/odoo-check-16:dev /t/test_lint.py

The secret scan, with the real scanner and secrets made up while it runs (seconds):

    docker cp runner/tests/test_secret_scan.py code-automation-runner-1:/tmp/test_secret_scan.py
    docker exec -e RUNNER_DIR=/runner code-automation-runner-1 python3 /tmp/test_secret_scan.py

The stages (a scripted stand-in for Claude, local git remotes, a fake OCA library and a stand-in Odoo Enterprise made of local
git repositories, never the real ones; the Gate 2 checks are real, in the sandbox of each version: an Odoo 16.0 client
is installed and tested on real Odoo 16; the sandboxes are probed from inside, by a module's own tests; lost connections
are played by a stand-in for git; one to two hours when run one after another (estimated), as each sandbox checks one build at a time. Each test can also run alone, by its
name, for example `TestFirst.test_i_change_requests`; with several sandbox pairs they can run side by side):

    docker cp runner/tests/test_stages.py code-automation-runner-1:/tmp/test_stages.py
    docker exec -e RUNNER_DIR=/runner code-automation-runner-1 python3 /tmp/test_stages.py

## Logs

One JSON line per event: `docker compose logs runner`. Events: `started`, `job_accepted`, `job_started`,
`job_finished`, `callback_sent`, `callback_retry`, `callback_gave_up`, `job_interrupted`, `job_requeued`,
`stopping`, `stopped`, `selftest`, `client_checked`, `github_retry` (a lost connection, tried again), `agent_started`,
`agent_finished` (cost, turns), `tests_proven` and `tests_not_proven` (the tests step of a build),
`run_stopped`, `job_stopped`, `stage_refused` (a stage of a stopped run), `stop_not_saved`, `stop_file_unreadable`,
`workspace_deleted`, `secret_found` (where; nothing was pushed), `secret_removed` (from a text). Secret values are never logged. The sandbox logs `check_started`, `check_finished`,
`check_refused`, and for a caller that left `check_dropped` (it was waiting), `check_ended` (it was running) and `database_dropped`: `docker compose logs odoo-check`.
