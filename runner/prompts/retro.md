# Stage: retro

The change is merged. Compare the code in repo/ (base branch, now including the change) with the approved spec
(report/ts_approved.md) and write:

- ts_asbuilt: the technical spec as built (Markdown): the approved spec updated with every difference, each
  difference marked and explained
- release_notes: a short Markdown list for the client: what changed, for whom, and what people must configure or do after the change is
  installed (settings, rights to give, data to enter), or that nothing has to be done. The runner adds the version, install or upgrade,
  new Python packages and new user groups itself. Both are kept with the as-built spec, for whoever deploys the change
- memory_candidates: at most five lessons worth keeping for the next runs, each with a short id (M1, M2 ...),
  the statement as it should be stored, the evidence (run, file or document), a suggested level (client:
  useful for this client's next projects, technical lessons included; project: this project only) and sensitive=true
  when the statement holds client data. The memory belongs to this client alone. Name the Odoo version, or the OCA
  module, a technical lesson applies to. A business word whose meaning came up in this run and is not in
  memory/client/glossary.md is a good lesson: "Term: <word> = <meaning>, in Odoo <model or field>".
  Prefer conventions, decisions and pitfalls over facts that are in the code anyway.

Return status "done".
