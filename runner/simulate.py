"""
Simulated stages, for test runs (request field "simulate": done | needs_input | failed | slow).

They answer within seconds with realistic sample results that follow contract/result.schema.json, so the
whole n8n workflow (every gate, loop and failure path) can be tested without calling Claude, without
touching any repository and at no cost. Every simulated result says so: details.simulated = true and
"(simulated)" in the summary.

What n8n sent is echoed back (documents received, answers, gate feedback, the session continued), so a
test can prove that each piece of information reached the stage that needs it.
"""
import re

import checklist
import deployment
import glossary
import traceability

QUESTIONS = {
    "analyse": ["Which user group may override the new rule (for example Sales Manager only)?",
                "Should existing records be corrected, or does the rule apply to new records only?",
                "When the rule is broken, should the user see a blocking error or a warning they can confirm?"],
    "build": ["The approved spec and the existing code disagree on the field name. Which one is right?"],
    "review": ["The reviewer found a design choice that needs your decision: keep the override in the chatter?"],
    "retro": ["Was the override group change agreed with the client in writing?"],
    "remember": ["Lesson M1 conflicts with an existing client memory entry. Which one is right?"],
}
LARGE_SPEC_MARK = "[large-spec]"   # test hook: a project name containing this gets a ~200 KB spec draft
OCA_MARK = "[oca]"                 # test hook: analyse proposes OCA repositories for Gate 1 (one checked, one not)
NO_LIST_MARK = "[no-list]"                    # test hook: analyse returns no list of requirements and nothing about the glossary, as older runners
WRONG_LIST_MARK = "[wrong-list]"              # test hook: the list still has mistakes after the round of corrections
REVIEW_GAPS_MARK = "[review-gaps]"            # test hook: the review's playbook checklist still has gaps after the round of corrections
AGPL_MARK = "[agpl]"                # test hook: the module is under AGPL-3 (otherwise LGPL-3), so its OCA dependencies need no licence warning
THERE_MARK = "[there]"             # test hook: the client's repository has the module that the requester named
NAMES_TAKEN = {"sale": "a module of standard Odoo 20.0", "helpdesk": "a module of Odoo Enterprise 20.0"}      # test hook: names analyse refuses, as a real one does
SECRET_MARK = "[secret]"           # test hook: a failing build is one the secret scan stopped, so it never reached GitHub
# A sample module per OCA repository, for the dependencies a simulated build reports.
OCA_SAMPLE_MODULE = {"partner-contact": ("partner_firstname", "AGPL-3"), "server-ux": ("base_tier_validation", "AGPL-3"),
                     "sale-workflow": ("sale_order_type", "AGPL-3"), "web": ("web_responsive", "LGPL-3")}


def sim_commit(name):
    """A sample commit id, always the same for the same OCA repository or stage request."""
    import hashlib
    return hashlib.sha1(name.encode()).hexdigest()


def client_oca(request):
    """The client's OCA repositories: {repository: commit}. The fixed commit when the request has one, or a sample one."""
    named = [str(r).partition("@") for r in (request.get("client_profile") or {}).get("oca_repos") or []]
    return {name: commit or sim_commit(name) for name, _, commit in named}


def oca_dependencies(request):
    return [{"module": OCA_SAMPLE_MODULE.get(r, (r.replace("-", "_") + "_base", "AGPL-3"))[0], "repo": r,
             "commit": commit, "license": OCA_SAMPLE_MODULE.get(r, ("", "AGPL-3"))[1], "direct": True}
            for r, commit in client_oca(request).items()]


def licence(request):
    return "AGPL-3" if AGPL_MARK in request.get("project", "") else "LGPL-3"


def licence_warnings(request, modules=None):
    """What the runner says about the licences of the change's OCA modules (or of these ones), judged as a real stage does (licences.py)."""
    import licences                    # next to check.py; stages.py has put that folder on the path
    modules = oca_dependencies(request) if modules is None else modules
    return licences.judge(module_of(request), {"license": licence(request), "depends": [m["module"] for m in modules]},
                          {m["module"]: {"source": "oca", "repo": m["repo"], "data": {"license": m["license"]}} for m in modules})


