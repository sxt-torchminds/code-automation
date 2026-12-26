# templates

Blank templates for the documents a run starts from. Required fields keep the inputs consistent enough for the agent to check them.

| Template | Purpose |
|---|---|
| `FS` | Functional specification: behaviour, requirement IDs, acceptance criteria in Given / When / Then |
| `TS` | Technical specification: design, objects touched, domain model (the agent drafts it when missing) |
| `BRS` | Business requirements: goal and the client's terms (optional) |
| `run-request` | Client, project, system, version, category, repository and branch |
| `memory/client/glossary.md` | Starter for a client's memory repository: what the client's business words mean, and what each one is in Odoo. It is in the runner image, which also knows its two example rows: keep the table and the sentence about them when you change it (`runner/glossary.py`) |

`examples/FS-SAL-07-credit-limit.md` is a complete sample FS (the design document's worked example). Use it to
test a run when no real specification is at hand.

Every template needs requirement IDs, acceptance criteria, sample data and non-functional needs (volume, speed, languages).
