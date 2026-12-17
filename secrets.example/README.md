# secrets (example)

The real secrets live in `secrets/` and `config/clients.json`. Git ignores both; they are never committed.
Keep a copy of each value in the company password manager.
On the server, make them readable only by root and the container user (see the server notes).

| File | Holds |
|---|---|
| `secrets/claude_credential` | An Anthropic API key (`sk-ant-api…`, preferred) or, for laptop tests only, a Claude subscription token (`sk-ant-oat…`). One value, nothing else in the file. |
| `secrets/runner_token` | A random string shared with the n8n credential "Code runner" (header `X-Runner-Token`). |
| `config/clients.json` | One entry per client: code repo, memory repo and that client's GitHub token. Copy `config/clients.example.json`. |

Each machine (laptop, server) has its own values: revoke one without breaking the other.