def oca_proposals(request):
    have = client_oca(request)
    out = []
    if "partner-contact" not in have:
        out.append({"repo": "partner-contact", "modules": ["partner_firstname"],
                    "reason": "Splits the contact name into first and last name, which the spec asks for (simulated).",
                    "fallback": "Add two fields on res.partner in the module and fill the name from them.",
                    "verified": True, "commit": sim_commit("partner-contact"),
                    "licenses": {"partner_firstname": "AGPL-3"}, "problem": "",
                    "license_warnings": licence_warnings(request, [{"module": "partner_firstname", "repo": "partner-contact", "license": "AGPL-3"}])})
    out.append({"repo": "l10n-malaysia", "modules": ["l10n_my_einvoice"],
                "reason": "Malaysian e-invoice fields (simulated).",
                "fallback": "Keep the e-invoice fields in the module.", "verified": False, "commit": "",
                "licenses": {}, "problem": "the repository does not exist on GitHub under OCA (simulated)"})
    return out


def later_name(request):
    """Test hook: "name the module <x>" in the last change request or answer, as a person would write it to an agent."""
    data = request.get("input") or {}
    said = [data.get("answers") or "", *(str(f.get("comment", "")) for f in data.get("feedback") or [])]
    return next((m[1] for m in (re.search(r"name the module ([a-z0-9_]+)", t) for t in reversed(said)) if m), "")


def module_of(request):
    """The run's module: the name the requester asked for (in later stages the approved one), or one made from the project's name."""
    asked = request.get("module_name")
    return (request.get("stage") == "analyse" and later_name(request) or asked) if asked else module_name(request.get("project", ""))


def module_name(project):
    slug = re.sub(r"[^a-z0-9]+", "_", (project or "demo").lower()).strip("_")[:30].strip("_")
    return f"x_{slug or 'demo'}"


def acceptance_criteria(project):
    return [
        f"AC-1 Given a record that breaks the rule in '{project}', when the user confirms it, then it is blocked with a clear message.",
        "AC-2 Given the same record, when a user of the override group confirms it, then it goes through and the override is logged.",
        "AC-3 Given a record that follows the rule, when the user confirms it, then nothing changes from standard behaviour.",
    ]


def requirements(request, draft):
    """(rows, problems) for the draft, checked as a real stage does (traceability.py)."""
    project = request.get("project", "")
    if NO_LIST_MARK in project:
        return [], []
    given = [{"id": "REQ-1", "text": "A record that breaks the rule is blocked with a clear message, unless a user of the override group confirms it.",
              "criteria": ["AC-1", "AC-2"], "reason": "The email to the finance team is left to a later project."},
             {"id": "REQ-2", "text": "Records that follow the rule work as in standard Odoo.", "criteria": ["AC-3"]},
             {"id": "REQ-3", "text": "The check adds less than one second for a customer with 500 open invoices.", "criteria": [],
              "reason": "A speed goal: it depends on the client's server and is measured in the UAT."}]
    if WRONG_LIST_MARK in project:
        given = [{**given[0], "criteria": ["AC-1", "AC-9"]}, given[1], {**given[2], "reason": ""}]
    return traceability.read(given, draft, True)


PLAYBOOK = """## Settle in the design (analyse)

- Which standard model is the business object already?
- Who may see and use it, and does it differ per company?
- Does it change data that is already stored?

## Review

- Can any path go around a rule that must always hold?
"""


def playbook(request):
    """(rows, problems) of the playbook checklist, checked as a real stage does (checklist.py)."""
    project = request.get("project", "")
    if NO_LIST_MARK in project:
        return [], []
    given = [{"id": "domain-1", "result": "answered", "note": "The sales order (sale.order), as the specification says."},
             {"id": "domain-2", "result": "asked", "note": "The override group, for all companies, as you answered."},
             {"id": "domain-3", "result": "not_applicable", "note": "The new field starts empty, so stored records stay as they are."}]
    if WRONG_LIST_MARK in project:
        given = given[1:]
    return checklist.read(given, checklist.numbered(PLAYBOOK, "domain")[1], True)


PERSON_CHECKS = ["Open the order as a salesperson and as a manager: only the manager sees the button \"Override\".",
                 "Print the order as a PDF and compare it with the client's sample."]


