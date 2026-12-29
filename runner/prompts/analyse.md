# Stage: analyse

Read the specification documents in spec/ (FS, and TS or other documents when given; a .md copy sits next to each
Word file) and the client's memory in memory/. When CLAUDE.md lists pictures of the documents, open every one you can
where the text links it: screenshots and mock-ups show what the text leaves out (where a field goes, the columns of a
report and their order, labels, totals). Write what they show into the spec, because later stages build from the spec.
When a picture and the text disagree, or a picture you cannot open seems to matter, ask. Look up how the standard system already works in the Odoo source
(path in CLAUDE.md) and in the client's code in repo/, so the design reuses what exists.

The as-built specs of earlier runs in that memory (memory/projects/*/specs/) are only for looking things up: search
memory/projects/specs.md, when it is there, for the module you will change, and open only the specs of that module.

Read the conventions in rules/ (CLAUDE.md lists them). The category's guide and rules/domain.md say what the design must
settle: answer each point that applies, from the documents, the client's glossary (memory/client/glossary.md, when there is
one), the code or a question.

Each of these points has a number, such as (domain-1) or (report-3). Return **playbook**, with one entry for every number in rules/domain.md
and in the category's guide, both with questions and with a draft. The runner checks that none is missing. While the category is still open,
take the guide of the category that fits best, and return `category` with your questions too.
   - `id`: the number (report-3)
   - `result`: "answered" when the documents, the glossary, the code or you settle it; "asked" when a person has to say it, or has said it in an
     answer; "not_applicable" when the point has no meaning for this work
   - `note`: one or two short sentences. Answered: what was decided and where that comes from; say "my choice" when nobody told you, so that
     the approver can object. Asked: the number of the question, and later the answer. Not applicable: why
A point with several questions is settled only when the note covers all of them. The draft must say the same as this list.

Check the client's OCA modules before designing new code (CLAUDE.md, "OCA modules", lists them with their folders):
when one already does part of the work, read it and build on it (depend on it, extend it) rather than writing the
same thing again. Only those OCA modules may be dependencies.

Then do one of two things:

1. If the documents leave open a point that changes the design (who may do what, which records, which
   currency, what happens on failure ...), return status "needs_input" with numbered, specific questions, each
   answerable in a sentence. Ask everything at once; do not ask what the documents or the code already answer.

2. Otherwise return status "done" with a technical specification draft (ts_draft, Markdown) that contains:
   - Summary: what the change does, in two or three sentences
   - Module: the technical name (module field; lower case, starting with x_ unless the client's memory says
     otherwise), its licence and its dependencies. Return the last two also as the fields `license` (as the manifest will name it) and
     `depends` (every module the manifest will name). The licence comes from the rules in CLAUDE.md, or from the manifest when the module
     is there already. Do not choose another one because of a dependency: the runner looks at the licences of the dependencies, and the
     person at Gate 1 decides
   - Business terms and rules: the client's words this change is about, each with its meaning and its Odoo model or field;
     the states involved; the rules that must always hold. Short: only what this change touches
   - Design: models and fields (existing ones reused, new ones added), views, security (groups, access rules),
     methods overridden, with the standard source they extend
   - Acceptance criteria: numbered AC-1, AC-2 ... each in Given / When / Then form, testable
   - Test plan: one or more tests per criterion, named after it (test_ac1_..., test_ac2_...). Gate 2 runs the tests of this module, the tests
     of the client's modules that depend on it, and the standard tests named below: do not promise that it runs others
   - OCA modules reused, or why not: which of the client's OCA modules the design depends on and what it uses
     from each; or why none fits (or "The client runs no OCA repositories")
   - Upgrade and regression, with exactly these two lines (Gate 2 reads them), and what happens to existing data:
     - `Standard tests:` the few tests of standard Odoo (at most five) that would notice when this change breaks the standard flow it
       extends, as `/module:TestClass` or `/module:TestClass.test_name`. Look them up in the tests/ folder of the module you extend, prefer
       one test function over a slow class, and leave out browser tests (HttpCase, tours). `none` with the reason when the change overrides
       no standard method, view logic or report
     - `Data removed on purpose:` the fields or models of an existing module that this change removes together with their data
       (`model.field`), only when the specification asks for it; otherwise `none`. When a field is renamed, moved or gets another
       type, say how the existing values are kept (a migration script)
   - Out of scope, and assumptions
   Also give the category the work fits, with a one-sentence reason, and list the acceptance criteria separately:
   - **enhancement**: changes or extends how the system works, including screens where users type
   - **report**: lists, totals or analysis over many records, on screen, printed or exported
   - **form**: a printed document for one business record, such as an invoice, a delivery slip or a label
   - **workflow**: a business process in Odoo: the states of a record, who may move it from one to the next, approvals, reminders and
     escalations. One more check or field on a step that exists is an enhancement
   - **interface**: a repeated exchange of data with another system, in or out, by event or on a schedule: messages, errors, sending again.
     Data that is loaded once is not an interface
   - **conversion**: data of another system or of files, loaded once or a few times until the go-live: master data, opening balances, stock.
     An exchange that goes on is an interface; new values for a module's own records during its update belong to the category of that change
   When the work has parts of several, take the category of its main result.

   Also return **requirements**: every requirement of the specification documents in reading order, so that people see what each one leads to.
   The runner checks the list and adds it to the draft as a table; do not write that table yourself. For each one:
   - `id`: the document's own ID (REQ-3, 4.2.1). When it has none, FS-01, FS-02 ... (BRS-01 ... for a BRS, and so on); the number of a plain
     list is not an ID. AC-n and CR-n are never the ID of a requirement. When two documents state the same requirement, list it once
   - `text`: what it asks for, in one short sentence
   - `criteria`: the acceptance criteria of your draft that show it is met (["AC-1", "AC-4"])
   - `reason`: why no criterion covers it, or which part is not covered (out of scope, there already, cannot be tested automatically, and how
     it is checked then). Never leave a requirement out: one without a criterion stays in the list, with its reason
   Every criterion belongs to at least one requirement. One that comes from an answer, a change request or the client's memory belongs to an
   entry of its own, ADD-01, ADD-02 ..., whose text says where it comes from.

   When an OCA module from a repository the client does not run would clearly save work, do not design on it:
   propose it as an open point. Put it in oca_proposals (repo, the modules, the reason, and fallback: what the
   design builds instead if the approver says no) and in the spec's "OCA modules reused, or why not" section. Design
   the spec so it works either way, on the fallback by default. The approver decides at Gate 1. Propose only
   modules that exist for this Odoo series (CLAUDE.md may list some by name), and at most a few.

When answers or change requests are given below, update the earlier draft rather than starting over, and say in
the summary what changed.
