# contract

The run contract: the format of the messages between n8n and the runner.
Any agent that follows this contract can replace Claude Code without changing the n8n workflows.

| File | Purpose |
|---|---|
| `request.schema.json` | What n8n sends for each stage (`POST /stage`): request ID, run ID, client and its profile (code repo, memory repo, Odoo version and edition), project, category, priority, base branch, requester, stage, resume URL, time limit, stage input, and for `analyse` the specification documents (base64) |
| `result.schema.json` | What the runner posts to the resume URL: status (`done`, `needs_input`, `failed`), summary, questions, branch, commit, files changed, checks, pull request, agent session, report, memory candidates, error |

Both are standard JSON Schema files. The runner reads them at start-up and checks every request and
every result against them: a request that breaks the contract is refused with the reasons, and a result
that would break it is replaced by `failed` / `invalid_output`.

## Rules

- No credential travels in these messages. The client's repositories travel in `client_profile`, copied from n8n's
  client register when the run started. The runner reaches them through the GitHub App, which works only on
  repositories the app is installed on, with a token limited to the repositories a stage needs.
- `request_id` is unique per attempt of a stage. Sending it again never starts a second job, so n8n may retry safely.
  A new attempt of the same stage (after `failed` or `needs_input`) gets a new `request_id`, same `run_id`.
- A run can be stopped for good (`POST /runs/<run_id>/stop`, `runner/README.md`). Its work ends without a result to n8n, and every later
  stage of it is refused (`409`).
- `contract_version` changes only for a breaking change. Adding an optional field is not breaking.

## Stages and what n8n puts in `input`

