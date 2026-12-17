# Building the Code Automation Framework: laptop first, server-ready from day one

Source: *Code automation framework* (draft, 15 Dec 2026).
Revision 2 (17 Dec 2026): reorganised so that **the server configuration is the source of truth** and the laptop only adds one override file. This is the same convention as your SAP UAT stacks (`final-sap-uat-automate\README.local.md`).

---

## Part 0. The framework in plain words

Think of it as **a production line with five checkpoints**:

```
 You fill a form ──► n8n (the manager) ──► Runner (the engineer: Claude Code in Docker) ──► GitHub pull request
   (FS + TS)          decides what's next,      reads the spec, asks questions, writes         you review & merge
                      emails you at gates        tests, writes code, runs checks
```

| Part | What it really is |
|---|---|
| **Control plane** | n8n workflows: a form, HTTP calls, Wait nodes, emails. The doc says "your existing self-hosted n8n", so no new n8n. |
| **Agent runner** | a small Python web service that runs `claude -p ...` and calls n8n back when done |
| **Playbooks** | markdown prompt files in git (`system.md`, `stages/build.md`, …) |
| **Knowledge** | Odoo 20 source/docs, read-only |
| **Memory** | markdown files in a private git repo **per client** (`memory-<client>`) |
| **Adapter** | scripts that install, lint and test an Odoo module (`check.sh`) |
| **Delivery** | GitHub branch + pull request |

**One run, start to finish (version 1):**

1. **Intake.** You submit an n8n form: client, category (Enhancement or Report), FS and TS.
2. **Analyse.** Claude reads the spec and returns questions. n8n emails them to you, you answer, and it loops.
3. **Gate 1 (you).** Claude drafts the TS + acceptance criteria (AC-1, AC-2 …). You approve or reject by email form.
4. **Build.** Claude (same session, `--resume`) writes failing tests, then code until they pass. Then `check.sh` runs (**Gate 2, automatic**). It may retry up to 5 times.
5. **Review.** A second Claude session reviews the diff against the TS. The builder fixes the findings and opens a PR.
6. **Gate 3 (you).** You review and merge the PR on GitHub.
7. **Retro.** Claude writes the as-built TS and proposes memory candidates.
8. **Gate 5 (you).** For each candidate: keep, edit or reject. Kept ones are committed to the client's memory repo.

**The key mechanism:** n8n sends the runner a request **with a "resume URL"** and pauses at a **Wait node**. The runner answers `202` at once, works (maybe 20 minutes), then POSTs the result to the resume URL, which wakes the workflow up.

---

## Part 1. Is the first version server-ready? No. Here is what changed

Revision 1 worked for learning, but moving it to the server would have meant redoing these:

| # | Revision 1 | Problem on a server | Revision 2 |
|---|---|---|---|
| 1 | Its own n8n on :5680 | The doc says *existing* n8n; a second n8n means a second Traefik or extra routing, and two places for credentials | **Reuse your server n8n** (`n8n-compose`). Locally: the mirror `n8n-local` on :5679 |
| 2 | One `docker-compose.yml` with laptop values mixed in | You would hand-edit it on the server | **`docker-compose.yml` = server, identical on both**, plus `docker-compose.local.yml` for the laptop only |
| 3 | `./work`, `./memory`, `./refs` bind-mounted from Windows | Slow on Docker Desktop, CRLF and permission trouble, and Linux paths differ | **Named volumes** for state; only read-only config is bind-mounted |
| 4 | `./memory` with every client mounted into every run | Breaks the doc's rule: *a run never sees another client's memory* | Runner **clones only that client's `memory-<client>` repo** into the run's workspace |
| 5 | One `GH_TOKEN` for everything | Not scoped per client | `clients.json` holds one token **per client**; only that client's token is given to the run |
| 6 | Secrets as plain env vars in `.env` | Visible in `docker inspect`, easily leaked into logs | **Compose `secrets:`** (files, mode 600, never in git) |
| 7 | Runner had open internet | The doc requires a **network allowlist** (Git host, Anthropic API, client dev system) | Runner sits on an **internal-only network**; internet only through an **egress proxy with an allowlist** |
| 8 | Playbooks mounted from a folder | On the server you could not tell which prompt version produced a run, so evals can't compare | Playbooks, adapters and contract are **baked into the runner image with a version tag**; locally they're live-mounted for fast editing |
| 9 | n8n stored uploaded files in a shared folder | Needs a shared volume across two stacks | n8n **uploads the spec files to the runner over HTTP** (no shared folder) |
| 10 | Runner token typed into the HTTP node | Exported workflow JSON would contain the secret | **n8n credentials** (Header Auth, SMTP, GitHub) with **identical names** on laptop and server |
| 11 | Approver email etc. hard-coded in nodes | Differs per environment | An n8n **Data Table `settings`** |
| 12 | No restart, limits, log rotation or DB healthcheck | Runaway build fills the disk or RAM | `restart`, `mem_limit`, `cpus`, `pids_limit`, log rotation, healthchecks |
| 13 | Files written on Windows | `check.sh` with CRLF line endings fails in Linux (`bad interpreter`) | **`.gitattributes` forces LF** |
| 14 | `pre-commit` downloads hooks at run time | Blocked by the allowlist, and slow | Hooks **pre-installed in the image** |
| 15 | Mailpit in the main file | Not wanted on a server | Mailpit **only in the local override** |
| 16 | `odoo:20.0` floating tag | The image changes under you, so a rebuild may behave differently | **Pin by digest** |