def reviewed(request):
    """(rows, problems) of the review's answers to the same points and to one question of the review (checklist.py)."""
    project, module = request.get("project", ""), module_of(request)
    if NO_LIST_MARK in project:
        return [], []
    points = checklist.numbered(PLAYBOOK, "domain")[1] + checklist.numbered(PLAYBOOK, "domain-review", checklist.REVIEW)[1]
    given = [{"id": "domain-1", "result": "followed", "note": "The module extends sale.order.", "places": [f"{module}/models/sale_order.py: SaleOrder"]},
             {"id": "domain-2", "result": "followed", "note": "The override checks the group.", "places": [f"{module}/models/sale_order.py: SaleOrder._check_credit_limit"]},
             {"id": "domain-3", "result": "no_code", "note": "The new field starts empty."},
             {"id": "domain-review-1", "result": "open", "note": "An import writes the state directly. A person has to decide whether that is allowed."}]
    if REVIEW_GAPS_MARK in project:
        given = [{**given[0], "places": []}, *given[2:]]
    return checklist.reviewed(given, points, lambda places: list(places or []))


def failed(stage, message, retryable=False):
    return {"status": "failed", "summary": f"{message} (simulated)",
            "error": {"code": "stage_error", "message": f"{message} (simulated)", "retryable": retryable}}


def asked(stage):
    qs = QUESTIONS[stage]
    return {"status": "needs_input", "questions": qs,
            "summary": f"{len(qs)} question{'s' if len(qs) > 1 else ''} must be answered before the {stage} stage "
                       "can go on (simulated).",
            "details": {"simulated": True}}


def received(request):
    """What the stage received from n8n, echoed for tests and for the person reading the result."""
    data = request.get("input") or {}
    lines = []
    if data.get("answers"):
        lines += ["", "## Answers taken into account", data["answers"]]
    for f in data.get("feedback") or []:
        lines += ["", f"## Feedback from {f.get('gate', '?')} ({f.get('outcome', '')})", f.get("comment", "")]
    for n in data.get("notes") or []:
        lines += ["", f"## Note from {n.get('gate', '?')} ({n.get('outcome', '')})", n.get("note", "")]
    if data.get("resume_session"):
        lines += ["", f"Continued session `{data['resume_session']}`."]
    for d in data.get("oca_decisions") or []:
        lines += ["", f"## OCA/{d.get('repo')} decided at Gate 1: {'added' if d.get('added') else 'not added'}"
                      f" by {d.get('decided_by', '')}"]
    if client_oca(request):
        lines += ["", "## OCA repositories of the client", ", ".join(client_oca(request))]
    return lines


def suggest_category(request):
    """Which category the spec fits (simulated: another one than enhancement when the project name says so)."""
    project = request.get("project", "").lower()
    if "report" in project:
        return {"value": "report", "reason": "The specification asks for totals over many records, so it is a report (simulated)."}
    if re.search(r"\bforms?\b", project):
        return {"value": "form", "reason": "The specification asks for a printed document per record, so it is a form (simulated)."}
    if re.search(r"\b(workflow|approval)s?\b", project):
        return {"value": "workflow", "reason": "The specification says who approves and what happens next, so it is a workflow (simulated)."}
    if re.search(r"\b(interface|exchange)s?\b", project):
        return {"value": "interface", "reason": "The specification describes messages with another system, so it is an interface (simulated)."}
    if re.search(r"\b(conversion|opening|migration)s?\b", project):
        return {"value": "conversion", "reason": "The specification loads data of an old system once, so it is a conversion (simulated)."}
    return {"value": "enhancement", "reason": "The specification changes how an existing business flow behaves, so it is an "
                                              "enhancement (simulated)."}


def data_model(module):
    """A field table and a code block, as real drafts have them (the pages and documents must show them as such)."""
    return ["## Data model", "",
            "| Field | Type | Rule |", "|---|---|:---:|",
            "| `x_credit_limit` | Monetary | **required**, `0|none` = no limit |",
            "| `x_limit_override` | Boolean | managers only |", "",
            "```python", f"# {module}/models/sale_order.py", "def action_confirm(self):",
            "    self._check_credit_limit()", "    return super().action_confirm()", "```"]


# Test hook: the end of the memory repository's name says which glossary the client has; any other name: one with the client's words
GLOSSARY = {"-no-glossary": None, "-starter-glossary": glossary.STARTER, "-mixed-glossary": glossary.STARTER + "| Voucher | A paid order | `sale.order` | |"}


def glossary_facts(repo):
    if repo.endswith("-unread-glossary"):
        return glossary.facts(repo, "main", problem="GitHub answered HTTP 500 (simulated)")
    return glossary.facts(repo, "main", next((text for end, text in GLOSSARY.items() if repo.endswith(end)), "| Voucher | A paid order | `sale.order` | |"))


