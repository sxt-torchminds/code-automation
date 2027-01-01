# code-automation

A framework that turns an approved specification (FS and TS) into tested, reviewed code for Odoo, and later SAP.
n8n runs the process, Claude Code does the engineering in a Docker "runner", and people approve at fixed gates.

> Status: version 1 under construction (Odoo 16.0 and 20.0, Community and Enterprise; Enhancements, Reports,
> Forms, Workflows, Interfaces and Conversions; one pilot client).

## Odoo versions and editions

Each client is registered with its Odoo version (16.0 or 20.0) and edition (Community or Enterprise). Everything a run
uses follows that version:

| | Odoo 20.0 | Odoo 16.0 |
|---|---|---|
| Odoo source the agent reads | the runner image (official `odoo:20.0`) | `/opt/odoo/16.0/odoo` in the runner image, from the official `odoo:16.0` |
| Gate 2 (install, tests, coverage) | `odoo-check` sandbox, official `odoo:20.0` | `odoo-check-16` sandbox, official `odoo:16.0` |
| OCA library | `/refs/oca-20.0/` (branch `20.0`) | `/refs/oca-16.0/` (branch `16.0`) |
| Odoo Enterprise (optional) | `/refs/enterprise-20.0/` | `/refs/enterprise-16.0/` |
| Rules in the agent's `CLAUDE.md` | `<list>`, `invisible="..."`, `security/ir.access.csv`, `self.env._` | `<tree>`, `attrs`/`states`, `security/ir.model.access.csv`, `from odoo import _` |

Both images are pinned by digest. Gate 2 reports which Odoo it ran on, and the runner refuses the result if that is not
the client's version.

**Enterprise.** Odoo Enterprise is private and licensed, so it is fetched only when the company gives a read-only
GitHub token (`secrets/odoo-enterprise/token`, see `secrets.example/README.md`); only the `oca-sync` service reads it.
With it, an Enterprise client's modules may depend on Enterprise modules, and Gate 2 installs them as in production.
Without it, Enterprise clients are built and checked with Community only, and the agent, Gate 2 and the *Client added*
email say so. A Community client is never allowed to depend on an Enterprise module.

**Odoo 16.0 support.** Odoo S.A. supports the three latest versions; 16.0 is past that window and its official Docker
image (Debian 11) is no longer updated. The 16.0 sandbox has no internet and holds no secret, but plan the client's
move to a supported version.

## How a run works

1. **Intake:** a form in n8n (or the Intake API) with your company email, the client, project name, category, priority and the FS (TS, BRS optional). The run starts from the client's default branch.
   You may also give the **module name** (its technical name in Odoo, for example `tm_sale_credit_limit`). Left empty, the agent chooses one.
