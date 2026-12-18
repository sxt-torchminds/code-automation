# code-automation

A framework that turns an approved specification (FS and TS) into tested, reviewed code for Odoo, and later SAP.
n8n runs the process, Claude Code does the engineering in a Docker "runner", and people approve at fixed gates.

> Status: version 1 under construction (Odoo 20 Community, Enhancements and Reports, one pilot client).

## How a run works

1. **Intake:** a form in n8n with the client, category, FS and TS.
2. **Analyse:** the agent checks the spec and asks questions.
3. **Gate 1 (human):** approve the technical spec and acceptance criteria.
4. **Build:** failing tests first, then code until they pass.
5. **Gate 2 (automatic):** lint, install, tests, coverage, no core changes.
6. **Review:** a second agent reviews the change and opens a pull request.
7. **Gate 3 (human):** review and merge the pull request.
8. **Retro:** as-built TS and proposed memories.
9. **Gate 5 (human):** keep or reject each proposed memory (editing and changing its level come in Milestone 7).

## Repository layout

| Folder | Holds |
|---|---|
| `playbooks/` | Instructions for the agent, one folder per category of work |
| `adapters/` | System-specific scripts and rules (Odoo first, SAP later), including the Gate 2 checks |
| `contract/` | The message formats between n8n and the runner |
| `templates/` | Blank FS, TS and run request templates |
| `runner/` | The Docker service that runs Claude Code for each stage |
| `egress/` | The proxy that limits which internet sites the runner can reach |
| `n8n/` | The n8n workflows, exported as JSON, so they are versioned with the runner they call |
| `config/` | Per-client settings: `clients.example.json` (the real `clients.json` is never committed) |
| `secrets.example/` | Which secret files each machine needs |

| File | Purpose |
|---|---|
| `docker-compose.yml` | The server stack. Identical on the laptop. |
| `docker-compose.local.yml` | The few laptop-only differences, layered on top |

Coming later: `evals/` (test set).

## How n8n and the runner talk

n8n sends `POST http://runner:8000/stage` with its resume URL and waits in a Wait node. The runner answers
"accepted" at once, works in the background, then posts the result to the resume URL. Both directions carry
the header `X-Runner-Token`. Formats: `contract/`. Details, crash handling and the watchdog: `runner/README.md`.

The workflows, the gate emails and the run log (`ca_runs`) are described in `n8n/README.md`.
On the laptop, gate emails go to Mailpit (http://localhost:8025), defined in `docker-compose.local.yml`.

n8n joins the runner's private network `code-runner`. That is one addition to the n8n stack's
`docker-compose.yml` (`n8n-compose`, shared with the SAP UAT workflow), on the laptop and on the server.

## Start

```
docker network create --internal code-runner        # once per machine, before n8n and this stack start
docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --build    # laptop
docker compose up -d --build                                                      # server
docker compose exec runner python3 /runner/app.py selftest
```

## Related repositories

Each client has its own two private repositories, never shared with another client:

| Repository | Holds |
|---|---|
| `memory-<client>` | Approved knowledge about the client: glossary, conventions, decisions |
| `<client>-odoo<version>-addons` | The client's code; each run works on a branch `run/<run-id>` and opens a pull request |

## Rules

- Secrets (API keys, tokens, passwords) are never committed. They live in `secrets/` and `config/clients.json`, which git ignores (see `secrets.example/README.md`).
- Copy `.env.example` to `.env` on each machine and fill in the values.
- The server always runs a tagged version (`v1.0.0`, `v1.1.0` …), never an untagged commit.