def analyse(request, outcome):
    project = request.get("project", "")
    if outcome == "needs_input":
        return asked("analyse")
    if outcome == "failed":
        return failed("analyse", "The analysis could not read the functional spec")
    docs = request.get("documents") or []
    acs = acceptance_criteria(project)
    module, wanted = module_of(request), request.get("module_name")
    if module in NAMES_TAKEN:
        no = failed("analyse", f"The module name you asked for cannot be used: {module} is {NAMES_TAKEN[module]}. Nothing was built and nothing was spent. Start a "
                               "new run with another name, or leave the field empty: then the agent chooses one.")
        return {**no, "cost_usd": None}                # a real stage says no before it calls Claude
    lines = [f"# Technical spec draft: {project}", "",
             f"Module: `{module}` (new, inherits the standard model; no core change). Licence: {licence(request)}.",
             f"Base branch: `{request.get('base_branch', 'main')}`.", "",
             "## Documents read",
             *([f"- {d['kind']}: {d['name']} ({d['bytes']} bytes, sha256 {d['sha256'][:12]})" for d in docs]
               or ["- none"]), "",
             "## Acceptance criteria", *[f"- {ac}" for ac in acs], "",
             *data_model(module), "",
             "## Tests", *[f"- test_ac{i}_... covers AC-{i}" for i in range(1, len(acs) + 1)]]
    proposals = oca_proposals(request) if OCA_MARK in project else []
    lines += ["", "## OCA modules reused, or why not",
              *([f"- {d['module']} (OCA/{d['repo']})" for d in oca_dependencies(request)]
                or ["- The client runs no OCA repositories."]),
              *[f"- Proposed for Gate 1: OCA/{p['repo']} ({', '.join(p['modules'])}): {p['reason']} "
                f"Fallback: {p['fallback']}" for p in proposals]]
    lines += received(request)
    if LARGE_SPEC_MARK in project:
        lines += ["", "## Field reference (large spec test)"] + [
            f"- Field {i:05d}: a long description that makes this draft about two hundred kilobytes in size."
            for i in range(2600)]
    rows, problems = requirements(request, "\n".join(lines))
    points, unsettled = playbook(request)
    return {"status": "done",
            "summary": f"Technical spec draft ready: {len(acs)} acceptance criteria, 1 new module, "
                       f"{len(docs)} document{'s' if len(docs) != 1 else ''} read (simulated).",
            "session_id": f"sim-{request['run_id']}-analyse",
            "details": {"simulated": True, "module": module,
                        **({"module_name": {"asked": wanted, "exists": THERE_MARK in project,
                                            "reason": "Asked for in the change request at Gate 1 (simulated)." if module != wanted else ""}} if wanted else {}),
                        "ts_draft": checklist.with_section(traceability.with_section("\n".join(lines), rows), points),
                        **({"requirements": rows} if rows else {}), **({"requirements_problems": problems} if problems else {}),
                        **({"playbook": points} if points else {}), **({"playbook_problems": unsettled} if unsettled else {}),
                        "category": suggest_category(request),
                        **({"license": licence(request), "license_warnings": licence_warnings(request)} if client_oca(request) or proposals else {}),
                        **({"glossary": glossary_facts(re.sub(r"^https://github\.com/|\.git$", "", request["client_profile"]["memory_repo"]))}
                           if (request.get("client_profile") or {}).get("memory_repo") and NO_LIST_MARK not in project else {}),
                        "acceptance_criteria": acs,
                        "documents": [{k: d[k] for k in ("kind", "name", "bytes", "sha256")} for d in docs],
                        **({"oca": {"repos": [{"repo": r, "commit": c} for r, c in client_oca(request).items()],
                                    "proposals": proposals}} if client_oca(request) or proposals else {})}}


