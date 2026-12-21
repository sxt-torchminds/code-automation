# runner

The Docker service that runs Claude Code for each stage of a run.
n8n calls it over HTTP inside Docker (`http://runner:8000`); no port is published outside Docker.

| File | Purpose |
|---|---|
| `Dockerfile` | Builds the image: Odoo 20 base, Claude Code, git, GitHub CLI, pandoc, pre-commit, coverage, plus the contract files, the stage prompts, `playbooks/` and `adapters/` |
| `app.py` | Small web service, Python standard library only (endpoints below) |
| `stages.py` | The real stages: analyse, build, review, retro (Claude Code, headless) and remember |
| `prompts/` | Built-in instructions for each stage, used where `playbooks/<category>/` has none ([prompts/README.md](prompts/README.md)) |
| `check_server.py` | The Gate 2 sandbox (service `odoo-check`): runs `adapters/odoo/check.py` away from every secret |
| `simulate.py` | Sample results for test runs (request field `simulate`): no AI, no repository, no cost |

## Endpoints

| Call | Token | What it does |
|---|---|---|
| `GET /health` | no | `{"ok": true, "jobs": {"running": n, "queued": n}}`; used by the Docker healthcheck |
| `POST /selftest` | yes | Checks Claude, the GitHub App (accepted by GitHub, where it is installed) and the egress allowlist |
| `POST /stage` | yes | Starts a stage job (`contract/request.schema.json`). Answers `202` at once |
| `GET /jobs/<request_id>` | yes | State and result of one job, for troubleshooting |
| `POST /clients/check` | yes | `{code_repo, memory_repo, default_branch}`: can the app reach both repos with the permissions runs need, is the branch there? `200 {ok, problems, …}`; `503` when the app is not set up. Used by CA – clients |
| `POST /github/verify` | yes | `{signature, body_base64}`: was this webhook delivery signed with the app's webhook secret? `200 {valid}`. Used by CA – GitHub events |
| `POST /github/pr-status` | yes | `{repo, pull_number, branch, since, simulate?}`: the pull request now (open, merged, closed; who) and the latest change request submitted after `since` with its line comments; refused (`409`) when the pull request is not on the run branch. Used by CA – GitHub events' missed-event check |
| `POST /github/review-comments` | yes | `{repo, pull_number, review_id, simulate?}`: the review's comments on lines of code (`pull_requests: read`, at most 50). `200 {simulated, comments:[{path, line, user, body}]}`; `422` app not installed; `503` not set up; `502` GitHub error. Used by CA – GitHub events |

Token = header `X-Runner-Token` with the value of `secrets/runner_token`.

The body may be up to 40 MB (specification documents travel base64 in `analyse` requests, at most 10 MB each).
Answers of `POST /stage`: `202` accepted (also for a repeated `request_id`, with `"duplicate": true`, and no second job),
`400` the request breaks the contract (the reasons are listed), `401` wrong token, `501` unknown stage,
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
they expire. The app reaches only repositories it is installed on. Without the app files the runner still serves
simulations; the GitHub checks answer "not set up". Unit tests against a pretend GitHub:
`python runner/tests/test_github_app.py`.

## Safety nets

| What goes wrong | What happens | n8n receives |
|---|---|---|
| A stage runs past its limit (`timeout_minutes`, or the default below) | The watchdog stops the stage's process and everything it started | `failed`, `error.code: timeout` |
| `docker restart` / `docker stop` / server reboot | Running stages are stopped and reported before the container exits (30 s grace) | `failed`, `interrupted` |
| Crash or power loss (no time to report) | Docker restarts the runner; at start-up it finds the unfinished job and reports it | `failed`, `interrupted` |
| Jobs still waiting in the queue during a restart | Started again after the restart | the normal result |
| n8n unreachable when the result is ready | Retried after 5 s, 15 s, 1 min and 5 min; at the next start-up if the runner restarted meanwhile | the result, late |
| n8n refuses the result (execution stopped, or its wait limit passed) | Not retried; logged as `callback_gave_up`; the result stays readable at `GET /jobs/<id>` | nothing |
| The same request is sent twice (n8n retry) | Only one job runs | one result |

`retryable: true` in the error means sending the stage again (with a new `request_id`) may succeed.

Default time limits (minutes): ping 5, analyse 30, build 120, review 45, retro 20, remember 10. The n8n Wait node's
limit must be longer than the stage limit plus about 6 minutes of call-back retries.

Job files are kept 30 days after delivery (`JOB_RETENTION_DAYS`), then deleted at the next start.

## Stages

| Stage | Does | Claude | Spending cap |
|---|---|---|---|
| `ping` | Connection test: a child process sleeps `input.delay_seconds` (0 to 3600), then answers `pong` | no | - |
| `analyse` | Reads the spec documents and the client's memory; asks questions, or writes the technical spec draft (`details.ts_draft`, module name, acceptance criteria, category) | reads only | USD 10 |
| `build` | Tests first, then the module, on branch `run/<run-id>`; runs the Gate 2 checks itself until they pass (at most five full runs); then the runner runs them once more, commits and pushes | edits `repo/` only | USD 40 |
| `review` | A second agent (new session) reviews the change against the spec and fixes small things; the runner keeps the fixes only if Gate 2 still passes, then opens (or updates) the pull request with the checks, the review and the spec | edits `repo/` only | USD 15 |
| `retro` | After the merge: as-built spec, release notes, at most five lessons for the memory (a sensitive lesson is never global) | reads only | USD 5 |
| `remember` | Appends the lessons kept at Gate 5 to the memory repo (`global/`, `client/` or `projects/<project>/lessons.md`) and commits | no | - |

