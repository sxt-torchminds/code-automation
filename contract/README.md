# contract

The run contract: the format of the messages between n8n and the runner.
Any agent that follows this contract can replace Claude Code without changing the n8n workflows.

| File | Purpose |
|---|---|
| `request.schema.json` | What n8n sends for each stage (`POST /stage`): request ID, run ID, client, project, category, priority, base branch, requester, stage, resume URL, time limit, stage input, and for `analyse` the specification documents (base64) |
| `result.schema.json` | What the runner posts to the resume URL: status (`done`, `needs_input`, `failed`), summary, questions, branch, commit, files changed, checks, pull request, agent session, report, memory candidates, error |

Both are standard JSON Schema files. The runner reads them at start-up and checks every request and
every result against them: a request that breaks the contract is refused with the reasons, and a result
that would break it is replaced by `failed` / `invalid_output`.

## Rules

- No repository addresses or credentials travel in these messages: the runner looks them up per client.
- `request_id` is unique per attempt of a stage. Sending it again never starts a second job, so n8n may retry safely.
  A new attempt of the same stage (after `failed` or `needs_input`) gets a new `request_id`, same `run_id`.
- `contract_version` changes only for a breaking change. Adding an optional field is not breaking.

## Stages and what n8n puts in `input`

| Stage | Sent after | `input` |
|---|---|---|
| `analyse` | intake; Gate 1 rejected; questions answered | `answers` (text), `feedback` (every Gate 1 rejection: gate, outcome, comment, decided_by). The documents travel in `documents` |
| `build` | Gate 1 approved; Gate 3 changes requested; Gate 4 UAT failed; questions answered | `resume_session` (the analyse session), `answers`, `feedback` (Gate 3 and Gate 4, with the UAT defect count) |
| `review` | Gate 2 passed | none |
| `retro` | Gate 3 merged (and Gate 4 released, when Gate 4 is on) | none |
| `remember` | Gate 5, at least one lesson kept | `entries`: the kept lessons with final wording, level, evidence, curator and source run |

A retry (after a temporary failure or no result in time) sends the same `input` again, with a new `request_id`
(`<run_id>-<stage>-<attempt>`).

`memory_candidates` from `retro` carry `id`, `statement`, `evidence`, `level` (global, client, project) and
`sensitive` (holds client data, so it can never be global).
