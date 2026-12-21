# secrets (example)

The real secrets live in `secrets/`. Git ignores it; they are never committed.
Keep a copy of each value in the company password manager.
On the server, make them readable only by root and the container user (see the server notes).

| File | Holds |
|---|---|
| `secrets/claude_credential` | An Anthropic API key (`sk-ant-api…`, preferred) or, for laptop tests only, a Claude subscription token (`sk-ant-oat…`). One value, nothing else in the file. |
| `secrets/runner_token` | A random string shared with the n8n credential "Code runner" (header `X-Runner-Token`). |
| `secrets/github-app/` | The GitHub App, written by `python scripts/github_app_setup.py create`: `app.json` (app id and name, not secret), `private-key.pem` (proves "I am this app" to GitHub), `webhook-secret` (GitHub signs every event with it). Read by the runner only. |
| `secrets/n8n_api_key` | An n8n API key (n8n: Settings > n8n API): `deploy.py` and the tests use it, and the n8n credential "n8n API" (CA – clients updates the intake form's client list with it). |
| `secrets/ca_api_token` | The Intake API token (header `X-CA-Token`), random, created by `deploy.py`. |
| `secrets/ca_admin_token` | The clients API token (header `X-CA-Admin-Token`), random, created by `deploy.py`. |
| `secrets/odoo-enterprise/token` | Optional. A read-only GitHub token with access to Odoo Enterprise (`odoo/enterprise`, or the company's mirror in `ODOO_ENTERPRISE_GIT_URL`), from the company's Odoo partner or subscription account: a fine-grained token with "Contents: read-only" on that one repository. Read only by the `oca-sync` service, which fetches Enterprise 16.0 and 20.0 for the Gate 2 checks of Enterprise clients. Without it, Enterprise clients are checked with Community only. |

The Google Drive sign-in is not a file: its OAuth client ID and secret are entered in n8n (Credentials > Google
Drive) and kept there, encrypted. See n8n/README.md, "Google Drive".

There are no per-client secrets: clients are registered in n8n (`ca_clients`) and reached through the GitHub App.

Each machine (laptop, server) has its own values: revoke one without breaking the other.
