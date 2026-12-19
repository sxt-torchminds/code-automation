# runner

The Docker service that runs Claude Code for each stage of a run.
n8n calls it over HTTP inside Docker (`http://runner:8000`); no port is published outside Docker.

| File | Purpose |
|---|---|
| `Dockerfile` | Builds the image: Odoo 20 base, Claude Code, git, GitHub CLI, pandoc, pre-commit, coverage, plus the contract files (later also the playbooks and adapters) |
| `app.py` | Small web service, Python standard library only (endpoints below) |
| `simulate.py` | Sample results for test runs (request field `simulate`), used until the real stages exist |

## Endpoints

| Call | Token | What it does |
|---|---|---|
| `GET /health` | no | `{"ok": true, "jobs": {"running": n, "queued": n}}`; used by the Docker healthcheck |
| `POST /selftest` | yes | Checks Claude, GitHub access per client and the egress allowlist |
| `POST /stage` | yes | Starts a stage job (`contract/request.schema.json`). Answers `202` at once |
| `GET /jobs/<request_id>` | yes | State and result of one job, for troubleshooting |

Token = header `X-Runner-Token` with the value of `secrets/runner_token`.

The body may be up to 40 MB (specification documents travel base64 in `analyse` requests, at most 10 MB each).
Answers of `POST /stage`: `202` accepted (also for a repeated `request_id`, with `"duplicate": true`, and no second job),
`400` the request breaks the contract (the reasons are listed), `401` wrong token, `501` stage not built yet,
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

| Stage | Status | Does |
|---|---|---|
| `ping` | built | Connection test. Runs a child process that sleeps `input.delay_seconds` (0 to 3600), then answers `pong`. No Claude call, no cost |
| `analyse`, `build`, `review`, `retro` | simulation only; real in Milestone 6 | Run Claude Code with the category's playbook |
| `remember` | simulation only; real in Milestone 7 | Commits the lessons kept at Gate 5 to the client's memory repo |

**Simulation.** A request with `"simulate": "done" | "needs_input" | "failed" | "slow"` gets a realistic sample result
of that kind after 2 seconds (`slow`: a `done` result after 90 seconds, to test n8n's wait limit), through the same queue, job file and call-back as a real stage. It calls no AI,
touches no repository and costs nothing. It echoes what it received (documents with their checksums,
answers, gate feedback, the continued session), so tests can prove that n8n sent the right input. Every simulated result carries `details.simulated: true` and
"(simulated)" in its summary. Without `simulate`, a stage that is not built yet is refused with `501`.

Each run will get its own workspace `/work/<run-id>/` with only that client's code and memory, deleted when the run closes.

## Logs

One JSON line per event: `docker compose logs runner`. Events: `started`, `job_accepted`, `job_started`,
`job_finished`, `callback_sent`, `callback_retry`, `callback_gave_up`, `job_interrupted`, `job_requeued`,
`stopping`, `stopped`, `selftest`. Secret values are never logged.
