# templates

Blank templates for the documents a run starts from. Required fields keep the inputs consistent enough for the agent to check them.

| Template | Purpose |
|---|---|
| `FS` | Functional specification: behaviour, requirement IDs, acceptance criteria in Given / When / Then |
| `TS` | Technical specification: design, objects touched, domain model (the agent drafts it when missing) |
| `BRS` | Business requirements: goal and the client's terms (optional) |
| `run-request` | Client, project, system, version, category, repository and branch |

Every template needs requirement IDs, acceptance criteria, sample data and non-functional needs (volume, speed, languages).
