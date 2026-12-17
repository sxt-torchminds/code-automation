# runner

The Docker service that runs Claude Code for each stage of a run.
n8n calls it over HTTP inside Docker (`http://runner:8000`); no port is published outside Docker.

| File | Purpose |
|---|---|
| `Dockerfile` | Builds the image: Odoo 20 base, Claude Code, git, GitHub CLI, pandoc, pre-commit, coverage, plus the playbooks, adapters and contract |
| `app.py` | Small web service: receives a stage request, runs Claude Code headless, calls n8n back on the resume URL |

Each run gets its own workspace `/work/<run-id>/` with only that client's code and memory, deleted when the run closes.
