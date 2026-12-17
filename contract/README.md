# contract

The run contract: the format of the messages between n8n and the runner.
Any agent that follows this contract can replace Claude Code without changing the n8n workflows.

| File | Purpose |
|---|---|
| `request.schema.json` | What n8n sends for each stage: run ID, client, project, category, stage, resume URL, human input |
| `result.schema.json` | What the runner returns: status (done, needs_input, failed), summary, questions, branch, checks, pull request, memory candidates |

No repository addresses or credentials travel in these messages: the runner looks them up per client.
