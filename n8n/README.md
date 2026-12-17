# n8n

The framework's n8n workflows, exported as JSON. They are versioned here, together with the runner
and the contract they depend on. The n8n instance itself is the existing `n8n-compose` stack.

| Workflow | File | Purpose |
|---|---|---|
| CA – ping | `workflows/ca-ping.json` | Connection test: n8n to runner and back through the Wait node. No Claude call |

All workflow names start with `CA – ` (code automation), to keep them apart from the SAP UAT workflows.

## One-time setup in n8n

1. n8n must be on the `code-runner` network (see the top `README.md`).
2. Credential **Code runner**: type *Header Auth*, Name `X-Runner-Token`, Value = the content of
   `secrets/runner_token`. It is used in both directions: n8n to runner (HTTP Request node) and
   runner to n8n (Wait node).

## Import and export

- Import: Workflows, Add workflow, ⋯ menu, *Import from File*, pick the JSON. Then select the credential
  **Code runner** in each node that shows a credential warning.
- After changing a workflow in n8n: ⋯ menu, *Download*, save it over the file here and commit it.
  Remove credential IDs before committing; the JSON never holds a secret value.
