# Built-in stage prompts

The runner's default instructions for each stage. They are used only where the playbook has no file of its own:
for a run of category `<category>`, the runner reads `playbooks/<category>/system.md` and
`playbooks/<category>/stages/<stage>.md` first, and falls back to the file of the same name here.

| File | Used for |
|---|---|
| `system.md` | Rules added to the agent's system prompt in every stage |
| `analyse.md` | Read the spec documents, the client's memory and its OCA modules; ask questions or write the technical spec draft and the list of the document's requirements (with "OCA modules reused, or why not", OCA proposals for Gate 1, and the lines "Standard tests:" and "Data removed on purpose:" that Gate 2 reads) |
| `tests.md` | Step 1 of the build: only the tests, until each criterion has one that fails without the change |
| `build.md` | Step 2 of the build, in the same session: the module, until the Gate 2 checks pass |
| `review.md` | A second agent reviews the change against the spec, fixes what it finds and names the code of each criterion |
| `retro.md` | As-built spec, release notes (with what people must configure) and lessons for the client's memory |

When the requester asked for a module name, the runner adds a section "The module's name" to the analyse prompt; `analyse.md` itself stays the same.

The runner adds the run's facts (`CLAUDE.md` in the run's workspace), the conventions (`rules/`, see
`adapters/README.md` and `playbooks/README.md`), the answers, the feedback of change requests
and the notes people wrote at the gates. The `remember` stage needs no agent: the runner writes the lessons kept at
Gate 5 and the as-built spec to the memory repository itself.
