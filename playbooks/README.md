# playbooks

Instructions for the agent, one folder per category of work (`enhancement/`, `report/`, later `form/`, `workflow/` …).
The flow of a run is the same for every category; only the playbook changes.

Each category folder may hold the files below. `enhancement/` and `report/` have a `guide.md` today; where another
file is missing, the runner uses its built-in prompt (`runner/prompts/`).

| File | Purpose |
|---|---|
| `guide.md` | What to settle in the design, how to build, what to test and what to review for this category. The runner copies it into the run's workspace (`rules/<category>.md`) |
| `system.md` | Rules added to the agent's system prompt for this category |
| `stages/` | One prompt per stage: `analyse.md`, `build.md`, `review.md`, `retro.md` |
| `ts_fields.md` | What the technical spec must contain for this category |
| `checklist.md` | What the AI reviewer checks |
| `test_template.py` | Test skeleton with acceptance-criterion (AC-ID) naming |
| `done.md` | Definition of done |
