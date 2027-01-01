# playbooks

Instructions for the agent, one folder per category of work (`enhancement/`, `report/`, `form/`, `workflow/`, `interface/`, `conversion/`, later `security/` …).
The flow of a run is the same for every category; only the playbook changes.

The runner reads the files below from a category's folder, and no others. Every category has a `guide.md` today and needs nothing else.

| File | Purpose |
|---|---|
| `guide.md` | What to settle in the design, how to build, what to test and what to review for this category. The runner copies it into the run's workspace (`rules/<category>.md`) |
| `system.md` | Optional. Used **instead of** the built-in system prompt (`runner/prompts/system.md`), so it must repeat the rules there |
| `stages/<stage>.md` | Optional: `analyse.md`, `tests.md`, `build.md`, `review.md`, `retro.md`. Each is used **instead of** the built-in prompt of that stage |

What the spec must contain, the reviewer's questions and how to test belong in `guide.md`, under the heading of their stage.

**Each list item under `## Settle in the design (analyse)` is a point the agent must answer.** The runner numbers them and sends a design back that skips one
(`runner/checklist.py`). So write one subject per item, as a full question: "In which languages must the report exist?" and not "Languages?".

**The review answers the same points again, about the code, and each list item under `## Review`.** For each it names the place in the code, says why none is needed,
or leaves it open for a person. So write a review question that can be answered by looking at the code.

## The categories

| Category | The work |
|---|---|
| `enhancement` | Changes how the system works, including screens where users type |
| `report` | Lists, totals or analysis over many records |
| `form` | A printed document for one business record: invoice, delivery slip, label |
| `workflow` | A business process in Odoo: states, who may move a record on, approvals, reminders and escalations. Not an n8n workflow |
| `interface` | A repeated exchange of data with another system, in or out: messages, repeated and failed ones, sending again |
| `conversion` | Data of another system or of files, loaded once or a few times until the go-live: field map, bad rows, counts and totals |

The guides of `workflow`, `interface` and `conversion` are **first versions, still to be reviewed**: they were written before the category's skill was there. Each is proven with
example modules on Odoo 16.0 and 20.0 and one run with the real Claude. Everything special to a category is in that one file, so it can be replaced
without touching anything else.

To add one (for example `security`):

1. `playbooks/<category>/guide.md`: write the guide.
2. `contract/request.schema.json`: add it to the `category` list. The intake form, the API check and Gate 1 read the list from there.
   Name it in the description of `details` in `result.schema.json` too.
3. `CATEGORY_HELP` in `n8n/build_workflows.py`: one line that explains it on the intake form (without it the generator stops).
4. `CATEGORIES` in `runner/stages.py`, and one line in `runner/prompts/analyse.md`, so the agent can suggest it.
5. Rebuild the runner first, then run `n8n/build_workflows.py` and `n8n/deploy.py` (both layouts): an older runner refuses the new category.

`test_9d_categories` in `runner/tests/test_stages.py` and the `form` scenario in `n8n/tests/run_tests.py` fail when one of
these places is forgotten.
