# contract

The run contract: the format of the messages between n8n and the runner.
Any agent that follows this contract can replace Claude Code without changing the n8n workflows.

| File | Purpose |
|---|---|
| `request.schema.json` | What n8n sends for each stage (`POST /stage`): request ID, run ID, client, project, category, stage, resume URL, time limit, stage input |
| `result.schema.json` | What the runner posts to the resume URL: status (`done`, `needs_input`, `failed`), summary, questions, branch, checks, pull request, memory candidates, error |

Both are standard JSON Schema files. The runner reads them at start-up and checks every request and
every result against them: a request that breaks the contract is refused with the reasons, and a result
that would break it is replaced by `failed` / `invalid_output`.

## Rules

- No repository addresses or credentials travel in these messages: the runner looks them up per client.
- `request_id` is unique per attempt of a stage. Sending it again never starts a second job, so n8n may retry safely.
  A new attempt of the same stage (after `failed` or `needs_input`) gets a new `request_id`, same `run_id`.
- `contract_version` changes only for a breaking change. Adding an optional field is not breaking.
