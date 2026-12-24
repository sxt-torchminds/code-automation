# playbooks

Instructions for the agent, one folder per category of work (`enhancement/`, `report/`, `form/`, later `workflow/` …).
The flow of a run is the same for every category; only the playbook changes.

Each category folder may hold the files below. All three have a `guide.md` today; where another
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

## The categories

| Category | The work |
|---|---|
| `enhancement` | Changes how the system works, including screens where users type |
| `report` | Lists, totals or analysis over many records |
| `form` | A printed document for one business record: invoice, delivery slip, label |

To add one (for example `workflow`):

1. `playbooks/<category>/guide.md`: write the guide.
2. `contract/request.schema.json`: add it to the `category` list. The intake form, the API check and Gate 1 read the list from there.
   Name it in the description of `details` in `result.schema.json` too.
3. `CATEGORY_HELP` in `n8n/build_workflows.py`: one line that explains it on the intake form (without it the generator stops).
4. `CATEGORIES` in `runner/stages.py`, and one line in `runner/prompts/analyse.md`, so the agent can suggest it.
5. Rebuild the runner first, then run `n8n/build_workflows.py` and `n8n/deploy.py` (both layouts): an older runner refuses the new category.

`test_9d_categories` in `runner/tests/test_stages.py` and the `form` scenario in `n8n/tests/run_tests.py` fail when one of
these places is forgotten.
