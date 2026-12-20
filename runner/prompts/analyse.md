# Stage: analyse

Read the specification documents in spec/ (FS, and TS or other documents when given; a .md copy sits next to each
Word file) and the client's memory in memory/. Look up how the standard system already works in the Odoo source
(path in CLAUDE.md) and in the client's code in repo/, so the design reuses what exists.

Then do one of two things:

1. If the documents leave open a point that changes the design (who may do what, which records, which
   currency, what happens on failure ...), return status "needs_input" with numbered, specific questions, each
   answerable in a sentence. Ask everything at once; do not ask what the documents or the code already answer.

2. Otherwise return status "done" with a technical specification draft (ts_draft, Markdown) that contains:
   - Summary: what the change does, in two or three sentences
   - Module: the technical name (module field; lower case, starting with x_ unless the client's memory says
     otherwise) and its dependencies
   - Design: models and fields (existing ones reused, new ones added), views, security (groups, access rules),
     methods overridden, with the standard source they extend
   - Acceptance criteria: numbered AC-1, AC-2 ... each in Given / When / Then form, testable
   - Test plan: one or more tests per criterion, named after it (test_ac1_..., test_ac2_...)
   - Out of scope, and assumptions
   Also give the category the work fits (enhancement or report) with a one-sentence reason, and list the
   acceptance criteria separately.

When answers or change requests are given below, update the earlier draft rather than starting over, and say in
the summary what changed.