2. **Analyse:** the agent checks the spec and asks questions; the person who submitted the run (the submitter) answers them by email.
3. **Gate 1 (human):** the submitter approves the technical spec and acceptance criteria (each requirement of the document without a criterion is listed with the reason, and so is each point of the playbook that does not apply or has no answer), asks for changes or rejects it, and confirms the category (the requester's choice, or the agent's suggestion when the requester was not sure).
4. **Build:** failing tests first (the runner proves that they fail, and commits them), then code until they pass.
5. **Gate 2 (automatic):** lint (OCA's rules), dependencies, install, tests, coverage, no core changes, no secret in the change, and a test that ran for every acceptance criterion.
   When the client has the module already: its version, with data in it, is upgraded to the new one, and the client's modules that depend on it are tested. Also the tests of standard Odoo that the approved spec names.
   Nothing goes to review until all pass. When a check still fails, the submitter decides: try again with a note (at most two more builds), or stop.
6. **Review:** a second agent reviews the change and opens a pull request, with a table from every requirement to its criteria, tests and code.
   When the module's licence may not fit one of its dependencies (LGPL-3 on an AGPL-3 OCA module), Gate 1, the pull request, Gate 3 and the report say so; a person decides.
7. **Gate 3 (human, in GitHub):** a developer other than the submitter approves the pull request in a GitHub review and merges it; GitHub tells n8n. A merge without an approval, or of another commit than Gate 2 checked, is reported to the admins at once.
8. **Gate 4 (human):** the submitter records the UAT result and the release (can be switched off). The page lists what a person must check.
9. **Retro:** as-built TS, release notes and proposed lessons. The runner adds what a deployment needs: version, install or upgrade, new Python packages, new user groups.
10. **Gate 5 (human):** the submitter keeps, edits or rejects each lesson and can add one; these go to the client's memory repo. Lessons are
    filed per client or per project: no client's run ever reads another client's memory.
11. **Remember:** the runner files the kept lessons and the as-built specification, with the release notes and what a deployment needs, in the client's memory repo; the specification also when no lesson is kept.

The admins get copies of the start, end, cost limit, retry, failed Gate 2 and reminder emails, without links (`n8n/README.md`, "Who gets
which email").

Every step is recorded in n8n data tables (`ca_runs`, `ca_run_events`, `ca_memory_decisions`). See `n8n/README.md`.

## OCA modules

[OCA](https://github.com/OCA) publishes free Odoo modules. The framework uses them in two separate ways:

- **Reference (read).** One shared, read-only copy of OCA repositories per Odoo version, on that version's branch, at
  `/refs/oca-<version>/<repo>/` (Docker volume `refs`), with `manifest.json` naming the commit of each. The `oca-sync` service is the only one that
  writes it: at start-up, when a client or a Gate 1 decision needs a new repository, and every Monday (CA – scheduler).
  Python packages that OCA modules need are reported, never installed.
- **Dependency (install).** Each client lists the OCA repositories it runs in production, each fixed at one commit
  (`oca_repos` in `ca_clients`). Every run reads, installs and tests exactly these commits, so a change is tested against what
  the client runs, and nothing moves in the middle of a run. The weekly update of the library never moves them.
  The agent may read only those, and the client's modules may depend only on standard Odoo, the client's own repository
  and those OCA modules. Gate 2 installs them with the module and fails any other dependency with a clear message.

**Adding OCA repositories for a client:** on the *Add a client* form, or later with the *Change a client's OCA
repositories* form (admins; the API action `set_oca`). A new repository is fixed at its current commit, or at the one production
runs when you type it: `partner-contact@<full commit>` (`git rev-parse HEAD` in its folder there). Each repository is checked on GitHub (it exists under OCA and
has a branch for the client's Odoo version, with that commit on it) before it is saved, and the library fetches it at once. During a run the agent may also propose a
repository the client does not run; the submitter decides at Gate 1 (*Add to the client* or *Do not add*). A client
without OCA repositories works exactly as before.

**Moving them to other commits:** only with the *Update a client's OCA versions* form (admins; `update_oca`). Old and new
commit are logged (`ca_client_events`) and emailed. Update production to the same commits. Details: `runner/README.md` ("OCA") and `n8n/README.md` ("OCA").

## Repository layout

| Folder | Holds |
|---|---|
| `playbooks/` | Instructions for the agent, one folder per category of work |
| `adapters/` | System-specific scripts and rules (Odoo first, SAP later), including the Gate 2 checks |
| `contract/` | The message formats between n8n and the runner |
| `templates/` | Blank FS, TS and run request templates |
| `runner/` | The Docker service that runs Claude Code for each stage |
| `egress/` | The proxy that limits which internet sites the runner can reach |
| `n8n/` | The n8n workflows (generated by code), their deploy script and end-to-end tests |
| `scripts/` | `github_app_setup.py`: creates the GitHub App and saves its key (see "GitHub App"). `ci.py`: the automatic checks (see "Automatic checks") |
| `.github/workflows/` | When GitHub runs the automatic checks |
| `system-maps/` | Maps of what clients' systems really run, one folder per client (optional; Git ignores them: `system-maps/README.md`) |
| `config/` | `clients.example.json`: only for upgrading; clients now live in n8n (`ca_clients`, the Add a client form) |
| `secrets.example/` | Which secret files each machine needs |

| File | Purpose |
|---|---|
| `docker-compose.yml` | The server stack (runner, Gate 2 sandbox, test database, egress proxy, OCA library). Identical on the laptop. |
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

## GitHub App

The framework uses GitHub as one **GitHub App** ("Code automation"), not as a person and not with one token per
client. The app can reach only the repositories someone installed it on; for each piece of work the runner asks
GitHub for a token limited to the repositories it needs, which expires after an hour. GitHub reports pull request
events of every installed repository to one n8n address, signed with the app's webhook secret.

Once (per environment, by an owner of the GitHub account or organisation):

```
python scripts/github_app_setup.py create                    # opens your browser; you confirm on GitHub
python scripts/github_app_setup.py create --org <company>    # owned by an organisation instead
```

It saves `secrets/github-app/` (app id, private key, webhook secret). Then install the app on the repositories
(the page links there) and restart the runner (`docker compose ... up -d runner`). The webhook needs an address
GitHub can reach (the server's HTTPS address, or a tunnel to a laptop): `create` sets it when `N8N_PUBLIC_URL` is
public, otherwise later with `python scripts/github_app_setup.py webhook --url https://<n8n>/webhook/ca/github`.
`python scripts/github_app_setup.py status` shows the app and where it is installed.

Per client: install the app on its code repo and memory repo, then add the client with the **Add a client** form in
n8n (`n8n/README.md`, "Clients"). The form checks the app can reach both repositories before saving.
Give the memory repo a glossary, `client/glossary.md`, with the client's own words. The "Client added" email says whether there is one, and
otherwise gives the steps, a link that opens the new file on GitHub, and the starter (`templates/memory/client/glossary.md`) to fill in.
The agent uses it from the next run on; without one, it asks when a word's meaning changes the design, and Gate 1 says that there is none.

## Automatic checks

GitHub runs these for every push and every pull request that touches the files they cover, so that a mistake is seen before a merge.
They need no secret, no Claude, no n8n and no Odoo. A red check says in plain words what is wrong (open it, *Details*).

| Check | Runs for changes in | Covers | Time |
|---|---|---|---|
| **n8n workflows** | `n8n/`, `contract/`, `scripts/`, Python files | The files in `n8n/workflows/` are exactly what `n8n/build_workflows.py` writes (nobody edited one by hand or forgot to run the script); every expression and Code node can be read; the Markdown of emails, pages and reports; every Python file can be read | under 1 minute |
| **Runner and Gate 2** | `runner/`, `adapters/`, `playbooks/`, `contract/`, `templates/memory/` | Gate 2's own rules, the conventions and lint checks, the secret scan, the GitHub App, the client's memory, OCA versions, stopping a run, the run record; the stages as far as they need no Odoo, with a stand-in for Claude; every place knows the same categories; the Dockerfile copies every file the runner needs | 2 to 3 minutes |

Run the same by hand before you push. The first needs Python and Node.js; the second runs in the runner image, on the files in your
folder (nothing in the running stack changes, and it has no network):

```
python scripts/ci.py workflows
docker run --rm --init --network none -v "${PWD}:/src:ro" -w /src --entrypoint python3 code-automation/runner:dev scripts/ci.py runner
```

Without the runner image, on Ubuntu 24.04 with Docker: `python3 scripts/ci.py install`, then `python3 scripts/ci.py runner`.

- **What a green check does not say:** that a module installs and its tests pass on real Odoo, that a run works in n8n, or anything about the real
  Claude. The long suites for that stay on a laptop with the stack: `runner/README.md` (Tests) and `n8n/README.md` (Tests).
- **A red check does not block a merge.** GitHub Free has no such rule for private repositories (a paid plan has), so whoever merges looks at the
  checks first.
- **Minutes:** GitHub Free has 2,000 a month for private repositories, and counts each check in whole minutes. The first runs took 17 seconds, and 1 minute 32 to 2 minutes 27, so a push costs 1 to 4 minutes, and the
  same again when its branch has an open pull request (that one tests the merged result). A change of documentation only costs nothing. The
  backup repository gets the same pushes, but runs no check (a repository whose name ends in `-backup`).
- **To add a check:** a new `runner/tests/test_*.py` runs by itself; when it needs Odoo, name in `PART` in `scripts/ci.py` what can run without. The
  two workflow files only start `scripts/ci.py`. They may only read the code, have no secret, and use actions fixed to a full commit.

## Related repositories

Each client has its own two private repositories, never shared with another client:

| Repository | Holds |
|---|---|
| `memory-<client>` | Approved knowledge about the client: glossary, conventions, decisions; and the as-built specification of every finished run (`projects/specs.md` lists them) |
| `<client>-odoo<version>-addons` | The client's code; each run works on a branch `run/<run-id>` and opens a pull request |

The GitHub App is installed on both.

## Rules

- Secrets (API keys, tokens, passwords, the GitHub App's key) are never committed. They live in `secrets/`, which git ignores (see `secrets.example/README.md`).
- Everything the runner sends to GitHub passes a secret scan first: a password, token or key in the code stops the push (`runner/README.md`, Secret scan).
- Copy `.env.example` to `.env` on each machine and fill in the values.
- The server always runs a tagged version (`v1.0.0`, `v1.1.0` …), never an untagged commit.
