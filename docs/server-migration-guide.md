# Moving code-automation to the server (Lenovo mini PC)

Written 2026-12-29, Phase 1 added 2026-12-30, server state added 2026-12-31. Status: **a teammate has set up the server; both stacks run and one
live run finished there.** Two things still have to be fixed and some checked: see [State on 2026-12-31](#state-on-2026-12-31).

This guide holds no password, token or key. Never write one into it.

> **Rule 1: analyse first, every time.** What is written here was true on the date it names. Before anything is changed, do
> Phase 0 again on the repository, the laptop and the server, and compare. Where reality differs, reality counts:
> update this guide first, then migrate.
>
> **Rule 2: ask before each phase that changes the server.** Analysing never gives permission to change something.

## Contents

- [Overview](#overview)
- [Files and folders on the server](#files-and-folders-on-the-server)
- [State on 2026-12-31](#state-on-2026-12-31)
- [What was found on 2026-12-29](#what-was-found-on-2026-12-29)
- [Decisions the user has to make](#decisions-the-user-has-to-make)
- [Phase 0: analyse everything again](#phase-0-analyse-everything-again)
- [Phase 1: test on the server's n8n version (laptop)](#phase-1-test-on-the-servers-n8n-version-laptop)
- [Phase 2: release a version (laptop)](#phase-2-release-a-version-laptop)
- [Phase 3: prepare the mini PC](#phase-3-prepare-the-mini-pc)
- [Phase 4: back up and update the server's n8n](#phase-4-back-up-and-update-the-servers-n8n)
- [Phase 5: install the runner](#phase-5-install-the-runner)
- [Phase 6: deploy the workflows](#phase-6-deploy-the-workflows)
- [Phase 7: test on the server](#phase-7-test-on-the-server)
- [Phase 8: start real use](#phase-8-start-real-use)
- [Going back](#going-back)
- [Add the map of a client's system](#add-the-map-of-a-clients-system)
- [Update to the version of 2027-01-01](#update-to-the-version-of-2027-01-01)
- [Later updates and backups](#later-updates-and-backups)
- [What was tested and what was not](#what-was-tested-and-what-was-not)

## Overview

Two Docker stacks run on the mini PC. They share one private network, `code-runner`.

| Stack | Folder on the server | Holds |
|---|---|---|
| `n8n-docker` (exists) | `C:\Users\Torchminds\n8n-docker` | n8n, and cloudflared for the public address |
| `code-automation` (new) | `C:\Users\Torchminds\code-automation` | runner, two Odoo sandboxes, test database, OCA library, egress proxy |

**How things move**

| Item | How it gets to the server |
|---|---|
| Code, prompts, playbooks | `git clone` at a tag |
| Workflows, data tables | `n8n/deploy.py --target server` |
| Settings, clients | Entered on the server (`ca_settings`, the Add a client form) |
| Secrets, GitHub App | New ones, made for the server |
| Client memory and code | Already in GitHub, nothing to move |
| Test runs, laptop n8n database, laptop Docker volumes | **Not moved** |

Never copy the laptop's n8n database, and never export workflows from the laptop's canvas. The server build is different:
it has other credential IDs and no test mode on the form.

## Files and folders on the server

One folder per stack, side by side, and backups outside both:

```
C:\Users\Torchminds\
├─ .wslconfig                         memory for Docker (Phase 3)
│
├─ n8n-docker\                        STACK 1: n8n and its public address
│  ├─ docker-compose.yml              no secret in it
│  └─ .env                            SECRET: N8N_ENCRYPTION_KEY, TUNNEL_TOKEN
│
├─ code-automation\                   STACK 2: the framework, a git clone at a tag (v1.2.0)
│  ├─ docker-compose.yml              from Git, never edited here
│  ├─ .env                            version, time zone, public address; no secret
│  ├─ secrets\                        SECRET, never in Git
│  │  ├─ claude_credential            the server's own Claude token
│  │  ├─ runner_token                 shared with the n8n credential "Code runner"
│  │  ├─ odoo_test_db_password
│  │  ├─ n8n_api_key                  made by the owner in the server's n8n
│  │  ├─ ca_api_token                 made by deploy.py
│  │  ├─ ca_admin_token               made by deploy.py
│  │  ├─ github-app\                  the server's own app: app.json, private-key.pem, webhook-secret
│  │  └─ odoo-enterprise\             empty, or token (only for Enterprise clients)
│  ├─ system-maps\<client>\         CLIENT DATA, never in Git: copied by hand (system-maps\README.md); optional
│  └─ runner\  n8n\  adapters\  playbooks\  egress\  scripts\ ...     from Git, never edited here
│
└─ backups\                           SECRET: holds client data and keys
   ├─ n8n-docker-before-ca\           the whole old n8n folder (Phase 4); kept until Phase 8 is done
   └─ n8n\                            n8n-data-2027-01-15.tgz ...: the regular backups
```

`n8n-docker\n8n_data`, the old database folder, stays next to the compose file until Phase 8 is done, then it goes.

**Data that is not in a folder.** It lives in Docker volumes. Do not look for it in File Explorer, and never change it by hand:

| Volume | Holds | Backup |
|---|---|---|
| `n8n-docker_n8n_data` | Workflows, credentials, run records, uploaded documents | **Yes, regularly** |
| `code-automation_work_data` | Workspaces of the runs, kept 30 days | No |
| `code-automation_claude_data` | Claude's sessions | No |
| `code-automation_odoo_test_db` | Throwaway test databases | No |
| `code-automation_refs` | The OCA library, downloaded again when missing | No |

**Rules**

1. **Change nothing inside `code-automation` by hand** except `.env`, `secrets\` and `system-maps\`. Every other change is made on the laptop, tested,
   tagged, and fetched. `git status` on the server must always be clean.
2. **A secret is only in `.env` of `n8n-docker`, in `secrets\`, and in the password manager.** Not in a compose file, on the desktop,
   in Downloads or in a chat.
3. **Keep the folder names.** With `name:` in both compose files the volumes no longer depend on them, but the commands in this guide do.
4. **Backups never go inside a stack's folder**, and a copy goes to another machine: a broken disk takes this PC's backups with it.
5. **One stack, one folder.** Another system later gets its own folder next to these, never inside them.
6. **Not on the server:** `docker-compose.local.yml` comes with the clone but is never used there; `config\clients.json`, test reports,
   evidence, `BUILD-GUIDE.md`, `tmp-*` folders and the laptop's `secrets\` stay on the laptop.

**Why under `C:\Users\Torchminds`:** n8n is there already, so nothing has to move, and Windows lets only this user and administrators
read it. Do not put these folders in Documents, Desktop or OneDrive: a sync would copy the secrets to the cloud.

## State on 2026-12-31

Seen on the server between 10:24 and 10:30, only by reading, while a live run was building. This replaces the tables of 2026-12-29 below
where they differ; those stay as the record of the state before the setup.

| Phase | State | Seen |
|---|---|---|
| 2: release | Not done | No new tag. The server runs commit `4ed27cc`, which is GitHub's `main`; `FRAMEWORK_VERSION=4ed27cc` |
| 3: mini PC | Done | Git, Python 3.13.17, `.wslconfig` with 24 GB (Docker has 23.5 GiB). Windows Update's active hours not looked at |
| 4: n8n | Done, except the new tunnel token | The compose file of Phase 4, n8n 3.7.4, cloudflared 2026.12.2, volume `n8n-docker_n8n_data`, network `code-runner` (internal), the same encryption key as before. The public address answers |
| 5: runner | Done | All six services up; n8n reaches the runner; `git status` clean. The server's own GitHub App is on selected repositories, with the right webhook address. The self-test was not run again |
| 6: workflows | Done; `deploy.py` needs the version of 2026-12-31 (see below) | The six workflows are published and equal to the repository, apart from the client list in the intake form, which is meant to differ. The old six are archived. Tables and settings are complete; the only client is `test-client` |
| 7: tests | Partly done | A free run (`sim-pass`) and a live run (USD 4.81, 25 agent minutes) passed all five gates; the merge of the live run was seen on GitHub. A second live run was building. The PC restart is not tested |
| 8: real use | Not started | No real client. The daily backup is already set up |

### To fix

- [ ] **New tunnel token.** The token in `.env` is still the one from the old compose file. Replace it in Cloudflare, put the new one in
  `n8n-docker\.env`, and run `docker compose up -d`. The public address is offline for a moment, so not while someone answers a gate
- [ ] **n8n API key.** The key in `secrets\n8n_api_key` belongs to `user1`, a Member, and n8n lets only owners and admins list credentials
  (403), so `deploy.py` stopped there, before the workflows. Repaired in `deploy.py` on 2026-12-31: it lists them with the n8n CLI, so the
  key can stay. Tested on the laptop with a simulated Member key, in check mode. Still to do on the server: fetch this version, then
  `deploy.py --check` must run to its last line. A completely new workflow or credential may still need the owner once

### To check or decide

- [ ] **PC restart** (Phase 7, step 3). Windows last started on 2026-12-28, before the setup. Docker Desktop starts at sign-in and there is no
  automatic sign-in, so n8n stays offline until someone signs in
- [ ] **Backup at 03:00.** It stops n8n for about 35 seconds at the minute in which CA – scheduler starts the OCA update on Mondays, so that
  update could be missed (not observed, only possible). Another time, such as 03:30, avoids it
- [ ] **A copy of the backups on another machine.** Only the ones on the server's own disk were seen
- [ ] **Admins.** `admin_emails` has two addresses, one on `tomobot.com`; `email_domains` has only `torchminds.com`. Admin emails go to both, so
  both must be real mailboxes. An address on `tomobot.com` cannot be typed as *Your company email* on a form
- [ ] **The GitHub repository is public.** Decide whether it should be. When it is private, the server needs a GitHub sign-in to fetch
- [ ] **A tag** for the version that runs, and the same tag in `FRAMEWORK_VERSION`
- [ ] **Old copies** in `Downloads` on the server (`code-automation`, `code-automation.zip`, `create-github-app.html`): delete them when nobody needs them

### Not seen

The credentials in n8n (the API key may not list them), Cloudflare's settings (Access, Rocket Loader) and the mailboxes. The finished runs
suggest that the credentials and the mail server work.

## What was found on 2026-12-29

### Server

| Item | Value |
|---|---|
| Computer | TORCHMINDS-LENOVO-THINKCENTRE-MINIPC, Windows 11 Pro, Windows user `Torchminds` |
| Processor, RAM, disk | i7-11700T (8 cores, 16 threads), 31.7 GB, 869 GB free on C: |
| Docker | 29.10.2, Compose 5.8.1; about 15.5 GB of memory for Docker; no `.wslconfig` |
| Start-up | Docker Desktop starts at sign-in; no automatic Windows sign-in; never sleeps when plugged in |
| Tools | Git not found; `python.exe` only in the Microsoft Store folder (may be only a shortcut) |
| Network, time zone | Wi-Fi; Singapore Standard Time (same time as Kuala Lumpur) |
| Containers | `n8n-docker-n8n-1` (`n8nio/n8n:latest`) and `n8n-docker-cloudflared-1` (`cloudflared:latest`), nothing else |
| Networks, volumes | `n8n-docker_default` only; no named volumes |
| n8n | 3.7.4, SQLite in the Windows folder `n8n_data`, public address `https://tomo-n8n-win.tomobot.com` |
| n8n as `user1` (role Member) | Six old CA workflows of 24 December, with other IDs than the repository's; no credentials, tables or executions visible |
| Not seen | n8n as the owner; the tunnel's settings in Cloudflare |

### Repository and laptop

| Item | Value |
|---|---|
| Laptop n8n | 3.7.4 in the main stack and in `code-automation-test`, both since 2026-12-30 |
| Last tag | `v1.1.0`. It lacks Workflow, Interface and Conversion |
| `main` on the laptop | `d128cf6` on 2026-12-30, the same as on GitHub |
| Server credential IDs | `SERVER_CREDENTIAL_IDS` in `n8n/build_workflows.py`: `caCodeRunnerM001`, `caGateDecisionM1`, `caGateMailM00001` |

### Changes the server's n8n needs

| Now | Problem | Change |
|---|---|---|
| Tunnel token in the compose file | A live secret in a file that gets shared | New token, kept in `.env` |
| `N8N_BASIC_AUTH_*` | Ignored since n8n 1.0; shows a password | Remove; change that password wherever else it is used |
| `:latest` images | The version can change by itself | Fixed versions |
| No `code-runner` network | n8n cannot reach the runner | Add it |
| No time zone | n8n's default is New York, so the 08:00 and Monday 03:00 jobs run at the wrong time | `Asia/Kuala_Lumpur` |
| Encryption key only in `n8n_data\config` | Lost key = all credentials lost | Also in `.env` and the password manager. **The same key, never a new one** |
| Database in a Windows folder | SQLite is slow there and can have lock problems | Named Docker volume |

### n8n 2.48.4 and 3.7.4

The server cannot go back to 2.x: n8n changes its database in one direction only. n8n's list of 3.0 breaking changes was
compared with the six workflows on 2026-12-29, and nothing on it matches what they use: no removed node or helper, and no If
or Switch node with *Always Output Data*. Phase 1 confirmed it on 2026-12-30: all 116 scenarios pass on 3.7.4 with the same workflow files
(`docs/test-report-2026-12-30-n8n-3.7.4.md`). To watch:

- Code nodes stop after 60 seconds (before: 300). `N8N_RUNNERS_TASK_TIMEOUT` changes it. The slowest one here took 0.13 seconds.
- n8n 3 keeps a data encryption key of its own in the database. Always back up the database and `config` together.
- n8n 3 blocks scripts that a proxy adds. Cloudflare's Rocket Loader must be off for this address.
- The workflows work around a Wait timer fault measured on 2.48.4. 3.7.4 still has it, and the workaround works.
- `/healthz` answers while n8n still changes its database. Wait for `/healthz/readiness` before any `n8n import:...` command.
- 3.7.4 calls `WEBHOOK_URL` outdated and wants `N8N_WEBHOOK_URL`. The old name still works.

Sources: [breaking changes](https://docs.n8n.io/changelog/v30-breaking-changes),
[migration report](https://docs.n8n.io/changelog/v30-migration-tool) (only on 2.x: open it on the laptop),
[n8n's own list](https://github.com/n8n-io/n8n/blob/master/packages/cli/BREAKING-CHANGES.md).

## Decisions the user has to make

| Decision | Recommendation |
|---|---|
| When a PC restart leaves n8n offline until someone signs in to Windows | Somebody signs in after each restart. Automatic sign-in is easier but anyone at the PC gets in |
| Which mail server and sender address | A company mailbox made for this, not a person's |
| Who the admins are (`admin_emails`) | At least two people |
| Google Drive copies of the Gate 1 drafts | Off at first; add it after the first good live run |
| How long n8n keeps finished runs, which hold the clients' documents | n8n's default is 14 days (`EXECUTIONS_DATA_MAX_AGE`); agree it with the clients |
| Wi-Fi or cable | Cable |
| Claude credential | Decided on 2026-12-27: subscription token, no API key. Make a separate one for the server |

## Phase 0: analyse everything again

Only reading. Nothing in this phase changes anything.

### Repository

```powershell
git fetch origin
git status -sb
git log --oneline HEAD..origin/main
git tag
git diff v1.1.0..origin/main --stat -- docker-compose.yml .env.example secrets.example n8n/deploy.py egress
```

Then read, in their current version: `docker-compose.yml` (its first lines too), `.env.example`, `secrets.example/README.md`,
`n8n/README.md` (Environments, A real run, Deploy) and `n8n/deploy.py`. Look for a new service, variable, secret, network,
credential, table or allowed website that this guide does not know.

- [ ] All tests are finished, and their reports show no open fault that matters for the server
- [ ] No teammate's change is waiting that should go along

### Server (PowerShell on the mini PC)

```powershell
Get-PSDrive C
docker info --format '{{.NCPU}} CPUs, {{.MemTotal}} bytes, Docker {{.ServerVersion}}'
docker ps -a --format '{{.Names}} | {{.Image}} | {{.Status}}'
docker network ls
docker volume ls
docker compose version
where.exe git
where.exe python
Test-Path $HOME\.wslconfig
```

In `C:\Users\Torchminds\n8n-docker`:

```powershell
docker compose exec n8n n8n --version
docker compose exec cloudflared cloudflared --version
```

Do not use `docker compose config`, `docker inspect` or `Get-Content docker-compose.yml` on a shared screen: they show secrets.

- [ ] n8n is still 3.7.4. If not, use the new version everywhere this guide says 3.7.4, and read its breaking changes
- [ ] The compose file has nothing new that the file in Phase 4 lacks (a service, a variable, a volume)
- [ ] Nobody else uses this n8n, or they know when it will be offline

### n8n on the server (browser, as the owner)

- [ ] Workflows, credentials (names and IDs), data tables and executions, written down
- [ ] Which workflows are published, and whether any of them is not a CA workflow
- [ ] No credential with one of the three server IDs but another purpose

### Cloudflare

- [ ] The tunnel's public hostname points to `http://n8n:5678`. The service name in the compose file must stay `n8n`
- [ ] Cloudflare Access, bot protection and firewall rules let GitHub reach `/webhook/ca/github`
- [ ] Rocket Loader is off for this address

**Write the differences into this guide before going on.**

## Phase 1: test on the server's n8n version (laptop)

**Done on 2026-12-30, except step 8 (the live run).** Instead of steps 2 to 6, the volume `n8n_data` was copied to `n8n_data_v3` with n8n
stopped, and 3.7.4 started on the copy. Logins, API key, credentials and tables stayed. Do it again if the server's version changes.

In `code-automation-test`, never in the main stack: the main laptop n8n also runs the SAP UAT workflows. Wait until no other
test runs there.

1. Bring the test folder up to date with `main` from GitHub.
2. In its `docker-compose.local.yml`, change the n8n image to `docker.n8n.io/n8nio/n8n:3.7.4` and the volume of n8n from
   `n8n_data` to a **new** one, `n8n_data_v3` (also under `volumes:`). The 2.48.4 data stays untouched in the old volume.
3. Keep a copy of `secrets/n8n_api_key`. Start the stack: `python test_stack.py up`.
4. Open `http://127.0.0.1:5680`, create the owner, make an API key, and save it in `secrets/n8n_api_key`.
5. `python test_stack.py deploy` creates the three credentials, the tables and the workflows.
6. Register `pilot` (copied from `config/clients.json`), `test-client` and `test-client-16`.
7. Run both suites, one after the other: `python test_stack.py test`, then `python test_stack.py extra`.
8. One live run with `test-client`. It costs money, so ask the user first.

- [x] Both suites pass on 3.7.4, in both layouts
- [ ] The live run passes every gate
- [x] Each fault is repaired in the repository and tested again (none was found)

To go back to 2.48.4: put the old image, volume name and API key back.

## Phase 2: release a version (laptop)

1. Fetch, read what came in, and merge. Run the checks: `python scripts/ci.py workflows`, and the runner checks (README,
   Automatic checks).
2. If the server's credential IDs have to change, change `SERVER_CREDENTIAL_IDS` now and run `python n8n/build_workflows.py`.
3. Commit, push, and make the tag, for example `v1.2.0`. The user approves each of these.

- [ ] The tag is on GitHub, and the checks of its commit are green

## Phase 3: prepare the mini PC

1. Install Git for Windows and Python 3 (python.org, *Add to PATH*). Open a new PowerShell and check `git --version` and
   `python --version`.
2. Give Docker 24 GB. Create `C:\Users\Torchminds\.wslconfig`:

   ```ini
   [wsl2]
   memory=24GB
   ```

   It counts after Docker Desktop is closed and WSL has restarted. **n8n is offline during that time:**

   ```powershell
   wsl --shutdown
   ```

   Start Docker Desktop again and check with `docker info` that it has about 24 GB.
3. Set Windows Update's active hours, so the PC does not restart during work.

## Phase 4: back up and update the server's n8n

n8n is offline from step 2 to step 7. All commands run in `C:\Users\Torchminds\n8n-docker`.

1. Make a new tunnel token in Cloudflare (Zero Trust, Networks, Tunnels). The old one stops working when it is replaced,
   so do it right before step 2.
2. Stop the stack:

   ```powershell
   docker compose down
   ```

3. Back up the whole folder, database and key together. Do not go on before the copy has been checked:

   ```powershell
   New-Item -ItemType Directory -Force ..\backups\n8n | Out-Null
   Copy-Item -Recurse -Force . ..\backups\n8n-docker-before-ca
   Get-ChildItem ..\backups\n8n-docker-before-ca\n8n_data
   ```

4. Write the existing encryption key into `.env`. This does not show it on the screen:

   ```powershell
   $k = (Get-Content n8n_data\config -Raw | ConvertFrom-Json).encryptionKey
   [IO.File]::WriteAllText("$PWD\.env", "N8N_ENCRYPTION_KEY=$k`nTUNNEL_TOKEN=`n")
   ```

   Open `.env` in Notepad, paste the new tunnel token after `TUNNEL_TOKEN=`, and save. Put both values in the password manager.
5. Replace `docker-compose.yml` with this. Put in the versions found in Phase 0:

   ```yaml
   # n8n and its public address. Secrets are in .env (N8N_ENCRYPTION_KEY, TUNNEL_TOKEN), never in this file.
   # Once per host, before the first start: docker network create --internal code-runner
   name: n8n-docker

   services:
     n8n:
       image: docker.n8n.io/n8nio/n8n:3.7.4        # fixed: change it only after a test on the laptop
       restart: always
       ports:
         - "127.0.0.1:5678:5678"
       environment:
         - N8N_HOST=tomo-n8n-win.tomobot.com
         - N8N_PORT=5678
         - N8N_PROTOCOL=https
         - N8N_PROXY_HOPS=1
         - NODE_ENV=production
         - WEBHOOK_URL=https://tomo-n8n-win.tomobot.com/
         - N8N_EDITOR_BASE_URL=https://tomo-n8n-win.tomobot.com/
         - GENERIC_TIMEZONE=Asia/Kuala_Lumpur
         - TZ=Asia/Kuala_Lumpur
         - N8N_DEFAULT_BINARY_DATA_MODE=filesystem
         - N8N_ENFORCE_SETTINGS_FILE_PERMISSIONS=true
         - N8N_ENCRYPTION_KEY=${N8N_ENCRYPTION_KEY:?set N8N_ENCRYPTION_KEY in .env}
       volumes:
         - n8n_data:/home/node/.n8n
       networks: [default, code-runner]
       healthcheck:
         test: ["CMD", "wget", "--quiet", "--tries=1", "--spider", "http://127.0.0.1:5678/healthz/readiness"]
         interval: 30s
         timeout: 10s
         retries: 3
       logging:
         driver: json-file
         options: { max-size: "20m", max-file: "5" }

     cloudflared:
       image: cloudflare/cloudflared:PUT-THE-VERSION-HERE
       restart: always
       command: tunnel --no-autoupdate run
       environment:
         - TUNNEL_TOKEN=${TUNNEL_TOKEN:?set TUNNEL_TOKEN in .env}
       depends_on:
         - n8n
       logging:
         driver: json-file
         options: { max-size: "20m", max-file: "5" }

   volumes:
     n8n_data:

   networks:
     code-runner:            # shared with the code-automation stack; no internet access
       external: true
       name: code-runner
   ```

6. Create the network and the empty volume, then copy the data into it. **Without the copy, n8n starts empty:**

   ```powershell
   docker network create --internal code-runner
   docker compose create n8n
   docker run --rm --user root --entrypoint sh -v "${PWD}\n8n_data:/from:ro" -v n8n-docker_n8n_data:/to docker.n8n.io/n8nio/n8n:3.7.4 -c "cp -a /from/. /to/ && chown -R node:node /to && chmod -R go-rwx /to && chmod 600 /to/config && ls -la /to"
   ```

   The list must show `config`, `database.sqlite` and `storage`.
7. Start it:

   ```powershell
   docker compose up -d
   docker compose ps
   docker compose logs n8n --tail 50
   ```

- [ ] n8n is healthy, and the log has no error about the encryption key
- [ ] Your login works at the public address, and everything written down in Phase 0 is still there
- [ ] The Windows folder `n8n_data` is no longer used. Keep it until Phase 8 is done

## Phase 5: install the runner

1. Clone at the tag (the repository is private: sign in to GitHub when asked):

   ```powershell
   cd C:\Users\Torchminds
   git clone --branch v1.2.0 https://github.com/sxt-torchminds/code-automation.git
   cd code-automation
   ```

2. Copy `.env.example` to `.env` and set these. No slash at the end of the address:

   ```
   FRAMEWORK_VERSION=v1.2.0
   GENERIC_TIMEZONE=Asia/Kuala_Lumpur
   N8N_PUBLIC_URL=https://tomo-n8n-win.tomobot.com
   ```

3. Make the two random secrets. Existing files stay as they are, and nothing is shown:

   ```powershell
   python -c "import secrets, pathlib; p = pathlib.Path('secrets'); p.mkdir(exist_ok=True); [(p / n).write_text(secrets.token_urlsafe(32)) for n in ('runner_token', 'odoo_test_db_password') if not (p / n).exists()]"
   ```

4. Save the server's own Claude token in `secrets\claude_credential` with Notepad: one line, no file ending `.txt`.
   `claude setup-token` makes one.
5. Create the server's own GitHub App. The laptop's app stays with the laptop, because an app has only one webhook address:

   ```powershell
   pip install cryptography
   python scripts/github_app_setup.py create
   ```

   It opens the browser and sets the webhook from `N8N_PUBLIC_URL`. The name must be new on GitHub. Add `--public` if a client's
   repositories belong to another GitHub account. Install the app on the code and memory repository of `test-client` only, for now.
6. Start **without** `docker-compose.local.yml`, which is only for the laptop:

   ```powershell
   docker compose up -d --build
   docker compose ps
   docker compose exec runner python3 /runner/app.py selftest
   python scripts/github_app_setup.py status
   ```

- [ ] Every service is running or healthy
- [ ] Every part of the self-test says `"ok": true`. It makes one tiny real Claude call, below USD 0.01
- [ ] n8n reaches the runner:

  ```powershell
  docker exec n8n-docker-n8n-1 wget -qO- http://runner:8000/health
  ```

## Phase 6: deploy the workflows

1. Archive the six old CA workflows of 24 December (they belong to `user1`). `deploy.py` does not replace them, because
   their IDs are different, and two published sets would want the same web addresses. The user confirms this first.
2. As the **owner** in n8n: Settings, n8n API, create a key. Save it in `secrets\n8n_api_key`. A key of `user1` may not see the
   deployed workflows. Choose no expiry, or note the date: the workflows use this key too.
3. Create the three credentials with the IDs the repository expects. Save this as `tmp-credentials.py` in the
   `code-automation` folder, run `python tmp-credentials.py`, then delete it:

   ```python
   """Creates Code runner, Gate decision and Gate mail in the server's n8n. Shows no value. Existing ones stay."""
   import json, secrets, subprocess, sys, urllib.request
   sys.path.insert(0, "n8n")
   import build_workflows as B

   N8N, CONTAINER = "http://127.0.0.1:5678", "n8n-docker-n8n-1"
   read = lambda name: open(f"secrets/{name}", encoding="utf-8-sig").read().strip()
   req = urllib.request.Request(f"{N8N}/api/v1/credentials?limit=250", headers={"X-N8N-API-KEY": read("n8n_api_key")})
   have = {c["id"] for c in json.load(urllib.request.urlopen(req, timeout=30))["data"]}
   values = {"Code runner": {"name": B.HEADERS["Code runner"], "value": read("runner_token")},
             "Gate decision": {"name": B.HEADERS["Gate decision"], "value": secrets.token_urlsafe(32)},
             "Gate mail": {"host": "", "port": 465, "secure": True, "user": "", "password": ""}}   # filled in n8n, step 4
   new = [{"id": c["id"], "name": c["name"], "type": kind, "data": values[c["name"]]}
          for cred in (B.CODE_RUNNER, B.GATE_DECISION, B.GATE_MAIL)
          for kind, c in B.for_target(cred, "server").items() if c["id"] not in have]
   if new:
       subprocess.run(["docker", "exec", "-i", CONTAINER, "sh", "-c", "umask 077; f=$(mktemp); cat > $f; "
                       "n8n import:credentials --input=$f; r=$?; rm -f $f; exit $r"], input=json.dumps(new).encode(), check=True)
   print("Created: " + (", ".join(c["name"] for c in new) or "nothing, all three exist"))
   ```

4. In n8n, open **Gate mail** and enter the mail server, port, user and password.
5. Check, read the output, then deploy:

   ```powershell
   python n8n/deploy.py --target server --url http://127.0.0.1:5678 --container n8n-docker-n8n-1 --check
   python n8n/deploy.py --target server --url http://127.0.0.1:5678 --container n8n-docker-n8n-1
   ```

6. In n8n, Data tables, `ca_settings`, change the one row. `deploy.py` fills in test addresses and the local address:

   | Column | Value |
   |---|---|
   | `n8n_url` | `https://tomo-n8n-win.tomobot.com`. **If this is wrong, every link in every email is broken** |
   | `sender_email` | The address `Gate mail` may send from |
   | `admin_emails` | The admins, separated by commas; also the n8n logins that may use the client forms |
   | `email_domains` | The company's email domains |
   | `max_run_cost_usd` | The cost limit of a run (default 350) |

7. Open `/form/ca-add-client` as an admin and add `test-client` first.

- [ ] Six CA workflows are published, and the old six are archived
- [ ] The *Client added* email arrives in a real mailbox

## Phase 7: test on the server

**Every run started from the server's form is live and costs money.** The Intake API is live too when `mode` is missing.
The test suites are for the laptop only (they need Mailpit).

1. A free run with sample results. Put your own address in `requested_by`:

   ```powershell
   $t = (Get-Content secrets\ca_api_token -Raw).Trim()
   $doc = [Convert]::ToBase64String([IO.File]::ReadAllBytes("$PWD\templates\examples\FS-SAL-07-credit-limit.md"))
   $body = @{ client = 'test-client'; project = 'Migration smoke test'; category = 'enhancement'; priority = 'normal'
     mode = 'sim-pass'; requested_by = 'YOUR-ADDRESS'
     documents = @(@{ kind = 'FS'; name = 'FS-SAL-07.md'; media_type = 'text/markdown'; content_base64 = $doc }) } | ConvertTo-Json -Depth 5
   Invoke-RestMethod -Method Post -Uri http://127.0.0.1:5678/webhook/ca/runs -Headers @{ 'X-CA-Token' = $t } -ContentType 'application/json' -Body $body
   ```

2. Answer each gate from the emails, on a phone or another PC too, so that the public address is tested.
3. Restart the PC once, sign in, and check that both stacks come back by themselves.
4. One live run with `test-client`. The user approves it first.

- [ ] The free run ends as done; every email arrived and every link opened
- [ ] `ca_runs` and `ca_run_events` have the run, with the right local time
- [ ] The intake form opens for a normal member such as `user1`
- [ ] GitHub, the app's settings, Advanced: the webhook deliveries are answered with 200
- [ ] The live run passes every gate, and Gate 3 reacts to the merge at once, not after 10 to 20 minutes

## Phase 8: start real use

1. Install the server's GitHub App on each real client's repositories, then add the client with the form.
2. Remove the laptop's app from the real clients' repositories, so that only the server works on them.
3. Set up the regular backup (below), and test once that it can be read.
4. After about two weeks without trouble: the user decides whether the old `n8n_data` folder and the backup of Phase 4 may go.
5. Delete old copies of the compose file that hold the token or password (for example in Downloads).
6. Change the status at the top of this guide, and write down what was different.

## Going back

| What fails | What to do |
|---|---|
| Phase 4: n8n does not start or is empty | `docker compose down`, put the backed-up `docker-compose.yml` back (with the **new** tunnel token), `docker compose up -d`. It uses the untouched Windows folder `n8n_data` again |
| Phase 5: the runner | `docker compose down` in `code-automation`. n8n goes on without it |
| Phase 6: the workflows | Unpublish the six CA workflows. The tables may stay |
| After real use has begun | Stop new runs first. Going back to the backup of Phase 4 loses every run since then |

Never start n8n with an older version than the one that last used the database.

## Add the map of a client's system

Written and tested on the laptop on 2026-12-31. **Not done on the server.** A map tells the agent which modules a client really runs and what they
override (`system-maps\README.md`). It needs the version of the framework that can read maps, and a restart of the runner.

Since 2027-01-01 the map is in GitHub's `main`, together with pull requests 8, 9 and 10. The branch `system-map-2026-12-31` is no longer needed. On a server
that runs an older version, do [Update to the version of 2027-01-01](#update-to-the-version-of-2027-01-01) first, then only steps 2 to 4 below.

**Before you start:** no run is at work, and nothing is being built. The runner restarts in step 3, and that interrupts a stage. In
`C:\Users\Torchminds\code-automation`:

```powershell
docker compose exec runner curl -s http://localhost:8000/health
```

It must say `"running": 0, "queued": 0`. Write down the version in `.env` (`FRAMEWORK_VERSION`): it is the way back.

1. Fetch the version. `git status` must be clean first:

   ```powershell
   git status
   git fetch origin
   git checkout --detach origin/main
   git log -1 --oneline
   ```

2. Copy the map. Unzip the package somewhere else, then copy **the content** of the folder that holds `odoo-map` to `system-maps\<client>\`, where
   `<client>` is the client's key in n8n. This file must exist afterwards: `system-maps\<client>\odoo-map\odoo-index.json`. `git status` stays clean.
3. In `.env`, set `FRAMEWORK_VERSION` to the short commit that step 1 showed. Then, without `docker-compose.local.yml`:

   ```powershell
   docker compose up -d --build
   docker compose ps
   docker compose exec runner python3 /runner/app.py selftest
   ```

   Every part says `"ok": true`, and `system_maps` names the client, its release and the number of modules.
4. Ask the map something. This costs nothing:

   ```powershell
   docker compose exec runner python3 /runner/adapters/odoo/odoo_index.py method sale.order action_confirm --release-dir /system-maps/<client>/odoo-map
   ```

**Do not follow the package's own steps** (a folder `odoo-map` next to the compose file, `setup_odoo_map.py --make-key`). They tell every client's runs
about this client, and the key they make cannot work: the runner has no SSH, and only HTTPS gets out.

- **n8n:** the map itself needs nothing there. The version of 2027-01-01 has new workflows (see its section).
- **When a run uses it:** only when a client with exactly this key, and with the Odoo version of the map, is added in n8n. Until then the map lies there
  unused, and every other client's runs are as before.
- **Way back:** `git checkout --detach <old commit>`, the old `FRAMEWORK_VERSION` in `.env`, `docker compose up -d`. The old images are still there under
  their version. To stop using only the map, take its folder away; no restart is needed.

## Update to the version of 2027-01-01

Tested on the laptop, not done on the server. New: the review answers the playbook checklist (Gate 3 and the run report show it), Gate 4 lists what a person must
check, and the Workflow playbook says more about messages and amounts. **The runner and the workflows both change**, so do all steps. The compose file, `.env` (apart from
the version), the secrets, the data tables and the settings stay as they are.

**Before you start:** no run is at work or waiting at a gate (n8n, Executions), and nothing is being built:

```powershell
cd C:\Users\Torchminds\code-automation
docker compose exec runner curl -s http://localhost:8000/health
git log -1 --oneline
```

It must say `"running": 0, "queued": 0`. Write down the commit: it is the way back. Make a backup of n8n ([below](#later-updates-and-backups)).

1. Fetch the version. `git status` must be clean first:

   ```powershell
   git status
   git fetch origin
   git checkout --detach origin/main
   git log -1 --oneline
   ```

2. In `.env`, set `FRAMEWORK_VERSION` to the short commit that step 1 showed. Then, without `docker-compose.local.yml`:

   ```powershell
   docker compose up -d --build
   docker compose ps
   docker compose exec runner python3 /runner/app.py selftest
   ```

   Every part of the self-test says `"ok": true`. It asks Claude one short question (about USD 0.02).
3. The workflows. First only look, then deploy:

   ```powershell
   python n8n/deploy.py --target server --url http://127.0.0.1:5678 --container n8n-docker-n8n-1 --check
   python n8n/deploy.py --target server --url http://127.0.0.1:5678 --container n8n-docker-n8n-1
   ```

   The last line is `Done.` It refuses while a run waits in CA – code run: let that run end first, and do not use `--force`.
4. A free run with sample results (Phase 7, step 1). Gate 3 shows *Playbook checklist of the review*, and Gate 4 shows *A person must check*.

**Way back:** `git checkout --detach <old commit>`, the old `FRAMEWORK_VERSION` in `.env`, `docker compose up -d`, then `deploy.py` again. The old images are still there
under their version.

## Later updates and backups

**A new version of the framework:** test on the laptop, tag, then on the server, with no run at work or waiting:
back up, `git fetch --tags`, `git checkout <tag>`, set `FRAMEWORK_VERSION`, `docker compose up -d --build`, self-test,
`deploy.py --check`, `deploy.py`. `deploy.py` refuses to replace CA – code run while a run waits in it; do not use `--force`.

**A new version of n8n:** first Phase 1 with that version, then a backup, then change the image.

**The daily backup** (seen on 2026-12-31): the Windows task *n8n daily backup* runs `C:\Users\Torchminds\backups\backup_n8n.py` at 03:00. It waits
up to one hour until no workflow and no AI step is running, stops n8n for about 35 seconds, copies the volume to `backups\n8n\n8n-data-<date>.tgz`,
checks the database in the file and keeps the newest 30. The result is in `backups\n8n\backup-log.txt`; look at it now and then.

**Backup of n8n by hand**, in `C:\Users\Torchminds\n8n-docker`, with n8n stopped for a moment so the database is complete:

```powershell
docker compose stop n8n
docker run --rm --user root --entrypoint sh -v n8n-docker_n8n_data:/from:ro -v "$HOME\backups\n8n:/to" docker.n8n.io/n8nio/n8n:3.7.4 -c "tar czf /to/n8n-data-$(Get-Date -Format yyyy-MM-dd).tgz -C /from ."
docker compose start n8n
```

The file gets today's date in its name; a second backup on the same day replaces the first. Keep a copy on another machine. It holds client data and the encryption key, so protect it.
The secrets of both stacks belong in the password manager. The runner's volumes need no backup.

## What was tested and what was not

**On the server**, see [State on 2026-12-31](#state-on-2026-12-31). The workflows and `deploy.py` (laptop build) passed on n8n 3.7.4 on the laptop on 2026-12-30.

Tried on the laptop on 2026-12-29, with made-up data, throwaway names and n8n's 2.48.4 image:

| Part | Result |
|---|---|
| The compose file of Phase 4 | Valid; it refuses to start when a value in `.env` is missing |
| Copying the encryption key into `.env` | Correct, and without the hidden mark at the start of the file that breaks it |
| Backup of the folder, copy into the volume, backup of the volume | All files arrive, with the right owner and rights |
| The random secrets of Phase 5 | Created |
| `tmp-credentials.py` | Dry run without n8n: it makes only the missing credentials, with the server's IDs |
| The test request of Phase 7 | Built correctly, but not sent |
| n8n reaches the runner over `code-runner` | Works on the laptop's main stack |

Not tried on the laptop: everything on GitHub, Cloudflare and the mail server, the `.wslconfig` change, and `deploy.py --target server` against a
real n8n. The server's setup has since used them; the open points are in the state of 2026-12-31.