**What stays different between laptop and server is now only this list** (and nothing else):

| Item | Laptop | Server |
|---|---|---|
| n8n address | `http://localhost:5679` (n8n-local) | `https://<sub>.<domain>` (behind your existing Traefik) |
| Playbooks/adapters | live bind-mount over the image copy | baked into the image tag |
| Gate emails | n8n SMTP credential "Gate mail" → Mailpit | same credential name → real SMTP |
| Gate 3 (PR merged) | "I merged it" form (GitHub can't reach a laptop) | GitHub webhook → Workflow B |
| Secret values | test API key, test repo token | production API key, per-client tokens |

---

## Part 2. Target architecture (the server picture, mirrored locally)

```
                      internet
                         │ 443
                ┌────────┴────────┐
                │ traefik         │  (existing, in n8n-compose)
                └────────┬────────┘
                ┌────────┴────────┐
                │ n8n (existing)  │──── its own default network → SMTP, GitHub API
                └────────┬────────┘
     network "code-runner"  (external, --internal: no internet)
                ┌────────┴────────┐        ┌──────────────┐
                │ runner          │───────►│ egress proxy │──► api.anthropic.com
                │ Claude Code +   │        │ (allowlist)  │──► github.com, api.github.com
                │ odoo-bin + git  │        └──────────────┘    (+ client DEV systems later)
                └────────┬────────┘
     network "backend"  (internal)
                ┌────────┴────────┐
                │ odoo-test-db    │  throwaway test databases
                └─────────────────┘
```

**Repositories (GitHub, private):**

| Repo | Holds | Who writes |
|---|---|---|
| `code-automation` (this folder) | = the doc's "framework" repo: playbooks, adapters, contract, templates, evals, exported n8n workflows **plus** the runner and deploy files | you, through PRs; tagged `v1.0.0`, `v1.1.0` … |
| `memory-<client>` | one per client: `client/`, `projects/<project>/` | the runner, only after Gate 5 |
| `<client>-odoo20-addons` | the client's code | the runner (branch `run/<id>`); you merge |

**Server folders** (same convention as `/root/n8n-compose` and `/root/sap-uat-stack`): `/root/code-automation` = a `git clone` of this repo at a tag.

---

## Part 3. Build it on the laptop (server-ready)

Each step ends with a **check** that proves it works.

### Step 1. Repo layout

```
code-automation/                     git repo = the doc's "framework" repo
├─ .gitattributes                    * text=auto eol=lf   (!! Linux line endings)
├─ .gitignore                        secrets/, config/clients.json, .env
├─ docker-compose.yml                SERVER file, identical everywhere
├─ docker-compose.local.yml          laptop-only override
├─ .env.example                      non-secret settings, committed; .env is not
├─ secrets.example/                  names of the secret files (empty), committed
├─ secrets/                          real secret files, NOT committed (mode 600 on server)
├─ config/clients.example.json       per-client repos + token, real file NOT committed
├─ runner/
│   ├─ Dockerfile
│   └─ app.py
├─ egress/
│   ├─ Dockerfile
│   ├─ squid.conf
│   └─ allowlist.txt
├─ playbooks/enhancement/            system.md, stages/*.md, ts_fields.md, checklist.md, done.md, test_template.py
├─ adapters/odoo/                    check.sh, rules-20.0.md, pre-commit-config.yaml
├─ contract/                         request.schema.json, result.schema.json
├─ templates/                        FS / TS / run-request templates
├─ evals/odoo/enhancement/           golden set (later)
├─ n8n/                              exported workflows (no secrets inside)
├─ scripts/                          export-workflows.ps1, deploy.sh, backup.sh
└─ BUILD-GUIDE.md                    this file
```

```powershell
cd "C:\Users\Xin Sian Tan\code-automation"; git init -b main; mkdir runner, egress, playbooks\enhancement\stages, adapters\odoo, contract, templates, evals, n8n, scripts, config, secrets, secrets.example
```

`.gitattributes`:
```
* text=auto eol=lf
*.ps1 text eol=crlf
*.png binary
```

`.gitignore`:
```
.env
secrets/
config/clients.json
```

✔ **Check:** `git check-attr eol adapters/odoo/check.sh` prints `eol: lf`.

### Step 2. Accounts and secrets

1. **GitHub:** create a private org-owned repo `pilot-odoo20-addons` (README + empty `addons/`) and a private `memory-pilot` repo (empty `client/` and `projects/` folders with a README).
2. **GitHub token for the laptop:** a fine-grained token limited to **those two repos**: *Contents RW*, *Pull requests RW*. (On the server, use a **GitHub App** instead; see Part 4.)
3. **Anthropic:** an API key from the Claude Console under the company organisation (commercial terms, as the doc requires), with a spend limit. Use separate keys for laptop and server, so you can revoke one without the other.

Secret files (one value per file, no newline at the end):

```
secrets/anthropic_api_key       sk-ant-...
secrets/runner_token            <random 40 chars>   same value goes into the n8n credential
secrets/test_db_password        <random 24 chars>
```

`config/clients.json` (read-only to the runner; one entry per client):

```json
{
  "pilot": {
    "code_repo":   "https://github.com/<org>/pilot-odoo20-addons",
    "memory_repo": "https://github.com/<org>/memory-pilot",
    "github_token": "github_pat_...",
    "system": "odoo", "version": "20.0", "edition": "community",
    "allowed_hosts": []
  }
}
```

`.env` (non-secret, differs per environment):

```
FRAMEWORK_VERSION=dev
GENERIC_TIMEZONE=Asia/Kuala_Lumpur
N8N_PUBLIC_URL=http://localhost:5679
```

Generate random values in PowerShell:
```powershell
-join ((48..57)+(65..90)+(97..122) | Get-Random -Count 40 | % {[char]$_})
```

✔ **Check:** `git status` does **not** list `secrets/` or `config/clients.json`.

### Step 3. Runner image (`runner/Dockerfile`)

Based on the Odoo image so `check.sh` can run `odoo` directly. The doc's alternative, a runner driving a separate Odoo container, would need the Docker socket, which is a security hole. The Odoo source inside the image (`/usr/lib/python3/dist-packages/odoo`) is also the agent's read-only reference. The **build context is the repo root**, so playbooks and adapters get baked in.

```dockerfile
# Pin the digest you tested:  docker pull odoo:20.0 ; docker inspect --format '{{index .RepoDigests 0}}' odoo:20.0
FROM odoo:20.0@sha256:<digest>

USER root
ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1 DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 PRE_COMMIT_HOME=/opt/pre-commit \
    HOME=/home/runner
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates gnupg git pandoc tini \
 && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && apt-get install -y nodejs \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /usr/share/keyrings/gh.gpg \
 && echo "deb [signed-by=/usr/share/keyrings/gh.gpg] https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/gh.list \
 && apt-get update && apt-get install -y gh && rm -rf /var/lib/apt/lists/*
RUN pip3 install --no-cache-dir --break-system-packages pre-commit==4.* coverage==7.*
RUN npm install -g @anthropic-ai/claude-code@2.1.331 && npm cache clean --force
RUN mkdir -p /home/runner /work /opt/pre-commit && chown -R odoo:odoo /home/runner /work /opt/pre-commit

# The framework version = the image version (needed for evals and audit)
COPY --chown=odoo:odoo playbooks  /framework/playbooks
COPY --chown=odoo:odoo adapters   /framework/adapters
COPY --chown=odoo:odoo contract   /framework/contract
COPY --chown=odoo:odoo templates  /framework/templates
COPY --chown=odoo:odoo runner/app.py /runner/app.py

USER odoo
# Pre-install the lint hooks now: at run time the runner has no PyPI/npm access
RUN git init -q /tmp/warm && cd /tmp/warm \
 && pre-commit install-hooks -c /framework/adapters/odoo/pre-commit-config.yaml && rm -rf /tmp/warm

ARG FRAMEWORK_VERSION=dev
ENV FRAMEWORK_VERSION=${FRAMEWORK_VERSION}
LABEL org.opencontainers.image.version=${FRAMEWORK_VERSION}
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=4)"
ENTRYPOINT ["/usr/bin/tini","--"]
CMD ["python3","/runner/app.py"]
```

`adapters/odoo/pre-commit-config.yaml`: copy the hook list from the OCA template (`oca/oca-addons-repo-template`, branch for 20.0) and pin every `rev`.

✔ **Check:** `docker build -f runner/Dockerfile -t code-runner:dev .` succeeds; `docker run --rm code-runner:dev claude --version` prints 2.1.331.

### Step 4. Egress proxy (`egress/`)

`egress/Dockerfile`:
```dockerfile
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends squid && rm -rf /var/lib/apt/lists/*
COPY squid.conf /etc/squid/squid.conf
COPY allowlist.txt /etc/squid/allowlist.txt
USER proxy
CMD ["squid","-N","-f","/etc/squid/squid.conf"]
```

`egress/squid.conf`:
```
http_port 3128
pid_filename none
cache deny all
acl allowed dstdomain "/etc/squid/allowlist.txt"
acl SSL_ports port 443
acl CONNECT method CONNECT
http_access deny CONNECT !SSL_ports
http_access allow allowed
http_access deny all
access_log stdio:/dev/stdout
cache_log stdio:/dev/stderr
```

`egress/allowlist.txt`:
```
api.anthropic.com
github.com
api.github.com
codeload.github.com
```
Later, add each client's DEV system (for SAP via ADT) here, and nothing else.

✔ **Check (after Step 5):** `docker compose exec runner curl -sI https://api.anthropic.com` gets an answer; `docker compose exec runner curl -sI https://example.com` is refused (403).

### Step 5. Compose files

**`docker-compose.yml`**, the SERVER file. It's the same on the laptop; never put laptop values in it.

```yaml
name: code-automation

x-logging: &logging
  driver: json-file
  options: { max-size: "20m", max-file: "5" }

services:
  runner:
    build:
      context: .
      dockerfile: runner/Dockerfile
      args: { FRAMEWORK_VERSION: "${FRAMEWORK_VERSION}" }
    image: code-runner:${FRAMEWORK_VERSION}
    restart: unless-stopped
    environment:
      N8N_PUBLIC_URL: ${N8N_PUBLIC_URL}          # resume URLs start with this...
      N8N_INTERNAL_URL: http://n8n:5678          # ...and are called back here (inside Docker)
      CLIENTS_FILE: /run/secrets/clients
      PGHOST: odoo-test-db
      PGUSER: odoo
      HTTPS_PROXY: http://egress:3128
      HTTP_PROXY: http://egress:3128
      NO_PROXY: n8n,odoo-test-db,localhost,127.0.0.1
      MAX_PARALLEL_RUNS: "1"
      STAGE_TIMEOUT_MIN: "90"
      WORK_RETENTION_DAYS: "14"
      TZ: ${GENERIC_TIMEZONE}
    secrets: [anthropic_api_key, runner_token, test_db_password, clients]
    volumes:
      - work_data:/work                          # one folder per run, deleted when the run closes
      - claude_data:/home/runner/.claude         # sessions, so --resume works between stages
    networks: [code-runner, backend]
    depends_on:
      odoo-test-db: { condition: service_healthy }
      egress: { condition: service_started }
    security_opt: ["no-new-privileges:true"]
    cap_drop: [ALL]
    mem_limit: 6g
    cpus: 3
    pids_limit: 1024
    logging: *logging

  odoo-test-db:
    image: postgres:16                           # pin the digest as for odoo
    restart: unless-stopped
    environment:
      POSTGRES_USER: odoo
      POSTGRES_DB: postgres
      POSTGRES_PASSWORD_FILE: /run/secrets/test_db_password
    secrets: [test_db_password]
    volumes: [test_db:/var/lib/postgresql/data]  # throwaway test databases only
    networks: [backend]
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U odoo"]
      interval: 10s
      retries: 5
    mem_limit: 2g
    logging: *logging

  egress:
    build: ./egress
    restart: unless-stopped
    networks: [code-runner, internet]
    mem_limit: 256m
    logging: *logging

secrets:
  anthropic_api_key: { file: ./secrets/anthropic_api_key }
  runner_token:      { file: ./secrets/runner_token }
  test_db_password:  { file: ./secrets/test_db_password }
  clients:           { file: ./config/clients.json }

volumes:
  work_data:
  claude_data:
  test_db:

networks:
  code-runner:                 # shared with n8n. Create once per host:
    external: true             #   docker network create --internal code-runner
  backend:
    internal: true
  internet: {}                 # only the egress proxy is on a network with internet
```

**`docker-compose.local.yml`**, the laptop override (same idea as your `n8n-compose\docker-compose.local.yml`):

```yaml
# LOCAL OVERRIDE for this laptop, layered on top of the unchanged server docker-compose.yml.
# Start:  docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --build
services:
  runner:
    volumes:                                     # edit prompts/scripts without rebuilding the image
      - ./playbooks:/framework/playbooks:ro
      - ./adapters:/framework/adapters:ro
      - ./contract:/framework/contract:ro
      - ./templates:/framework/templates:ro
    mem_limit: 4g                                # leave RAM for your other stacks
    cpus: 2

  mailpit:                                       # local inbox for gate emails: http://localhost:8025
    image: axllent/mailpit:v1.27                 # pin
    networks: [code-runner, internet]            # internet network only so the port can be published
    ports: ["127.0.0.1:8025:8025"]
```

**Connect your existing n8n** to the runner network. Make this one change in `n8n-compose\docker-compose.yml`, the server file, so that local and server stay identical:

```yaml
services:
  n8n:
    networks:
      default:      { gw_priority: 100 }
      sap-runner:   { gw_priority: 0 }
      code-runner:  { gw_priority: 0 }     # added: reach http://runner:8000

networks:
  code-runner:
    external: true
    name: code-runner
```

Start everything on the laptop:

```powershell
docker network create --internal code-runner
```
```powershell
cd "C:\Users\Xin Sian Tan\code-automation"; docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --build
```
```powershell
cd "C:\Users\Xin Sian Tan\final-sap-uat-automate\n8n-compose"; docker compose -f docker-compose.yml -f docker-compose.local.yml up -d
```

✔ **Check:** `docker compose ps` shows runner `healthy`. From n8n: `docker exec n8n-local-n8n-1 wget -qO- http://runner:8000/health` prints `{"ok": true}`. Mailpit opens at http://localhost:8025.

How to look inside a run on Windows (no bind mount): `docker compose exec runner bash` then `ls /work/R-0001`. Or `docker compose cp runner:/work/R-0001/report ./tmp-report`.

### Step 6. Run contract (`contract/`)

`request.schema.json` (what n8n sends per stage):

```json
{
  "run_id": "R-0012", "client": "pilot", "project": "sales",
  "category": "enhancement", "stage": "analyse",
  "base_branch": "main", "session_id": null,
  "human_input": "answers or reviewer comments, if any",
  "resume_url": "https://<n8n>/webhook-waiting/12345"
}
```

No repo URLs or tokens travel from n8n. The runner looks them up in `clients.json` by `client`. This keeps credentials out of n8n executions and logs.

`result.schema.json` (what Claude must return; the runner passes it to `--json-schema`):

```json
{
  "type": "object",
  "required": ["status", "summary"],
  "properties": {
    "status":        {"enum": ["done", "needs_input", "failed"]},
    "summary":       {"type": "string"},
    "questions":     {"type": "array", "items": {"type": "string"}},
    "branch":        {"type": "string"},
    "commit":        {"type": "string"},
    "files_changed": {"type": "array", "items": {"type": "string"}},
    "checks":        {"type": "object"},
    "pr_url":        {"type": "string"},
    "memory_candidates": {"type": "array", "items": {"type": "object",
       "properties": {"statement": {"type": "string"}, "evidence": {"type": "string"},
                      "level": {"enum": ["global", "client", "project"]}, "sensitive": {"type": "boolean"}}}}
  }
}
```

### Step 7. Runner service (`runner/app.py`)

Start from `n8n-docker\uat-runner\app.py`. Keep its token check (`hmac.compare_digest`), job threads, timeout, process-group kill and "mark interrupted on restart". The API becomes:

| Endpoint | Does |
|---|---|
| `GET /health` | `{"ok": true}` (no token) |
| `POST /runs` (multipart: `request` JSON + FS/TS files) | validates `run_id` (`^R-\d{4,}$`) and `client` (must exist in `clients.json`), creates `/work/<run>/`, saves the files to `spec/`, runs `pandoc` → markdown, clones **that client's** code repo (branch `run/<run>`) and memory repo, generates `CLAUDE.md` from that client's memory + `rules-20.0.md`. Synchronous, ~30 s. |
| `POST /runs/<run>/stages/<stage>` | `202` at once. Runs Claude in the background, then POSTs the result to `resume_url` |
| `POST /runs/<run>/memory` | Gate 5 decisions in, commits kept entries to `memory-<client>` with the approver as author and the run ID in the message |
| `POST /runs/<run>/cancel` | kills the stage |
| `POST /runs/<run>/close` | deletes `/work/<run>` and drops the run's test databases |

A nightly thread also deletes workspaces older than `WORK_RETENTION_DAYS`.

Secrets are read from files, never from the request:

```python
def secret(name): return open(f"/run/secrets/{name}").read().strip()
CLIENTS = json.load(open(os.environ["CLIENTS_FILE"]))
```

Stage call, with an environment **built per run** that holds only this client's token:

```python
client = CLIENTS[req["client"]]
env = {"PATH": os.environ["PATH"], "HOME": "/home/runner", "TZ": os.environ["TZ"],
       "HTTPS_PROXY": ..., "HTTP_PROXY": ..., "NO_PROXY": ...,
       "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
       "ANTHROPIC_API_KEY": secret("anthropic_api_key"),
       "GH_TOKEN": client["github_token"],                     # this client only
       "PGHOST": "odoo-test-db", "PGUSER": "odoo", "PGPASSWORD": secret("test_db_password")}
pb = f"/framework/playbooks/{req['category']}"
cmd = ["claude", "--bare", "-p", open(f"{pb}/stages/{stage}.md").read() + run_facts(req),
       "--append-system-prompt-file", f"{pb}/system.md",
       "--permission-mode", "acceptEdits", "--permission-prompts", "none",
       "--allowedTools", "Read,Edit,Write,Glob,Grep,Bash(git *),Bash(gh pr *),Bash(/framework/adapters/odoo/*)",
       "--add-dir", "/usr/lib/python3/dist-packages/odoo",          # Odoo source, read-only reference
       "--output-format", "json",
       "--json-schema", open("/framework/contract/result.schema.json").read(),   # schema TEXT, not a path
       "--max-budget-usd", "15"]
if req.get("session_id"): cmd += ["--resume", req["session_id"]]
proc = subprocess.Popen(cmd, cwd=f"/work/{run_id}", env=env, start_new_session=True, ...)
```

Callback, **always**, also when Claude crashes (in `finally:`), or n8n waits forever:

```python
url = req["resume_url"].replace(os.environ["N8N_PUBLIC_URL"], os.environ["N8N_INTERNAL_URL"], 1)
if not url.startswith(os.environ["N8N_INTERNAL_URL"] + "/webhook-waiting/"):
    raise ValueError("resume_url not from our n8n")     # never call arbitrary URLs
requests.post(url, json={"run_id": ..., "stage": ..., "session_id": ..., "cost_usd": ...,
                         "framework_version": os.environ["FRAMEWORK_VERSION"], **result}, timeout=30)
```

Git without leaking tokens: before cloning run `gh auth setup-git` (with `GH_TOKEN` in the env). Git then asks `gh` for the token, so it is never written into `.git/config`.

Log one JSON line per event to stdout (run, stage, client, duration, cost, exit code), never secrets. `docker logs` and the log rotation from Step 5 take care of the rest.

✔ **Check (doc's Week 1):** add a `ping` stage prompt *"Return status done and summary 'pong'"*. In n8n: Manual Trigger → HTTP Request (POST `http://runner:8000/runs/R-0000/stages/ping`, credential **"Code runner"**, body `resume_url = {{$execution.resumeUrl}}`) → Wait (*On Webhook Call*, POST). The Wait node finishes with `summary: "pong"`.

### Step 8. Enhancement playbook (`playbooks/enhancement/`)

`system.md` (the doc's excerpt, adapted):

```markdown
You are building an Odoo 20 Community enhancement for a client.
- Extend, never edit: use _inherit and view inheritance; call super() in overrides.
- One new module per enhancement, named x_<area>_<feature>, licence LGPL-3, in repo/addons/.
- Odoo 20 views: no attrs or states; use invisible/readonly/required expressions; <list>, not <tree>.
- Write the tests for every AC-ID first, run them, and confirm they FAIL before writing code.
- Use the client's terms from CLAUDE.md for field labels and messages.
- Look up standard behaviour in /usr/lib/python3/dist-packages/odoo before overriding it; cite the file in the TS.
- If the spec is ambiguous, stop and return status needs_input with your questions. Never guess.
- Never touch files outside repo/addons/<your module>/. Never read outside this run's folder and the Odoo source.
```

| Stage file | Tells Claude |
|---|---|
| `stages/analyse.md` | Read `spec/`, `CLAUDE.md` and the Odoo source. Gaps → `questions`, status `needs_input`. Otherwise write `report/TS-draft.md` (domain model, objects touched, AC-1…n in Given/When/Then, test list) and return `done`. |
| `stages/build.md` | TS approved in `report/TS-approved.md`. Scaffold the module; one test per AC-ID named `test_ac<N>_…`; run `check.sh` and confirm the tests fail; commit "tests first". Code → `check.sh` → fix, at most 5 tries. Push `run/<id>`. Return `checks`. |
| `stages/review.md` | (fresh session) Review `git diff origin/main...HEAD` against the TS and `checklist.md`, then fix the findings, re-run `check.sh`, and `gh pr create` with the TS, test results and cost in the body. Return `pr_url`. |
| `stages/retro.md` | Write `report/TS-asbuilt.md`; propose `memory_candidates` with evidence and level; no client details at global level. |

Plus `ts_fields.md`, `checklist.md`, `done.md` (the doc's Definition of Done) and `test_template.py` (a `TransactionCase` skeleton with AC-ID naming).

### Step 9. Gate 2 (`adapters/odoo/check.sh`)

```bash
#!/usr/bin/env bash
# usage: check.sh <run-id> <module>  -> JSON on stdout, exit 0 only if every check passes
set -u; RUN=$1; MOD=$2; W=/work/$RUN; REPO=$W/repo; DB=run_${RUN//-/_}; FAIL=0; R=$W/report
mkdir -p "$R"; cd "$REPO"
# 1. lint with the framework's pinned OCA hooks (pre-installed in the image)
pre-commit run -c /framework/adapters/odoo/pre-commit-config.yaml --files $(git ls-files "addons/$MOD") > "$R/lint.txt" 2>&1 || FAIL=1
# 2. install + tests in a fresh DB, under coverage
dropdb --if-exists "$DB"
coverage run --data-file="$R/.coverage" --source="addons/$MOD" "$(command -v odoo)" \
  --db_host="$PGHOST" --db_user="$PGUSER" --db_password="$PGPASSWORD" -d "$DB" \
  --data-dir="$W/odoo-data" \
  --addons-path=/usr/lib/python3/dist-packages/odoo/addons,"$REPO/addons" \
  -i "$MOD" --test-enable --test-tags "/$MOD" --stop-after-init --log-level=test \
  > "$R/tests.txt" 2>&1 || FAIL=1
grep -qE " (ERROR|FAIL)" "$R/tests.txt" && FAIL=1
# 3. coverage >= 80 % on the new module
coverage report --data-file="$R/.coverage" --fail-under=80 > "$R/coverage.txt" || FAIL=1
# 4. nothing outside the module changed
git diff --name-only origin/main...HEAD | grep -v "^addons/$MOD/" > "$R/outside.txt" && FAIL=1
# 5. every AC-ID in the approved TS has a test
for ac in $(grep -oE "AC-[0-9]+" "$R/TS-approved.md" | sort -u); do
  n=${ac#AC-}; grep -rqiE "ac[-_]?$n([^0-9]|$)" "addons/$MOD/tests" || { echo "$ac" >> "$R/missing-tests.txt"; FAIL=1; }
done
dropdb --if-exists "$DB"
printf '{"passed": %s}\n' "$([ $FAIL = 0 ] && echo true || echo false)"; exit $FAIL
```

✔ **Check:** push a tiny hand-written module with one test to the test repo, create run `R-0001` through `POST /runs`, then `docker compose exec runner bash /framework/adapters/odoo/check.sh R-0001 x_demo` passes. Break the test and it fails.

### Step 10. n8n workflows (in your existing n8n)

**Credentials.** Create these with the **same names** on the laptop and the server. Exported workflows refer to them by name, so imports work without editing nodes.

| Credential | Type | Laptop | Server |
|---|---|---|---|
| `Code runner` | Header Auth, `X-Runner-Token` | value of `secrets/runner_token` | server's token |
| `Gate mail` | SMTP | host `mailpit`, port 1025, no TLS | real SMTP |
| `GitHub code-automation` | GitHub API | test token | GitHub App / token for the webhook |

**Data Tables:** `runs` (run log: id, client, status, stage, gate decisions, who, when, cost, framework_version, PR URL, Gate 3 resume URL) and `settings` (approver email, retry limit, budget). Workflows read settings from the table, not from hard-coded values.

**Workflow A (code run):**

| # | Node | Setting |
|---|---|---|
| 1 | Form Trigger | client (dropdown), project, category, base branch, FS file, TS file |
| 2 | Code + Data Table | make `run_id`, insert the `runs` row |
| 3 | HTTP Request | POST `http://runner:8000/runs`, multipart: request JSON + the two files |
| 4 | HTTP Request | POST `…/runs/{{run_id}}/stages/analyse`, `resume_url={{$execution.resumeUrl}}` |
| 5 | Wait | *On Webhook Call*, POST, *Limit wait time*: off |
| 6 | If `needs_input` | Send Email (Gate mail) with the questions + form link → Wait (*On Form Submitted*) → back to 4 with `human_input` |
| 7 | **Gate 1** | Send Email with the TS draft + Wait (*On Form Submitted*: Approve/Reject, comment). Reject → 4 with the comment |
| 8 | HTTP `stages/build` (+ `session_id`) → Wait | |
| 9 | If `checks.passed` | no → email the failures, update `runs`, call `/close`, stop |
| 10 | HTTP `stages/review` → Wait | returns `pr_url` |
| 11 | **Gate 3** | Data Table: store this Wait's resume URL in `runs`. Laptop: Send Email "review & merge {{pr_url}}" + Wait on form ("Merged"/"Closed"). Server: plain Wait on webhook, resumed by Workflow B |
| 12 | HTTP `stages/retro` → Wait | |
| 13 | **Gate 5** | form per candidate: keep / edit / reject → HTTP `…/runs/{{run_id}}/memory` |
| 14 | HTTP `/close` + Data Table update | final status, total cost |

**Workflow B (server only):** GitHub Trigger (pull_request events on the client repos) → find the `runs` row by branch `run/<run-id>` → HTTP POST to the stored Gate 3 resume URL with `merged`/`closed`.

**Error workflow:** an *Error Trigger* workflow that emails you when any execution fails. Set it as the error workflow of A and B.

**Keep workflows in git:** after each change, export into `n8n/`:
```powershell
docker exec n8n-local-n8n-1 n8n export:workflow --backup --output=/files/export/code-automation/
```
Then copy from `n8n-compose\local-files\export\code-automation\` into `code-automation\n8n\` and commit. Exports contain credential *names*, not their values.

✔ **Check (doc's Week 2):** with a fake runner stage that returns fixed JSON instantly, a dummy run passes **every gate**, with at least one reject.

### Step 11. First real run: the doc's worked example

Submit **FS-SAL-07** (*a sales order cannot be confirmed when unpaid invoices plus this order exceed the customer's credit limit, unless the user is a Sales Manager*) as an Enhancement. Expect ~3 questions in Mailpit, then a TS that reuses the standard credit-limit field and overrides `action_confirm`. Then 4 failing tests and module `x_sale_credit_limit`, Gate 2 coverage around 90%, and a PR in `pilot-odoo20-addons`. Gate 5 commits to `memory-pilot`. Run a second enhancement and confirm its `CLAUDE.md` includes the kept memory.

---

## Part 4. Moving to the server

Because the server file is the one you've been running all along, migration is: **copy, fill in secrets, start, import.**

### 4.1 Server prerequisites
- Same host as `n8n-compose` and `sap-uat-stack`, or any Docker host that can reach it over a network.
- Extra capacity for this stack: about **4 vCPU, 8 GB RAM, 40 GB disk** (runner 6 GB + test DB 2 GB at one parallel run).
- Docker Compose v2.24+ (for `!override`, `gw_priority`, secrets).

### 4.2 Release a version
On the laptop, after the golden set passes:
```powershell
git tag v1.0.0; git push origin main --tags
```

### 4.3 Deploy (on the server, as root)

```bash
cd /root && git clone https://github.com/<org>/code-automation.git && cd code-automation && git checkout v1.0.0
docker network create --internal code-runner
mkdir -p secrets && chmod 700 secrets
# write secrets/anthropic_api_key, runner_token, test_db_password  (server values, new key)
# write config/clients.json                                          (server tokens)
chmod 600 secrets/* config/clients.json
cat > .env <<'EOF'
FRAMEWORK_VERSION=v1.0.0
GENERIC_TIMEZONE=Asia/Kuala_Lumpur
N8N_PUBLIC_URL=https://<sub>.<domain>
EOF
docker compose build && docker compose up -d          # NO local override on the server
```

Then on n8n:
1. Copy the updated `n8n-compose/docker-compose.yml` (with the `code-runner` network) to `/root/n8n-compose/` and run `docker compose up -d n8n`.
2. Import the workflows: copy `n8n/*.json` into `/root/n8n-compose/local-files/import/`, then `docker compose exec n8n n8n import:workflow --separate --input=/files/import/`.
3. Create the three credentials with the same names (server values), and fill the `settings` table.
4. Activate Workflow B with the GitHub Trigger (needs the public HTTPS URL, which the server has).

### 4.4 GitHub on the server: use a GitHub App, not personal tokens
A GitHub App installed on the org, with access to only the client repos and the `memory-*` repos. It gives short-lived tokens, isn't tied to one person, and handles the webhook for Workflow B. For v1 you can keep per-client fine-grained tokens in `clients.json` (owned by a service account, not you personally); the App is the clean long-term option.

### 4.5 Smoke test on the server
1. `docker compose ps`: all services `healthy`/`running`.
2. `docker exec <n8n container> wget -qO- http://runner:8000/health`
3. Allowlist: `docker compose exec runner curl -sI https://example.com` is refused.
4. Ping stage through n8n (Step 7 check).
5. Dummy run through all gates (Step 10 check), then 1 golden-set spec.

### 4.6 Upgrades and rollback
- **New playbook/prompt version:** change on the laptop → golden set → tag `v1.1.0` → on the server `git fetch && git checkout v1.1.0`, set `FRAMEWORK_VERSION=v1.1.0` in `.env`, `docker compose build && docker compose up -d`.
- **Rollback:** set `FRAMEWORK_VERSION` back to the old tag (its image is still on the host) and run `docker compose up -d`.
- **Claude Code / Odoo / n8n versions:** change the pin in one PR, re-run the golden set, then deploy. Never use `latest`.
- Don't deploy while a run is mid-stage: check the `runs` table first. A restart marks running stages as failed, and n8n gets the failure callback.

---

## Part 5. Operating it

| Topic | Practice |
|---|---|
| **Backups** | `n8n_data` volume of n8n-compose (workflows, credentials, data tables, **encryption key**): already part of your n8n backup. `secrets/` + `clients.json` → company password manager. Code and memory are in GitHub. `work_data`, `claude_data` and `test_db` are throwaway: no backup. |
| **Disk** | log rotation (Step 5), `/close` per run, nightly workspace sweep, `docker image prune` after upgrades |
| **Monitoring** | healthchecks + n8n error workflow email; weekly look at the `runs` table: Gate 2 first-pass rate, attempts, cost |
| **Cost** | `--max-budget-usd` per stage + a monthly limit on the Console key |
| **Access** | only admins can SSH to the server; `docker` group = root access, so keep it small |
| **Client offboarding** | remove the client from `clients.json`, revoke its token, archive or delete `memory-<client>` if the contract requires |
| **n8n database** | your n8n uses SQLite. Long Wait executions work there, but for production n8n recommends **PostgreSQL**. Plan it as a separate change to `n8n-compose` (it affects your SAP UAT workflows too). |

---

## Part 6. Gotchas checked on this laptop

| # | Issue | Fix |
|---|---|---|
| 1 | The doc's `--json-schema contract/result.schema.json` uses a path, but the flag takes JSON text (Claude Code 2.1.331 `--help`) | pass the file's contents |
| 2 | `--bare` ignores the OAuth login your UAT runners use | `ANTHROPIC_API_KEY` from a secret |
| 3 | A separate Odoo container would need the Docker socket in the runner | runner based on the `odoo:20.0` image |
| 4 | Resume URLs carry the public n8n address | runner swaps `N8N_PUBLIC_URL` → `N8N_INTERNAL_URL`, and only calls our own n8n |
| 5 | GitHub can't reach a laptop | Gate 3 form locally, GitHub Trigger on the server |
| 6 | A crashed stage never calls back | callback in `finally:` |
| 7 | Published ports don't work on an `internal` network | Mailpit is also on `internet` (local only) |
| 8 | CRLF from Windows breaks shell scripts | `.gitattributes` |
| 9 | `pre-commit` and `npm` can't download at run time behind the allowlist | everything installed at image build |
| 10 | `docker-compose.yml` on Windows and Linux must be identical | only relative paths, named volumes and `.env` values; no `C:\` or `/root` paths inside it |