def build(request, outcome):
    module = module_of(request)
    branch = f"run/{request['run_id']}"
    if outcome == "needs_input":
        return asked("build")
    files = [f"{module}/__manifest__.py", f"{module}/models/sale_order.py", f"{module}/tests/test_credit_limit.py"]
    if outcome == "failed":
        result = failed("build", "Gate 2 checks still failing after 5 attempts")
        result.update(branch=branch, files_changed=files, details={"simulated": True, "agent_checks": 5}, checks={
            "lint": {"ok": True, "summary": "0 issues"},
            "conventions": {"ok": True, "summary": "no broken rules, no minor notes"},
            "install": {"ok": True, "summary": "installed in a fresh database"},
            "tests": {"ok": False, "summary": "3 of 4 passed; test_ac2_override_by_manager failed"},
            "coverage": {"ok": False, "summary": "72% (80% needed)"},
            **{name: {"ok": False, "summary": "not run: the module's own tests have to pass first"} for name in REGRESSION},
            "outside_module": {"ok": True, "summary": "no change outside the module"},
            "secrets": {"ok": True, "summary": "no secret in 3 changed files"},
            "ac_tests": {"ok": True, "summary": "AC-1 to AC-3 each have a test"},
            "test_first": {"ok": True, "summary": TEST_FIRST}})
        if SECRET_MARK in request.get("project", ""):
            for name in ("tests", "coverage", *REGRESSION):
                result["checks"][name] = {"ok": True, "summary": "passed"}
            result["checks"]["secrets"] = {"ok": False, "summary": (
                f"1 possible secret: {module}/models/sale_order.py line 12 (github-pat). Take the value out of the code: read "
                "it from a system parameter or let the user enter it, and create test keys while the test runs. If it is a "
                "real one, replace it where it is used. Nothing was pushed to GitHub.")}
            del result["branch"]
        return result
    extra = received(request)
    return {"status": "done", "branch": branch, "commit": sim_commit(request["request_id"]),
            "files_changed": files, "session_id": request.get("input", {}).get("resume_session")
            or f"sim-{request['run_id']}-build",
            "summary": f"Built {module} on branch {branch}; all Gate 2 checks passed (simulated)."
                       + (" " + " ".join(x for x in extra if x and not x.startswith("#")) if extra else ""),
            "checks": build_checks(),
            "details": {"simulated": True, "module": module, "agent_checks": 2, "license_warnings": licence_warnings(request),
                        **({"oca_dependencies": oca_dependencies(request)} if oca_dependencies(request) else {})}}


REGRESSION = ("upgrade", "dependents", "standard_tests")
TEST_FIRST = "AC-1, AC-2, AC-3: a test failed before the code was written"


def build_checks():
    return {
        "lint": {"ok": True, "summary": "0 issues"},
        "conventions": {"ok": True, "summary": "no broken rules, no minor notes"},
        "dependencies": {"ok": True, "summary": "every dependency is standard Odoo, the client's repository or "
                                                "the client's OCA repositories"},
        "install": {"ok": True, "summary": "installed in a fresh database"},
        "tests": {"ok": True, "summary": "4 of 4 passed"},
        "coverage": {"ok": True, "summary": "91% (80% needed)"},
        "upgrade": {"ok": True, "summary": "main's version 20.0.1.0.0 upgraded to 20.0.1.1.0 with test data in it; 4 test(s) pass on an "
                                           "upgraded database"},
        "dependents": {"ok": True, "summary": "nothing of the client depends on this module"},
        "standard_tests": {"ok": True, "summary": "12 test(s) of standard Odoo pass with the change: /sale:TestSaleOrder"},
        "outside_module": {"ok": True, "summary": "no change outside the module"},
        "secrets": {"ok": True, "summary": "no secret in 3 changed files"},
        "ac_tests": {"ok": True, "summary": "AC-1 to AC-3 each have a test"},
        "test_first": {"ok": True, "summary": TEST_FIRST}}


def review(request, outcome, code_repo):
    if outcome == "failed":
        return failed("review", "The review could not finish: the runner lost its connection to GitHub", retryable=True)
    if outcome == "needs_input":
        return asked("review")
    repo_page = re.sub(r"\.git$", "", code_repo)
    module = module_of(request)
    rows = requirements(request, "\n".join(acceptance_criteria(request.get("project", ""))))[0]
    proof = {f"AC-{i}": {"tests": {f"TestCreditLimit.test_ac{i}_{name}": "AssertionError"}} for i, name in ((1, "blocked"), (2, "override_by_manager"), (3, "standard"))}
    traced = traceability.complete(rows, proof, {"AC-1": [f"{module}/models/sale_order.py: SaleOrder.action_confirm"],
                                                 "AC-2": [f"{module}/models/sale_order.py: SaleOrder._check_credit_limit"]})
    points, unsettled = reviewed(request)
    return {"status": "done", "branch": f"run/{request['run_id']}", "commit": sim_commit(request["request_id"]),
            "summary": "Review passed; 2 findings fixed; pull request opened (simulated: the link opens the "
                       "repository's pull request list).",
            "pull_request": {"url": f"{repo_page}/pulls", "number": 1},
            # of the final commit: the reviewer added a test, so the figures differ from the build's
            "checks": {**build_checks(), "tests": {"ok": True, "summary": "5 of 5 passed"},
                       "coverage": {"ok": True, "summary": "93% (80% needed)"}},
            "report": "## Review\n\n- Missing translation of the error message: fixed.\n- Unused import: removed.",
            "details": {"simulated": True, "findings_fixed": 2, "license_warnings": licence_warnings(request), **({"traceability": traced} if traced else {}),
                        **({"playbook": points} if points else {}), **({"playbook_problems": unsettled} if unsettled else {}),
                        **({} if NO_LIST_MARK in request.get("project", "") else {"person_checks": PERSON_CHECKS}),
                        **({"oca_dependencies": oca_dependencies(request)} if oca_dependencies(request) else {})}}


