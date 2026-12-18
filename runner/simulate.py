"""
Simulated stages, for test runs (request field "simulate": done | needs_input | failed).

They answer within seconds with realistic sample results that follow contract/result.schema.json, so the
whole n8n workflow (every gate, loop and failure path) can be tested without calling Claude, without
touching any repository and at no cost. Every simulated result says so: details.simulated = true and
"(simulated)" in the summary.

The same request fields drive them as the real stages, and what the human typed earlier (answers,
gate feedback) is echoed back, so a tester can see it travel through the loop.
"""
import re

QUESTIONS = [
    "Which user group may override the new rule (for example Sales Manager only)?",
    "Should existing records be corrected, or does the rule apply to new records only?",
    "When the rule is broken, should the user see a blocking error or a warning they can confirm?",
]


def module_name(project):
    slug = re.sub(r"[^a-z0-9]+", "_", (project or "demo").lower()).strip("_")[:30].strip("_")
    return f"x_{slug or 'demo'}"


def acceptance_criteria(project):
    return [
        f"AC-1 Given a record that breaks the rule in '{project}', when the user confirms it, then it is blocked with a clear message.",
        "AC-2 Given the same record, when a user of the override group confirms it, then it goes through and the override is logged.",
        "AC-3 Given a record that follows the rule, when the user confirms it, then nothing changes from standard behaviour.",
    ]


def failed(message, retryable=False):
    return {"status": "failed", "summary": f"{message} (simulated)",
            "error": {"code": "stage_error", "message": f"{message} (simulated)", "retryable": retryable}}


def analyse(request, outcome):
    project = request.get("project", "")
    data = request.get("input", {})
    if outcome == "needs_input":
        return {"status": "needs_input", "questions": QUESTIONS,
                "summary": f"{len(QUESTIONS)} questions must be answered before the technical spec can be written (simulated).",
                "details": {"simulated": True}}
    if outcome == "failed":
        return failed("The analysis could not read the functional spec")
    acs = acceptance_criteria(project)
    module = module_name(project)
    lines = [f"# Technical spec draft: {project}", "",
             f"Module: `{module}` (new, inherits the standard model; no core change).", "",
             "## Acceptance criteria", *[f"- {ac}" for ac in acs], "",
             "## Tests", *[f"- test_ac{i}_... covers AC-{i}" for i in range(1, len(acs) + 1)]]
    if data.get("answers"):
        lines += ["", "## Answers taken into account", data["answers"]]
    if data.get("gate1_feedback"):
        lines += ["", "## Gate 1 feedback applied", data["gate1_feedback"]]
    return {"status": "done",
            "summary": f"Technical spec draft ready: {len(acs)} acceptance criteria, 1 new module (simulated).",
            "details": {"simulated": True, "module": module, "ts_draft": "\n".join(lines),
                        "acceptance_criteria": acs}}


def build(request, outcome):
    module = module_name(request.get("project", ""))
    branch = f"run/{request['run_id']}"
    feedback = request.get("input", {}).get("review_feedback")
    note = f" Reviewer feedback applied: {feedback}" if feedback else ""
    if outcome == "failed":
        result = failed("Gate 2 checks still failing after 5 attempts")
        result.update(branch=branch, checks={
            "lint": {"ok": True, "summary": "0 issues"},
            "install": {"ok": True, "summary": "installed in a fresh database"},
            "tests": {"ok": False, "summary": "3 of 4 passed; test_ac2_override_by_manager failed"},
            "coverage": {"ok": False, "summary": "72% (80% needed)"},
            "outside_module": {"ok": True, "summary": "no change outside the module"},
            "ac_tests": {"ok": True, "summary": "AC-1 to AC-3 each have a test"}})
        return result
    if outcome == "needs_input":
        return {"status": "needs_input", "questions": ["The approved spec and the existing code disagree on the "
                                                       "field name. Which one is right?"],
                "summary": "1 question before the build can go on (simulated).", "details": {"simulated": True}}
    return {"status": "done", "branch": branch,
            "summary": f"Built {module} on branch {branch}; all Gate 2 checks passed (simulated).{note}",
            "checks": {
                "lint": {"ok": True, "summary": "0 issues"},
                "install": {"ok": True, "summary": "installed in a fresh database"},
                "tests": {"ok": True, "summary": "4 of 4 passed"},
                "coverage": {"ok": True, "summary": "91% (80% needed)"},
                "outside_module": {"ok": True, "summary": "no change outside the module"},
                "ac_tests": {"ok": True, "summary": "AC-1 to AC-3 each have a test"}},
            "details": {"simulated": True, "module": module}}


def review(request, outcome, code_repo):
    if outcome == "failed":
        return failed("The review could not finish: the runner lost its connection to GitHub", retryable=True)
    if outcome == "needs_input":
        return {"status": "needs_input", "questions": ["The reviewer found a design choice that needs your "
                                                       "decision. Keep it?"],
                "summary": "1 question from the reviewer (simulated).", "details": {"simulated": True}}
    repo_page = re.sub(r"\.git$", "", code_repo)
    return {"status": "done", "branch": f"run/{request['run_id']}",
            "summary": "Review passed; 2 findings fixed; pull request opened (simulated: the link opens the "
                       "repository's pull request list).",
            "pull_request": {"url": f"{repo_page}/pulls"},
            "details": {"simulated": True, "findings_fixed": 2}}


def retro(request, outcome):
    if outcome == "failed":
        return failed("The retro could not write the as-built spec")
    if outcome == "needs_input":
        return {"status": "needs_input", "questions": ["Was the override group change agreed with the client "
                                                       "in writing?"],
                "summary": "1 question before the as-built spec can be finished (simulated).",
                "details": {"simulated": True}}
    module = module_name(request.get("project", ""))
    return {"status": "done",
            "summary": "As-built spec written; 2 memory candidates proposed (simulated).",
            "memory_candidates": [
                {"id": "M1", "level": "client",
                 "text": f"{request['client']}: overrides of business rules are logged in the chatter.",
                 "evidence": f"Asked during analysis of run {request['run_id']}; confirmed at Gate 1."},
                {"id": "M2", "level": "global",
                 "text": "In Odoo 20, use <list> views, not <tree>.",
                 "evidence": "Lint flagged a <tree> view in the first build attempt."}],
            "details": {"simulated": True,
                        "ts_asbuilt": f"# As-built spec: {request.get('project', '')}\n\nModule `{module}` as "
                                      "approved at Gate 1; no deviations."}}


def run(request, code_repo):
    """Sample result for a stage. Raises KeyError for a stage that has no simulation."""
    stage, outcome = request["stage"], request["simulate"]
    if stage == "analyse":
        return analyse(request, outcome)
    if stage == "build":
        return build(request, outcome)
    if stage == "review":
        return review(request, outcome, code_repo)
    if stage == "retro":
        return retro(request, outcome)
    raise KeyError(stage)
