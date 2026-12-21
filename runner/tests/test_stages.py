"""
Tests for the real stages (runner/stages.py) without spending money: Claude Code is replaced by a scripted stand-in,
GitHub by local git repositories and a pretend REST API. The Gate 2 checks are real: the module the stand-in
"writes" is installed and tested on Odoo in a fresh database on odoo-test-db, so run this inside the runner:

    docker cp runner/tests/test_stages.py code-automation-runner-1:/tmp/test_stages.py
    docker exec code-automation-runner-1 python3 /tmp/test_stages.py

With ODOO_CHECK_URL set (as in the runner), the checks run in the Gate 2 sandbox, as in a real run.
It goes through a whole run (questions, answers, draft, build, review with the pull request, retro, remember) and
the ways a stage can fail: Gate 2 failing, a change outside the module, Claude Code's spending cap, an unreadable
answer, the app not installed, the wrong Odoo version. Every result is checked against result.schema.json.
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("CONTRACT_DIR", os.path.join(RUNNER, "contract"))
os.environ.setdefault("JOBS_DIR", tempfile.mkdtemp(prefix="jobs-"))
sys.path.insert(0, RUNNER)
import app      # noqa: E402
import stages   # noqa: E402

# under /work in the runner, where the Gate 2 sandbox (ODOO_CHECK_URL) can see the workspaces
TMP = tempfile.mkdtemp(prefix="stages-test-", dir="/work" if os.access("/work", os.W_OK) else None)
BIN = os.path.join(TMP, "bin")
REMOTES = os.path.join(TMP, "remotes")
SCENARIO = os.path.join(BIN, "scenario.json")
CALLS = os.path.join(BIN, "calls.jsonl")
CODE_URL, MEMORY_URL = "https://github.com/acme-co/acme-addons.git", "https://github.com/our-co/memory-acme.git"
MODULE = "x_credit_limit"

FAKE_CLAUDE = r'''#!/usr/bin/env python3
"""Stands in for Claude Code: does what the scenario says, in the workspace (cwd), and answers like claude -p."""
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
schema = json.loads(argv[argv.index("--json-schema") + 1])
props = schema["properties"]
stage = ("analyse" if "ts_draft" in props else "retro" if "memory_candidates" in props
         else "build" if "failed" in props["status"]["enum"] else "review")
sc = json.load(open(os.path.join(here, "scenario.json")))
with open(os.path.join(here, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"stage": stage, "argv": argv, "env": sorted(os.environ), "cwd": os.getcwd()}) + "\n")
mode = sc.get(stage, "done")
def reply(answer, cost=0.5, **extra):
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 4, "result": "",
                      "structured_output": answer, "session_id": f"sess-{stage}-{len(open(os.path.join(here, 'calls.jsonl')).readlines())}",
                      "total_cost_usd": cost, **extra}))
def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").write(text)
M = "repo/x_credit_limit"
if mode == "budget":
    print(json.dumps({"type": "result", "subtype": "error_max_budget_usd", "is_error": True, "total_cost_usd": 40.02,
                      "session_id": "sess-capped"}))
    sys.exit(1)
if mode == "garbage":
    print("Something went wrong before the answer")
    sys.exit(1)
if stage == "analyse":
    if mode == "questions":
        reply({"status": "needs_input", "summary": "Two points are open.", "questions": ["1. Which currency?", "2. Who may override?"]})
    else:
        reply({"status": "done", "summary": "Credit limit on customers.", "module": "x_credit_limit",
               "ts_draft": "# TS\n\n## Acceptance criteria\n\n- AC-1 Given a limit, when the amount is under it, then it passes.\n"
                           "- AC-2 Given a limit, when the amount is over it, then it is refused.\n",
               "acceptance_criteria": ["AC-1 under the limit passes", "AC-2 over the limit is refused"],
               "category": {"value": "enhancement", "reason": "Changes how sales orders behave."}})
elif stage == "build":
    write(M + "/__init__.py", "from . import models\n")
    write(M + "/models/__init__.py", "from . import res_partner\n")
    write(M + "/__manifest__.py", repr({"name": "Customer credit limit", "version": "20.0.1.0.0", "license": "LGPL-3",
                                        "depends": ["base"], "data": [], "installable": True}) + "\n")
    write(M + "/models/res_partner.py", (
        "from odoo import fields, models\nfrom odoo.exceptions import UserError\n\n\n"
        "class ResPartner(models.Model):\n    _inherit = 'res.partner'\n\n"
        "    x_credit_limit = fields.Float(string='Credit limit')\n\n"
        "    def x_check_credit(self, amount):\n        self.ensure_one()\n"
        "        if self.x_credit_limit and amount > self.x_credit_limit:\n"
        "            raise UserError(self.env._('The amount is over the credit limit.'))\n        return True\n"))
    over = "UserError" if mode != "bad" else "ValueError"     # bad: the AC-2 test expects the wrong exception
    write(M + "/tests/__init__.py", "from . import test_credit_limit\n")
    write(M + "/tests/test_credit_limit.py", (
        "from odoo.exceptions import UserError\nfrom odoo.tests import TransactionCase\n\n\n"
        "class TestCreditLimit(TransactionCase):\n"
        "    def test_ac1_under_limit(self):\n        \"\"\"AC-1\"\"\"\n"
        "        partner = self.env['res.partner'].create({'name': 'A', 'x_credit_limit': 100})\n"
        "        self.assertTrue(partner.x_check_credit(50))\n\n"
        "    def test_ac2_over_limit(self):\n        \"\"\"AC-2\"\"\"\n"
        "        partner = self.env['res.partner'].create({'name': 'B', 'x_credit_limit': 100})\n"
        f"        with self.assertRaises({over}):\n            partner.x_check_credit(150)\n"))
    if mode == "bad":
        write("repo/README.md", "changed outside the module\n")
    if mode == "nothing":
        import shutil; shutil.rmtree(M)
    reply({"status": "done", "summary": "Built the credit limit with two tests.", "report": "- model field and check\n"}, cost=2.25)
elif stage == "review":
    path = M + "/models/res_partner.py"
    text = open(path).read()
    if mode == "breaks":
        text = text.replace("return True", "return None")
    open(path, "w").write(text.replace("    def x_check_credit(self, amount):\n",
                                       "    def x_check_credit(self, amount):\n        \"\"\"Refuses amounts over the limit.\"\"\"\n"))
    reply({"status": "done", "summary": "One finding, fixed.", "report": "- Missing docstring on x_check_credit: fixed."}, cost=0.61)
elif stage == "retro":
    reply({"status": "done", "summary": "Built as specified.", "ts_asbuilt": "# TS as built\n\nNo differences.",
           "release_notes": "- Customers have a credit limit.",
           "memory_candidates": [
               {"id": "M1", "statement": "Use self.env._ for messages.", "level": "global", "evidence": "res_partner.py"},
               {"id": "M2", "statement": "ACME's limit is 100 EUR.", "level": "global", "sensitive": True},
               {"id": "M1", "statement": "duplicate id", "level": "client"},
               {"id": "M 3!", "statement": "Odd id", "level": "nonsense"},
               {"id": "M4", "statement": "  ", "level": "client"}]}, cost=0.33)
'''


def sh(*args, cwd=None):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def make_remote(name, files):
    bare = os.path.join(REMOTES, name + ".git")
    seed = os.path.join(TMP, "seed-" + name.replace("/", "-"))
    sh("git", "init", "-q", "--bare", "-b", "main", bare)
    sh("git", "init", "-q", "-b", "main", seed)
    for rel, text in files.items():
        os.makedirs(os.path.dirname(os.path.join(seed, rel)) or seed, exist_ok=True)
        with open(os.path.join(seed, rel), "w") as f:
            f.write(text)
    sh("git", "add", "-A", cwd=seed)
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "start", cwd=seed)
    sh("git", "push", "-q", bare, "main", cwd=seed)
    return bare


class FakeGitHub:
    def __init__(self):
        self.installed = {"acme-co/acme-addons", "our-co/memory-acme"}
        self.tokens, self.pulls, self.calls = [], {}, []

    def installation_for(self, repo):
        return 7 if repo in self.installed else None

    def installation_token(self, installation, repos, permissions):
        self.tokens.append((tuple(repos), dict(permissions)))
        return "ghs_test_token"

    def github(self, method, path, auth, body=None, timeout=30):
        self.calls.append((method, path, body))
        if method == "GET" and "/pulls?" in path:
            return 200, [p for p in self.pulls.values() if p["state"] == "open"]
        if method == "POST" and path.endswith("/pulls"):
            n = len(self.pulls) + 1
            self.pulls[n] = {"number": n, "state": "open", "html_url": f"https://github.com/acme-co/acme-addons/pull/{n}", **body}
            return 201, self.pulls[n]
        if method == "PATCH":
            n = int(path.rsplit("/", 1)[1])
            self.pulls[n].update(body)
            return 200, self.pulls[n]
        return 404, {"message": "Not Found"}


GH = FakeGitHub()


def helpers():
    names = ("GIT_CREDENTIAL_HELPER", "StageError", "GitHubError", "GitHubNotSetUp", "failure", "repo_name",
             "run_process", "base_env", "stage_timeout_seconds", "db_password")
    h = type("H", (), {n: (staticmethod(getattr(app, n)) if callable(getattr(app, n)) and not isinstance(getattr(app, n), type)
                           else getattr(app, n)) for n in names})
    h.WORK_DIR = os.path.join(TMP, "work")
    h.log = staticmethod(lambda event, **f: None)
    h.github = staticmethod(GH.github)
    h.installation_for = staticmethod(GH.installation_for)
    h.installation_token = staticmethod(GH.installation_token)
    h.claude_auth = staticmethod(lambda: ({"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat-test"}, "subscription_token"))
    return h


def scenario(**modes):
    with open(SCENARIO, "w") as f:
        json.dump(modes, f)


def calls():
    if not os.path.exists(CALLS):
        return []
    with open(CALLS) as f:
        return [json.loads(line) for line in f]


def request(run_id, stage, **inp):
    return {"contract_version": "1", "request_id": f"{run_id}-{stage}-1", "run_id": run_id, "stage": stage,
            "client": "acme", "project": "Customer credit limit", "category": "enhancement", "base_branch": "main",
            "requested_by": "ana@example.com", "resume_url": "http://n8n/webhook-waiting/1",
            "client_profile": {"code_repo": CODE_URL, "memory_repo": MEMORY_URL, "version": "20.0", "edition": "community"},
            "input": inp}


def setUpModule():
    os.makedirs(BIN)
    with open(os.path.join(BIN, "claude"), "w") as f:
        f.write(FAKE_CLAUDE)
    os.chmod(os.path.join(BIN, "claude"), stat.S_IRWXU)
    os.environ["PATH"] = BIN + os.pathsep + os.environ["PATH"]
    make_remote("acme-co/acme-addons", {"README.md": "ACME addons\n"})
    make_remote("our-co/memory-acme", {"client/conventions.md": "# Conventions\n\n- Module names start with x_.\n"})
    stages.GIT_BASE_URL = "file://" + REMOTES
    stages.CHECK_SCRIPT = os.path.join(RUNNER, "adapters", "odoo", "check.py")
    if not os.path.exists(stages.CHECK_SCRIPT):                       # running from the repository, not the image
        stages.CHECK_SCRIPT = os.path.join(os.path.dirname(RUNNER), "adapters", "odoo", "check.py")
    stages.PROMPTS_DIR = os.path.join(RUNNER, "prompts")
    stages.PLAYBOOKS_DIR = os.path.join(TMP, "no-playbooks")


def tearDownModule():
    if not os.environ.get("KEEP_TMP"):
        shutil.rmtree(TMP, ignore_errors=True)


class Stages(unittest.TestCase):
    table = None

    @classmethod
    def setUpClass(cls):
        cls.table = stages.make(helpers())

    def run_stage(self, req):
        job = {"request": req, "started_at": app.now_iso()}
        fields = self.table[req["stage"]][1](job)
        result = app.make_result(job, fields)
        self.assertNotEqual(result.get("error", {}).get("code"), "invalid_output", result.get("error"))
        return result

    def remote_log(self, name, ref):
        return sh("git", "--git-dir", os.path.join(REMOTES, name + ".git"), "log", "--format=%s", ref)

    def test_1_whole_run(self):
        run = "R-20261220-0001"
        scenario(analyse="questions")
        r = self.run_stage(request(run, "analyse"))
        self.assertEqual(r["status"], "needs_input")
        self.assertEqual(r["questions"], ["1. Which currency?", "2. Who may override?"])
        self.assertEqual(r["cost_usd"], 0.5)
        first = calls()[-1]
        self.assertNotIn("--resume", first["argv"])
        self.assertNotIn("--bare", first["argv"], "a subscription token is never used with --bare")
        self.assertIn("--max-budget-usd", first["argv"])
        a = first["argv"]
        self.assertEqual((a[a.index("--model") + 1], a[a.index("--effort") + 1]), ("claude-opus-5-5", "high"))
        self.assertEqual(r["agent"], {"model": "claude-opus-5-5", "effort": "high"}, "the result names the model")
        tools = first["argv"][first["argv"].index("--allowedTools") + 1:]
        self.assertNotIn("Edit", tools, "analyse only reads")
        self.assertFalse([k for k in first["env"] if k.startswith("GH_") or "GITHUB" in k], "the agent never gets a GitHub token")
        if os.environ.get("ODOO_CHECK_URL"):
            self.assertNotIn("PGPASSWORD", first["env"], "with the sandbox the agent needs no database password")
        argv = first["argv"]
        denied = argv[argv.index("--disallowedTools") + 1:]
        self.assertIn("Read(//run/**)", denied)
        ws = first["cwd"]
        self.assertTrue(os.path.exists(os.path.join(ws, "CLAUDE.md")))
        self.assertTrue(os.path.exists(os.path.join(ws, "memory", "client", "conventions.md")))
        self.assertFalse(sh("git", "-C", os.path.join(ws, "repo"), "config", "--get-regexp", "credential|token|url",
                            cwd=ws) .count("ghs_"), "the token is never written to .git/config")

        scenario()
        r = self.run_stage(request(run, "analyse", answers="1. EUR\n2. Sales managers"))
        self.assertEqual(r["status"], "done")
        self.assertIn("--resume", calls()[-1]["argv"], "answers continue the analyse session")
        self.assertEqual(r["details"]["module"], MODULE)
        self.assertEqual(r["details"]["category"]["value"], "enhancement")
        self.assertTrue(os.path.exists(os.path.join(ws, "report", "ts_draft_v1.md")))
        analyse_session = r["session_id"]

        for hook in ("pre-commit", "pre-push", "post-checkout"):     # planted hooks must never run
            path = os.path.join(ws, "repo", ".git", "hooks", hook)
            with open(path, "w") as f:
                f.write(f"#!/bin/sh\ntouch {TMP}/hook-ran-{hook}\n")
            os.chmod(path, stat.S_IRWXU)
        r = self.run_stage(request(run, "build", resume_session=analyse_session))
        self.assertEqual(r["status"], "done", json.dumps(r.get("checks"), indent=1) + str(r.get("error")))
        self.assertFalse([n for n in os.listdir(TMP) if n.startswith("hook-ran")], "a git hook in the repo ran")
        argv = calls()[-1]["argv"]
        self.assertEqual(argv[argv.index("--resume") + 1], analyse_session, "the first build continues analyse")
        self.assertEqual(set(r["checks"]), {"manifest", "lint", "install", "tests", "coverage", "outside_module", "ac_tests"})
        self.assertIn("2 of 2 passed", r["checks"]["tests"]["summary"])
        self.assertTrue(all(f.startswith(MODULE + "/") for f in r["files_changed"]), r["files_changed"])
        self.assertEqual(r["branch"], f"run/{run}")
        self.assertIn("Gate 2 passed", self.remote_log("acme-co/acme-addons", f"run/{run}"))
        self.assertEqual(r["cost_usd"], 2.25)
        self.assertIn(("acme-addons",), [t[0] for t in GH.tokens])

        r = self.run_stage(request(run, "review"))
        self.assertEqual(r["status"], "done")
        self.assertEqual(r["pull_request"]["number"], 1)
        self.assertEqual(r["summary"], "One finding, fixed. The runner committed the reviewer's fixes. Pull request #1 is open.")
        pr = GH.pulls[1]
        self.assertEqual((pr["head"], pr["base"]), (f"run/{run}", "main"))
        self.assertIn("Gate 2: automated checks", pr["body"])
        self.assertIn("Missing docstring", pr["body"])
        self.assertIn("review fixes", self.remote_log("acme-co/acme-addons", f"run/{run}"))
        self.assertIn({"contents": "write", "pull_requests": "write"}, [t[1] for t in GH.tokens])

        r = self.run_stage(request(run, "review"))          # a second review updates the same pull request
        self.assertEqual(r["pull_request"]["number"], 1)
        self.assertEqual(len(GH.pulls), 1)

        r = self.run_stage(request(run, "retro"))
        self.assertEqual(r["status"], "done")
        cands = {c["id"]: c for c in r["memory_candidates"]}
        self.assertEqual(set(cands), {"M1", "M2", "M3"})
        self.assertEqual(cands["M2"]["level"], "client", "a sensitive lesson can never be global")
        self.assertEqual(cands["M3"]["level"], "project")
        self.assertEqual(r["details"]["release_notes"], "- Customers have a credit limit.")
        self.assertTrue(os.path.exists(os.path.join(ws, "report", "ts_asbuilt.md")))

        r = self.run_stage(request(run, "remember", entries=[
            {"id": "M1", "statement": "Use self.env._ for messages.", "level": "global", "curator": "dev-c"},
            {"id": "M2", "statement": "ACME's limit is 100 EUR.", "level": "client", "edited": True}]))
        self.assertEqual(r["status"], "done")
        self.assertEqual(r["files_changed"], ["client/lessons.md", "global/lessons.md"])
        self.assertIn("2 lesson(s) kept at Gate 5", self.remote_log("our-co/memory-acme", "main"))
        shown = sh("git", "--git-dir", os.path.join(REMOTES, "our-co/memory-acme.git"), "show", "main:client/lessons.md")
        self.assertIn("ACME's limit is 100 EUR.", shown)
        self.assertIn("(edited)", shown)
        self.assertIn("Module names start with x_.", sh("git", "--git-dir", os.path.join(REMOTES, "our-co/memory-acme.git"),
                                                       "show", "main:client/conventions.md"), "earlier memory is kept")
        self.assertNotIn("agent", r, "remember calls no agent, so its result names no model")
        used = {c["stage"]: (c["argv"][c["argv"].index("--model") + 1], c["argv"][c["argv"].index("--effort") + 1])
                for c in calls()}
        self.assertEqual(used, {"analyse": ("claude-opus-5-5", "high"), "build": ("claude-opus-5-5", "high"),
                                "review": ("claude-opus-5-5", "high"), "retro": ("claude-sonnet-5-5", "medium")})

    def test_6_model_settings(self):
        saved = dict(stages.STAGE_MODEL), dict(stages.STAGE_EFFORT)
        try:
            stages.STAGE_MODEL["build"], stages.STAGE_EFFORT["build"] = "claude-sonnet-5-5", "xhigh"
            a = stages.claude_argv("build", "p", "s", "oauth")
            self.assertEqual((a[a.index("--model") + 1], a[a.index("--effort") + 1]), ("claude-sonnet-5-5", "xhigh"))
            self.assertEqual(stages.stage_settings_errors(), [])
            self.assertEqual(stages.agent_used({"modelUsage": {"claude-haiku-5-5": {}, "claude-sonnet-5-5": {}}}, "build"),
                             {"model": "claude-sonnet-5-5", "effort": "xhigh"}, "the configured model when it ran")
            self.assertEqual(stages.agent_used({"modelUsage": {"claude-opus-5-5-20270101": {}}}, "build")["model"],
                             "claude-opus-5-5-20270101", "what Claude Code reports when an alias or another id ran")
            stages.STAGE_EFFORT["build"] = "extreme"
            self.assertEqual(len(stages.stage_settings_errors()), 1)
            self.assertFalse(app.check_agent_settings()["ok"])
            run = "R-20261220-0006"
            self.prepared(run)
            scenario(build="done")
            n = len(calls())
            r = self.run_stage(request(run, "build"))
            self.assertEqual(r["status"], "failed")
            self.assertIn("STAGE_EFFORT_BUILD", r["summary"])
            self.assertEqual(len(calls()), n, "Claude is not called with a setting it would refuse")
        finally:
            stages.STAGE_MODEL.update(saved[0])
            stages.STAGE_EFFORT.update(saved[1])
        self.assertTrue(app.check_agent_settings()["ok"])

    def prepared(self, run):
        """A workspace as analyse leaves it, without calling analyse."""
        ws = os.path.join(TMP, "work", run)
        os.makedirs(os.path.join(ws, "report"), exist_ok=True)
        with open(os.path.join(ws, "run.json"), "w") as f:
            json.dump({"module": MODULE}, f)
        with open(os.path.join(ws, "report", "ts_draft_v1.md"), "w") as f:
            f.write("- AC-1 under\n- AC-2 over\n- AC-3 a criterion nobody tested\n")
        return ws

    def test_2_gate2_fails(self):
        run = "R-20261220-0002"
        self.prepared(run)
        scenario(build="bad")
        r = self.run_stage(request(run, "build"))
        self.assertEqual(r["status"], "failed")
        failing = {k for k, c in r["checks"].items() if not c["ok"]}
        self.assertEqual(failing, {"tests", "outside_module", "ac_tests"}, json.dumps(r["checks"], indent=1))
        self.assertIn("README.md", r["checks"]["outside_module"]["summary"])
        self.assertIn("AC-3", r["checks"]["ac_tests"]["summary"])
        self.assertIn("1 of 2 failed", r["checks"]["tests"]["summary"])
        self.assertFalse(r["error"]["retryable"])
        self.assertIn("Gate 2 failing", self.remote_log("acme-co/acme-addons", f"run/{run}"),
                      "a failing build is still pushed, so people can see it")
        self.assertNotIn("--resume", calls()[-1]["argv"])
        scenario()
        r = self.run_stage(request(run, "build"))       # the retry goes on from the first build's session
        self.assertIn("--resume", calls()[-1]["argv"])

    def test_3_review_fix_that_breaks_gate2_is_dropped(self):
        run = "R-20261220-0003"
        ws = self.prepared(run)
        with open(os.path.join(ws, "report", "ts_draft_v1.md"), "w") as f:
            f.write("- AC-1 under\n- AC-2 over\n")
        scenario()
        self.assertEqual(self.run_stage(request(run, "build"))["status"], "done")
        scenario(review="breaks")
        r = self.run_stage(request(run, "review"))
        self.assertEqual(r["status"], "done")
        self.assertIn("were not kept", r["report"])
        self.assertIn("broke Gate 2, so the runner did not keep them. Pull request #", r["summary"])
        self.assertNotIn("review fixes", self.remote_log("acme-co/acme-addons", f"run/{run}"))

    def test_4_agent_failures_keep_the_cost(self):
        run = "R-20261220-0004"
        scenario(analyse="budget")
        r = self.run_stage(request(run, "analyse"))
        self.assertEqual(r["status"], "failed")
        self.assertEqual(r["cost_usd"], 40.02)
        self.assertFalse(r["error"]["retryable"])
        self.assertIn("spending cap", r["summary"])
        scenario(analyse="garbage")
        r = self.run_stage(request(run, "analyse"))
        self.assertEqual(r["status"], "failed")
        self.assertTrue(r["error"]["retryable"])
        self.prepared(run)
        scenario(build="nothing")
        r = self.run_stage(request(run, "build"))
        self.assertEqual(r["status"], "failed")
        self.assertIn("changed no file", r["summary"])

    def test_5_refusals(self):
        req = request("R-20261220-0005", "analyse")
        req["client_profile"]["version"] = "16.0"
        with self.assertRaises(app.StageError) as e:
            self.table["analyse"][1]({"request": req})
        self.assertIn("Odoo 16.0", str(e.exception))
        req = request("R-20261220-0005", "analyse")
        req["client_profile"]["code_repo"] = "https://github.com/acme-co/not-installed.git"
        with self.assertRaises(app.StageError) as e:
            self.table["analyse"][1]({"request": req})
        self.assertIn("not installed", str(e.exception))
        req = request("R-20261220-0005", "build")
        with self.assertRaises(app.StageError) as e:
            self.table["build"][1]({"request": req})
        self.assertIn("run analyse first", str(e.exception))
        self.assertTrue(self.table["remember"][0]({}))
        self.assertTrue(self.table["remember"][0]({"entries": [{"statement": ""}]}))
        self.assertEqual(self.table["remember"][0]({"entries": [{"statement": "x"}]}), [])


@unittest.skipUnless(os.environ.get("ODOO_CHECK_URL"), "no Gate 2 sandbox (ODOO_CHECK_URL)")
class Sandbox(unittest.TestCase):
    def post(self, body):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(os.environ["ODOO_CHECK_URL"] + "/check", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=60) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_refuses_what_is_not_a_run_workspace(self):
        ws = tempfile.mkdtemp(dir=TMP)
        for body in ({"cwd": "/tmp", "argv": ["--repo", "repo", "--module", MODULE]},
                     {"cwd": "/work/jobs", "argv": ["--repo", "repo", "--module", MODULE]},
                     {"cwd": ws, "argv": ["--repo", "../../etc", "--module", MODULE]},
                     {"cwd": ws, "argv": ["--report", "/run/x.log", "--module", MODULE]},
                     {"cwd": ws, "argv": ["--repo", "repo", "--module", MODULE, "--evil"]},
                     {"cwd": ws, "argv": "--repo repo"}):
            code, data = self.post(body)
            self.assertEqual(code, 400, (body, data))

    def test_sandbox_has_no_secrets(self):
        """Code run by the checks (the module's own code) finds no GitHub key, Claude credential or runner token."""
        ws = tempfile.mkdtemp(dir=TMP)
        mod = os.path.join(ws, "repo", "x_probe")
        os.makedirs(os.path.join(mod, "tests"))
        files = {"__init__.py": "", "__manifest__.py": repr({"name": "Probe", "version": "20.0.1.0.0", "license": "LGPL-3",
                                                              "depends": ["base"]}),
                 "tests/__init__.py": "from . import test_probe\n",
                 "tests/test_probe.py": (
                     "import os\nfrom odoo.tests import TransactionCase\n\n\nclass TestProbe(TransactionCase):\n"
                     "    def test_probe(self):\n"
                     "        found = [p for p in ('/run/github-app/private-key.pem', '/run/secrets/claude_credential',\n"
                     "                 '/run/secrets/runner_token') if os.path.exists(p)]\n"
                     "        found += [k for k in os.environ if 'CLAUDE' in k or 'ANTHROPIC' in k or k.startswith('GH_')]\n"
                     "        self.assertEqual(found, [])\n")}
        for rel, text in files.items():
            with open(os.path.join(mod, rel), "w") as f:
                f.write(text)
        sh("git", "init", "-q", os.path.join(ws, "repo"))
        code, data = self.post({"cwd": ws, "argv": ["--repo", "repo", "--module", "x_probe"]})
        self.assertEqual(code, 200, data)
        checks = json.loads(data["stdout"].strip().splitlines()[-1])["checks"]
        self.assertTrue(checks["tests"]["ok"], checks["tests"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