def retro(request, outcome):
    if outcome == "failed":
        return failed("retro", "The retro could not write the as-built spec")
    if outcome == "needs_input":
        return asked("retro")
    module = module_of(request)
    return {"status": "done",
            "summary": "As-built spec and release notes written; 2 memory candidates proposed (simulated).",
            "memory_candidates": [
                {"id": "M1", "level": "client", "sensitive": True,
                 "statement": f"{request['client']}: overrides of business rules are logged in the chatter.",
                 "evidence": f"Asked during analysis of run {request['run_id']}; confirmed at Gate 1."},
                {"id": "M2", "level": "client", "sensitive": False,
                 "statement": "In Odoo 16, list views are still written as <tree>; <list> arrives in Odoo 18.",
                 "evidence": "Lint flagged a <list> view in the first build attempt."}],
            "details": {"simulated": True,
                        "ts_asbuilt": f"# As-built spec: {request.get('project', '')}\n\nModule `{module}` as "
                                      "approved at Gate 1; no deviations.\n\n" + "\n".join(data_model(module)),
                        "release_notes": f"- New module {module}.", "module": module, "module_version": "20.0.1.0.0",
                        # what the runner reads from the merged module: here a new one with a group and a Python package
                        "deployment": deployment.markdown(module, {"version": "20.0.1.0.0", "python": ["num2words"], "programs": [], "scripts": [],
                                                                   "groups": {f"{module}.{module}_group_manager": "Credit limit manager"}},
                                                          None, True, oca=oca_dependencies(request))}}


def remember(request, outcome):
    if outcome == "failed":
        return failed("remember", "The memory repo could not be updated: push rejected", retryable=True)
    if outcome == "needs_input":
        return asked("remember")
    inp = request.get("input") or {}
    entries, built = inp.get("entries") or [], inp.get("as_built")
    slug = re.sub(r"[^a-z0-9]+", "-", request.get("project", "").lower()).strip("-")[:60] or "project"
    spec = f"projects/{slug}/specs/{request['run_id']}.md"
    lessons = f"{len(entries)} lesson{'s' if len(entries) != 1 else ''}" if entries else ""
    what = f"{lessons} and the as-built spec" if entries and built else lessons or "The as-built spec was"
    return {"status": "done", "commit": "3a7e3f1" + request["run_id"][-6:].replace("-", "0"),
            "files_changed": sorted({"client/lessons.md" if e.get("level") != "project" else f"projects/{slug}/lessons.md" for e in entries}
                                    | ({spec, "projects/specs.md"} if built else set())),
            "summary": f"{what} committed to the memory repo (simulated).",
            "details": {"simulated": True, "entries": len(entries), **({"spec": spec} if built else {})}}


# What a stage of this size typically costs with Claude, so tests can show the run report and reach the cost limit.
# Nothing is charged: n8n labels these as sample figures on test runs.
SAMPLE_COST_USD = {"analyse": 0.84, "build": 2.37, "review": 0.61, "retro": 0.33, "remember": 0.08}


def run(request, code_repo):
    """Sample result for a stage. Raises KeyError for a stage that has no simulation."""
    stage, outcome = request["stage"], request["simulate"]
    if outcome == "slow":
        outcome = "done"
    if stage == "analyse":
        result = analyse(request, outcome)
    elif stage == "build":
        result = build(request, outcome)
    elif stage == "review":
        result = review(request, outcome, code_repo)
    elif stage == "retro":
        result = retro(request, outcome)
    elif stage == "remember":
        result = remember(request, outcome)
    else:
        raise KeyError(stage)
    result.setdefault("cost_usd", SAMPLE_COST_USD[stage])
    return result