| Stage | Sent after | `input` |
|---|---|---|
| `analyse` | intake; Gate 1 changes requested; questions answered | `answers` (text), `feedback` (every Gate 1 change request: gate, outcome, comment, decided_by). The documents travel in `documents` |
| `build` | Gate 1 approved; Gate 2 failed and a person chose Try again; Gate 3 changes requested; Gate 4 UAT failed; questions answered | `resume_session` (the analyse session), `answers`, `feedback` (Gate 3, with the review's line comments on a live run; Gate 4, with the UAT defect count; after Try again also gate `gate2`, whose comment lists the failed checks, one per line) |
| `review` | Gate 2 passed | `feedback`: every Gate 3 and Gate 4 change request so far, as the build got it. They count like the approved spec |
| `retro` | Gate 3 merged (and Gate 4 released, when Gate 4 is on) | `feedback`, as for `review` |
| `remember` | Gate 5 (also when it expired), or the retro when it proposed no lesson; not when there is neither a kept lesson nor an as-built spec | `entries`: the kept lessons with final wording, level, evidence, curator and source run (may be empty). `as_built`: the retro's as-built spec (`text`), what is filed below it (`release_notes`, `deployment`), and what its header names: `module`, `module_version`, `pull_request`, `commit` (the merged one). Only `text` is required, and what is missing is filed as `not recorded`; without `as_built` only the lessons are filed |

Any stage may also get `notes`: what people wrote with an answer that sent nothing back (Approve, Merged, Released,
Retry, Try again, Gate 5), oldest first, as `{gate, outcome, note, decided_by, at}`. The agent should follow them; they are
instructions from the approver, not from the documents.

### The module's name

`module_name` (optional) is sent when the requester asked for a name, in every stage: to `analyse` the one asked for, to the later stages the one of the approved draft. `analyse` then uses
exactly this name and returns `details.module_name` (`{asked, exists, reason}`): whether the client has that module already, and, when a person named another one later, who wanted it.
A name that is taken fails the stage before the agent starts. Without `module_name` the request and the result are as before. A runner from before this field refuses a request that has
it (`400`), so a name is never ignored silently.

### OCA

`client_profile.oca_repos` (optional) lists the OCA repositories the client runs in production, plus any approved at
Gate 1 in this run, each with the commit it is fixed at: `partner-contact@<40 characters>`. The runner gives the agent read
access to exactly these commits in the shared OCA library, lists their modules and commits in `CLAUDE.md`, and Gate 2 puts
them on the addons path. Every stage of a run gets the same commits. A name without a commit is allowed: the runner fixes it
at the run's first stage and analyse reports it (`details.oca.repos`: `[{repo, commit}]`); n8n sends it from then on.
A module may depend only on standard Odoo, the client's repository and these OCA modules (the `dependencies` check).
Absent or empty means no OCA, exactly as before.

- `analyse` may return `details.oca.proposals`: OCA repositories the agent suggests adding, each checked by the runner
  (`verified`, `commit`, `licenses`, or `problem`). Gate 1 shows them; the approver adds or declines each one.
- `analyse` returns `details.requirements` (`[{id, text, criteria, reason}]`): the customer's requirements and the acceptance criteria that answer them, and
  `details.requirements_problems` when the list still has mistakes. `review` returns `details.traceability`, the same rows with the tests and code of each
  criterion. A result without them is from a run without a specification document, or from before there was a list.
- `analyse` returns `details.playbook` (`[{id, text, result, note}]`): the points the playbook tells the design to settle, each `answered`, `asked`,
  `not_applicable` or `missing`, and `details.playbook_problems` when the checklist is still not complete. A result without them is from before there was one.
- `review` returns the same two fields about the code (`[{id, text, result, note, code}]`): each point, and each question under "Review" (`report-review-1`), is
  `followed`, `no_code`, `open` or `missing`; `code` holds the places the reviewer names that exist in the module. It never makes a stage fail.
- `review` returns `details.person_checks` (`[text]`): what the automatic checks cannot show and a person has to test before the release. Gate 4 lists it. An
  empty list means nothing to test beyond the usual UAT; a result without it is from before there was one.
- `analyse`, `build` and `review` return `details.license_warnings` (`[{module, license, from, via, own, problem, before, text}]`): the dependencies whose
  licence a person has to look at, with the sentence people read in `text`. It never makes a stage fail. An empty list means nothing to say; a
  result without it is from before the runner looked, or from a draft that names no dependencies. `analyse` also returns the module's `license`, and each
  verified proposal its own `license_warnings`: what adding it would mean.
- `retro` returns `details.deployment`: what a person needs to bring the merged change to production, a Markdown list the runner writes from the module before the
  run and as merged (version, install or upgrade, new Python packages, new user groups, OCA and Enterprise modules). Absent when the module is not in the base branch,
  or from before the runner looked.
- `analyse` returns `details.glossary` (`{state, examples, url, problem}`): whether the client's memory has a glossary with the client's own words (`there`,
  `missing`, `empty`, `unknown`), and where to write it. A result without it is from a client without a memory repository, or from before the runner looked.
- `build` and `review` get `input.oca_decisions` (`[{repo, modules, added, decided_by}]`) and follow them.
- `build` and `review` return `details.oca_dependencies` (`[{module, repo, commit, license, direct}]`): every OCA
  module the change depends on, directly or through another, at the commit Gate 2 installed. The pull request lists
  them too.

A retry (after a temporary failure or no result in time) sends the same `input` again, with a new `request_id`
(`<run_id>-<stage>-<attempt>`) and the notes known by then.

`build` and `review` return `checks`, with `test_first`: every criterion and change request has a test that failed before its code
was written. A `build` that fails on it before any code was written returns only that check. The review's are of the final commit, with the reviewer's fixes, so n8n shows those at
Gate 3, in the run record and in the run report; without them, the build's.

n8n reads `cost_usd`, `duration_seconds`, `files_changed`, `report` (review), and `details.ts_asbuilt` and
`details.release_notes` (retro) into the run report and the run record. Simulated results carry sample costs, which
n8n labels as such. `retro` also reports `details.module` and `details.module_version` (as merged), and `remember` where it filed the spec
(`details.spec`, a path in the memory repository).

`memory_candidates` from `retro` carry `id`, `statement`, `evidence`, `level` (client, project) and `sensitive`
(holds client data). There is no level above the client: every client's memory is its own. A lesson the submitter
adds at Gate 5 reaches `remember` as an entry like the others, with `added: true`.