The caps are Claude Code's `--max-budget-usd` per stage (`STAGE_BUDGET_ANALYSE`, `_BUILD`, `_REVIEW`, `_RETRO`); n8n's
cost limit (`max_run_cost_usd`, USD 250) covers the whole run. A stage that hits its cap fails with the cost kept, and
n8n counts it.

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

**The run's workspace**, `/work/<run-id>/`, carries the run across gates (days apart):

| Path | What |
|---|---|
| `spec/` | The spec documents (saved at analyse), with a Markdown copy of each Word file (pandoc) |
| `repo/` | The client's code repository: cloned at analyse, fetched again at every stage |
| `memory/` | The client's memory repository (read-only for the agent) |
| `report/` | `ts_draft_v<n>.md` per draft, `ts_approved.md` (the last draft, fixed when the first build starts), `ts_asbuilt.md`, Gate 2 logs |
| `CLAUDE.md` | The run's facts for the agent, rewritten before every stage: client, versions, paths, the Gate 2 command, Odoo 20 rules |
| `run.json` | What the runner keeps between stages: module name, agent sessions, build and review counts |

Workspaces are deleted at runner start-up once untouched for 30 days (`JOB_RETENTION_DAYS`).

**Sessions.** Answers to questions and Gate 1 change requests continue the analyse session; the first build continues
analyse's session (it knows the spec); a retry, a Gate 3 change request or a failed UAT continues the build's own
session. Review and retro start fresh. Sessions live in the `claude_data` volume.

**What the agent may do** (`--permission-mode dontAsk`: anything not listed is refused, nobody is asked):

| Allowed | Refused |
|---|---|
| Read, Glob and Grep inside the workspace and the Odoo source | Every other path: `/run/secrets`, the GitHub App key, the job store, other runs' workspaces, `/tmp`, `/etc`, home |
| Edit and Write inside `repo/` (not `repo/.git`) | Writing anywhere else |
| `git -C repo status / diff / log / show`, and the Gate 2 checks | Every other command (no commit, push, curl, python), web fetch and search, sub-agents |

Checked against the real Claude Code: reads and searches outside the workspace, writes outside `repo/`, and other
commands were all refused. **The agent never gets a GitHub token**: the runner clones, commits, pushes and opens the
pull request with an installation token, which reaches git through the environment, never a URL or a file. Git runs
with hooks switched off, so a hook written into the repo never runs.

**Gate 2** (`adapters/odoo/check.py`, a stand-in for the adapter owner's checks with the same output): manifest,
lint (Python compiles; XML and CSV parse; manifest data files exist), install in a fresh database, the module's own
tests, coverage of the module's code of 80% or more, no file changed outside the module, and a test for every AC-n of
the approved spec. Installing a module runs code the agent wrote, so the checks run in the **Gate 2 sandbox**
(service `odoo-check`, same image): it has no secrets but the test database's password, and no internet. The agent
and the runner call it through the same script (`ODOO_CHECK_URL`). Each install uses its own database on
`odoo-test-db` (PostgreSQL 16), dropped afterwards.

**Simulation.** A request with `"simulate": "done" | "needs_input" | "failed" | "slow"` gets a realistic sample result
of that kind after 2 seconds (`slow`: a `done` result after 90 seconds, to test n8n's wait limit), through the same
queue, job file and call-back as a real stage. It calls no AI, touches no repository and costs nothing. It echoes what
it received (documents with their checksums, answers, gate feedback, the continued session), so tests can prove that
n8n sent the right input. Every simulated result carries `details.simulated: true`, "(simulated)" in its summary, and
a sample `cost_usd`.

**Tests.** `python runner/tests/test_github_app.py` (GitHub App code, pretend GitHub). The stages, inside the runner
(a scripted stand-in for Claude, local git remotes; the Gate 2 checks are real, in the sandbox; about 10 minutes):

    docker cp runner/tests/test_stages.py code-automation-runner-1:/tmp/test_stages.py
    docker exec -e RUNNER_DIR=/runner code-automation-runner-1 python3 /tmp/test_stages.py

## Logs

One JSON line per event: `docker compose logs runner`. Events: `started`, `job_accepted`, `job_started`,
`job_finished`, `callback_sent`, `callback_retry`, `callback_gave_up`, `job_interrupted`, `job_requeued`,
`stopping`, `stopped`, `selftest`, `client_checked`, `agent_started`, `agent_finished` (cost, turns),
`workspace_deleted`. Secret values are never logged. The sandbox logs `check_started`, `check_finished` and
`check_refused`: `docker compose logs odoo-check`.
