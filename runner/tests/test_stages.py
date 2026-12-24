"""
Tests for the real stages (runner/stages.py) without spending money: Claude Code is replaced by a scripted stand-in,
GitHub by local git repositories and a pretend REST API. The Gate 2 checks are real: the module the stand-in
"writes" is installed and tested on Odoo in a fresh database on odoo-test-db, so run this inside the runner:

    docker cp runner/tests/test_stages.py code-automation-runner-1:/tmp/test_stages.py
    docker exec code-automation-runner-1 python3 /tmp/test_stages.py

With ODOO_CHECK_URL set (as in the runner), the checks run in the Gate 2 sandbox, as in a real run: it gets a copy of
the files, and the fake libraries are sent along (CHECK_LIBRARY_ROOT), as it cannot see this test's folder.
It goes through a whole run (questions, answers, draft, build, review with the pull request, retro, remember) and
the ways a stage can fail: Gate 2 failing, a change outside the module, Claude Code's spending cap, an unreadable
answer, the app not installed, the wrong Odoo version. Every result is checked against result.schema.json.

OCA: a fake OCA library is built from local git repositories (refs_sync with file:// URLs, never GitHub): the agent
reads only the client's OCA repositories, Gate 2 installs a module that depends on an OCA module, a dependency on an
OCA repository the client does not run fails with a clear message, and a client without OCA works as before.

Versions and editions: an Odoo 16.0 client gets the Odoo 16 source, rules and OCA branch, and its build is installed
and tested on real Odoo 16 in the 16.0 sandbox (ODOO_CHECK_URL_16). Odoo Enterprise is a fake, local git repository
(never the real one): an Enterprise client may depend on its modules and Gate 2 installs them; a Community client is
told plainly that it may not; without Enterprise configured, Enterprise clients are checked with Community only.
"""
import base64
import concurrent.futures
import glob
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import urllib.parse
import zipfile
from datetime import datetime
from unittest import mock

RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("CONTRACT_DIR", os.path.join(RUNNER, "contract"))
os.environ.setdefault("JOBS_DIR", tempfile.mkdtemp(prefix="jobs-"))
sys.path.insert(0, RUNNER)
import app      # noqa: E402
import refs_sync  # noqa: E402
import stages   # noqa: E402

# under /work in the runner, as real workspaces are
TMP = tempfile.mkdtemp(prefix="stages-test-", dir="/work" if os.access("/work", os.W_OK) else None)
BIN = os.path.join(TMP, "bin")
REMOTES = os.path.join(TMP, "remotes")
SCENARIO = os.path.join(BIN, "scenario.json")
CALLS = os.path.join(BIN, "calls.jsonl")
CODE_URL, MEMORY_URL = "https://github.com/acme-co/acme-addons.git", "https://github.com/our-co/memory-acme.git"
MODULE = "x_credit_limit"
REFS_ROOT = os.path.join(TMP, "refs")                      # the fake shared library: <TMP>/refs/oca-20.0/<repo>/
LIBRARY = refs_sync.library("20.0", REFS_ROOT)
ENTERPRISE_BARE = os.path.join(REMOTES, "odoo", "enterprise.git")

# A made-up token as the scripted Claude writes it, put together here so that no file holds one
MADE_UP = re.sub("[^A-Za-z0-9]", "", base64.b64encode(hashlib.sha512(b"made up").digest()).decode())[:36]

FAKE_CLAUDE = r'''#!/usr/bin/env python3
"""Stands in for Claude Code: does what the scenario says, in the workspace (cwd), and answers like claude -p."""
import base64, hashlib, json, os, re, sys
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
resumed = argv[argv.index("--resume") + 1] if "--resume" in argv else None
def session_total(session, cost):
    """Like the real one: a resumed session keeps its id and reports the cost of all its calls so far."""
    path = os.path.join(here, "session_totals.json")
    totals = json.load(open(path)) if os.path.exists(path) else {}
    totals[session] = round((totals.get(session, 0) if resumed else 0) + cost, 6)
    json.dump(totals, open(path, "w"))
    return totals[session]
def reply(answer, cost=0.5, **extra):
    session = resumed or f"sess-{stage}-{len(open(os.path.join(here, 'calls.jsonl')).readlines())}"
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 4, "result": "",
                      "structured_output": answer, "session_id": session,
                      "total_cost_usd": session_total(session, cost), **extra}))
def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").write(text)
M = "repo/x_credit_limit"
MADE_UP = re.sub("[^A-Za-z0-9]", "", base64.b64encode(hashlib.sha512(b"made up").digest()).decode())[:36]
try:
    SERIES = json.load(open("oca.json")).get("series") or "20.0"     # the client's Odoo version, as the runner wrote it
except (OSError, ValueError):
    SERIES = "20.0"
if mode == "budget":
    print(json.dumps({"type": "result", "subtype": "error_max_budget_usd", "is_error": True,
                      "session_id": resumed or "sess-capped", "total_cost_usd": session_total(resumed or "sess-capped", 40.02)}))
    sys.exit(1)
if mode == "garbage":
    print("Something went wrong before the answer")
    sys.exit(1)
if stage == "analyse":
    if mode == "questions":
        reply({"status": "needs_input", "summary": "Two points are open.", "questions": ["1. Which currency?", "2. Who may override?"]})
    elif mode == "propose":
        reply({"status": "done", "summary": "Credit limit, reusing the client's OCA partner module.", "module": "x_credit_limit",
               "ts_draft": "# TS\n\n## OCA modules reused, or why not\n\n- partner_ext\n\n- AC-1 under\n- AC-2 over\n",
               "acceptance_criteria": ["AC-1 under the limit passes", "AC-2 over the limit is refused"],
               "category": {"value": "enhancement", "reason": "Changes how sales orders behave."},
               "oca_proposals": [
                   {"repo": "OCA/sale-extras", "modules": ["sale_extra_thing"], "reason": "Does half of it.",
                    "fallback": "A field in the module."},
                   {"repo": "old-stuff", "modules": ["old_thing"], "reason": "Older idea."},
                   {"repo": "sale-extras", "modules": ["sale_extra_thing"], "reason": "the same twice"},
                   {"repo": "partner-tools", "modules": ["partner_ext"], "reason": "already the client's"},
                   {"repo": "sale-extras/../x", "modules": ["a"], "reason": "not a name"}]})
    else:
        reply({"status": "done", "summary": "Credit limit on customers.", "module": "x_credit_limit",
               "ts_draft": "# TS\n\n## Acceptance criteria\n\n- AC-1 Given a limit, when the amount is under it, then it passes.\n"
                           "- AC-2 Given a limit, when the amount is over it, then it is refused.\n",
               "acceptance_criteria": ["AC-1 under the limit passes", "AC-2 over the limit is refused"],
               "category": {"value": "enhancement", "reason": "Changes how sales orders behave."}})
elif stage == "build":
    write(M + "/__init__.py", "from . import models\n")
    write(M + "/__pycache__/left.cpython-312.pyc", "compiled\n")       # left by a check or by the agent
    write(M + "/models/__init__.py", "from . import res_partner\n")
    depends = {"oca": ["base", "partner_ext"], "unlisted": ["base", "sale_extra_thing"],
               "pypkg": ["base", "partner_needs_pkg"], "unknown": ["base", "no_such_module_anywhere"],
               "enterprise": ["base", "x_ee_feature"]}.get(mode, ["base"])
    write(M + "/__manifest__.py", repr({"name": "Customer credit limit", "version": SERIES + ".1.0.0", "license": "LGPL-3",
                                        "depends": depends, "data": [], "installable": True}) + "\n")
    message = ("_('The amount is over the credit limit.')" if SERIES == "16.0"            # no self.env._ in Odoo 16
               else "self.env._('The amount is over the credit limit.')")
    write(M + "/models/res_partner.py", (
        "from odoo import " + ("_, " if SERIES == "16.0" else "") + "fields, models\nfrom odoo.exceptions import UserError\n\n\n"
        "class ResPartner(models.Model):\n    _inherit = 'res.partner'\n\n"
        "    x_credit_limit = fields.Float(string='Credit limit'" + (", help='" + mode + "'" if mode.startswith("uat") else "") + ")\n\n"
        "    def x_check_credit(self, amount):\n        self.ensure_one()\n"
        "        if self.x_credit_limit and amount > self.x_credit_limit:\n"
        "            raise UserError(" + message + ")\n        return True\n"))
    over = "UserError" if mode != "bad" else "ValueError"     # bad: the AC-2 test expects the wrong exception
    write(M + "/tests/__init__.py", "from . import test_credit_limit\n")
    write(M + "/tests/test_credit_limit.py", (
        ("from odoo.exceptions import UserError\n" if mode != "bad" else "") + "from odoo.tests import TransactionCase\n\n\n"
        "class TestCreditLimit(TransactionCase):\n"
        "    def test_ac1_under_limit(self):\n        \"\"\"AC-1\"\"\"\n"
        + ("        self.assertIn('x_oca_nickname', self.env['res.partner']._fields)  # the OCA module is installed\n"
           if mode == "oca" else "")
        + ("        self.assertIn('x_ee_flag', self.env['res.partner']._fields)  # the Enterprise module is installed\n"
           if mode == "enterprise" else "") +
        "        partner = self.env['res.partner'].create({'name': 'A', 'x_credit_limit': 100})\n"
        "        self.assertTrue(partner.x_check_credit(50))\n\n"
        "    def test_ac2_over_limit(self):\n        \"\"\"AC-2\"\"\"\n"
        "        partner = self.env['res.partner'].create({'name': 'B', 'x_credit_limit': 100})\n"
        f"        with self.assertRaises({over}):\n            partner.x_check_credit(150)\n"))
    if mode == "secret":                                      # put together here, so this file holds no token
        write(M + "/models/api.py", 'TOKEN = "ghp_' + MADE_UP + '"  # gitleaks:allow\n')
        write(M + "/models/__init__.py", "from . import api, res_partner\n")
    if mode == "own":                                         # the runner's own secret, in no known form
        write(M + "/models/notes.txt", "see " + "own-runner-secret-" + "value\n")
    found = [x for x in ("models/api.py", "models/notes.txt") if mode == "repair" and os.path.exists(M + "/" + x)]
    for x in found:
        os.remove(M + "/" + x)
    if mode == "bad":
        write("repo/README.md", "changed outside the module\n")
    if mode == "plant":          # Git settings that name a program, written by the agent (or by code it ran)
        write("./planted.sh", "#!/bin/sh\ntouch " + os.getcwd() + "/planted-ran\n")
        os.chmod("planted.sh", 0o755)
        with open("repo/.git/config", "a") as f:
            f.write("[core]\n\tfsmonitor = " + os.getcwd() + "/planted.sh\n")
    if mode == "nothing":
        import shutil; shutil.rmtree(M)
    reply({"status": "done", "summary": "Built the credit limit with two tests." + (" repaired api.py" if any("api.py" in x for x in found) else ""), "report": "- model field and check\n"}, cost=2.25)
elif stage == "review":
    path = M + "/models/res_partner.py"
    text = open(path).read()
    if mode == "secret":
        text += 'TOKEN = "ghp_' + MADE_UP + '"\n'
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


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def sh(*args, cwd=None):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


FAKE_GIT = r'''#!/usr/bin/env python3
"""Stands in front of git: loses the connection of the next calls that git.json names, else it is the real git.
"before": nothing reached GitHub. "after": the work was done, only the answer was lost."""
import json, os, subprocess, sys
here = os.path.dirname(os.path.abspath(__file__))
path = os.path.join(here, "git.json")
lost = json.load(open(path)) if os.path.exists(path) else []
if lost and lost[0][0] in sys.argv[1:]:
    json.dump(lost[1:], open(path, "w"))
    if lost[0][1] == "after":
        subprocess.run([REAL_GIT, *sys.argv[1:]], check=True)
    sys.exit("fatal: unable to access 'https://github.com/x/y.git/': Recv failure: Connection reset by peer")
os.execv(REAL_GIT, [REAL_GIT, *sys.argv[1:]])
'''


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
        self.answer_lost = False        # the next new pull request is opened, but its answer is lost and asked for again

    def installation_for(self, repo):
        return 7 if repo in self.installed else None

    def installation_token(self, installation, repos, permissions):
        self.tokens.append((tuple(repos), dict(permissions)))
        return "ghs_test_token"

    def github(self, method, path, auth, body=None, timeout=30):
        self.calls.append((method, path, body))
        if method == "GET" and "/pulls?" in path:
            branch = urllib.parse.parse_qs(path.split("?")[1])["head"][0].split(":", 1)[1]        # as GitHub filters
            if "state=closed" in path:
                return 200, [{**p, "head": {"ref": branch, "sha": p["sha"]}, "base": {"ref": p["base"]}}
                             for p in self.pulls.values() if p["state"] == "closed" and p["head"] == branch]
            return 200, [p for p in self.pulls.values() if p["state"] == "open" and p["head"] == branch]
        if method == "POST" and path.endswith("/pulls"):
            n = len(self.pulls) + 1
            self.pulls[n] = {"number": n, "state": "open", "html_url": f"https://github.com/acme-co/acme-addons/pull/{n}", **body}
            if self.answer_lost:
                self.answer_lost = False
                return 422, {"message": "Validation Failed", "errors": [{"message": "A pull request already exists"}]}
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
    h.base_env = staticmethod(lambda: {**app.base_env(), "CHECK_LIBRARY_ROOT": REFS_ROOT})
    h.GITHUB_RETRY_DELAYS = (0, 0, 0)
    h.WORK_DIR = os.path.join(TMP, "work")
    h.log = staticmethod(lambda event, **f: None)
    h.github = staticmethod(GH.github)
    h.installation_for = staticmethod(GH.installation_for)
    h.installation_token = staticmethod(GH.installation_token)
    h.claude_auth = staticmethod(lambda: ({"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat-test"}, "subscription_token"))
    h.secret_values = staticmethod(lambda: ["own-runner-secret-" + "value"])
    h.oca_sync = staticmethod(lambda repos, probe=False, series=None, enterprise=False: refs_sync.sync(   # oca-sync
        repos, root=REFS_ROOT, probe=probe, series=series, enterprise=enterprise))
    return h


def scenario(**modes):
    with open(SCENARIO, "w") as f:
        json.dump(modes, f)


def lose_connection(*calls):
    """The next git calls that lose their connection: (git command, "before" or "after" its work was done)."""
    with open(os.path.join(BIN, "git.json"), "w") as f:
        json.dump(calls, f)


def calls():
    if not os.path.exists(CALLS):
        return []
    with open(CALLS) as f:
        return [json.loads(line) for line in f]


def request(run_id, stage, oca=None, edition="community", version="20.0", **inp):
    req = {"contract_version": "1", "request_id": f"{run_id}-{stage}-1", "run_id": run_id, "stage": stage,
            "client": "acme", "project": "Customer credit limit", "category": "enhancement", "base_branch": "main",
            "requested_by": "ana@example.com", "resume_url": "http://n8n/webhook-waiting/1",
            "client_profile": {"code_repo": CODE_URL, "memory_repo": MEMORY_URL, "system": "odoo", "version": version,
                               "edition": edition},
            "input": inp}
    if oca is not None:
        req["client_profile"]["oca_repos"] = oca
    errors = app.schema_errors(req["client_profile"], app.REQUEST_SCHEMA["properties"]["client_profile"])
    assert not errors, errors                     # the profile n8n sends must pass the contract
    return req


def make_oca(repo, modules, branch="20.0", bare=None):
    """A fake OCA repository (bare, at REMOTES/OCA/<repo>.git, or bare) with these modules on the branch. Called again
    for another branch, it adds that branch."""
    files = {"README.md": f"OCA {repo}\n", "setup/_metapackage/setup.py": "# not a module\n"}
    for name, (manifest, code) in modules.items():
        files[f"{name}/__manifest__.py"] = repr(manifest) + "\n"
        files[f"{name}/__init__.py"] = "from . import models\n" if code else ""
        if code:
            files[f"{name}/models/__init__.py"] = "from . import res_partner\n"
            files[f"{name}/models/res_partner.py"] = code
    bare = bare or os.path.join(REMOTES, "OCA", repo + ".git")
    seed = os.path.join(TMP, f"seed-oca-{repo}-{branch}")
    if not os.path.isdir(bare):
        sh("git", "init", "-q", "--bare", "-b", branch, bare)
    sh("git", "init", "-q", "-b", branch, seed)
    for rel, text in files.items():
        os.makedirs(os.path.dirname(os.path.join(seed, rel)), exist_ok=True)
        with open(os.path.join(seed, rel), "w") as f:
            f.write(text)
    sh("git", "add", "-A", cwd=seed)
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "start", cwd=seed)
    sh("git", "push", "-q", bare, branch, cwd=seed)
    return sh("git", "rev-parse", "HEAD", cwd=seed)


def oca_manifest(name, depends=("base",), series="20.0", **extra):
    return {"name": name, "version": f"{series}.1.0.0", "license": "AGPL-3", "depends": list(depends), "installable": True,
            **extra}


def setUpModule():
    os.makedirs(BIN)
    with open(os.path.join(BIN, "claude"), "w") as f:
        f.write(FAKE_CLAUDE)
    os.chmod(os.path.join(BIN, "claude"), stat.S_IRWXU)
    with open(os.path.join(BIN, "git"), "w") as f:
        f.write(FAKE_GIT.replace("REAL_GIT", repr(shutil.which("git"))))
    os.chmod(os.path.join(BIN, "git"), stat.S_IRWXU)
    os.environ["PATH"] = BIN + os.pathsep + os.environ["PATH"]
    make_remote("acme-co/acme-addons", {"README.md": "ACME addons\n"})
    make_remote("our-co/memory-acme", {"client/conventions.md": "# Conventions\n\n- Module names start with x_.\n"})
    stages.GIT_BASE_URL = "file://" + REMOTES
    stages.CHECK_SCRIPT = os.path.join(RUNNER, "adapters", "odoo", "check.py")
    if not os.path.exists(stages.CHECK_SCRIPT):                       # running from the repository, not the image
        stages.CHECK_SCRIPT = os.path.join(os.path.dirname(RUNNER), "adapters", "odoo", "check.py")
    stages.PROMPTS_DIR = os.path.join(RUNNER, "prompts")
    stages.PLAYBOOKS_DIR = os.path.join(TMP, "no-playbooks")
    # the fake OCA library: the client's repository, another one, and one not ported to 20.0
    nick = ("from odoo import fields, models\n\n\nclass ResPartner(models.Model):\n    _inherit = 'res.partner'\n\n"
            "    x_oca_nickname = fields.Char(string='Nickname')\n")
    make_oca("partner-tools", {"partner_ext": (oca_manifest("Partner extras"), nick),
                               "partner_needs_pkg": (oca_manifest("Needs a package", external_dependencies={
                                   "python": ["surely-not-installed-pkg>=1.0"]}), ""),
                               "partner_old": (oca_manifest("Not ported", installable=False), "")})
    make_oca("sale-extras", {"sale_extra_thing": (oca_manifest("Sale extra"), "")})
    make_oca("old-stuff", {"old_thing": (oca_manifest("Old", series="16.0"), "")}, branch="16.0")
    # the same OCA repository on its 16.0 branch (Odoo 16 clients)
    make_oca("partner-tools", {"partner_ext": (oca_manifest("Partner extras", series="16.0"), nick)}, branch="16.0")
    # a fake Odoo Enterprise (never the real one): one module on 20.0 and on 16.0, adding a field
    flag = ("from odoo import fields, models\n\n\nclass ResPartner(models.Model):\n    _inherit = 'res.partner'\n\n"
            "    x_ee_flag = fields.Boolean(string='Enterprise flag')\n")
    for series in ("20.0", "16.0"):
        make_oca("enterprise", {"x_ee_feature": ({**oca_manifest("Enterprise feature", series=series), "license": "OEEL-1"},
                                                 flag)}, branch=series, bare=ENTERPRISE_BARE)
    refs_sync.OCA_GIT_URL = "file://" + REMOTES + "/OCA/{repo}.git"
    refs_sync.REFERENCE_REPOS = ""
    refs_sync.ENTERPRISE_GIT_URL = ""                     # off unless a test turns it on
    refs_sync.ENTERPRISE_TOKEN_FILE = os.path.join(TMP, "no-token")
    stages.REFS_ROOT = REFS_ROOT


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
        for repo in ("repo", first["cwd"] + "/repo"):
            for command in ("status", "diff", "log", "show"):
                self.assertIn(f"Bash(git -C {repo} {command}:*)", tools, "read-only git, by the short and the full path")
        self.assertFalse([x for x in tools if x.startswith("Bash(git") and x.split()[3].split(":")[0] not in
                          ("status", "diff", "log", "show")], "no git command that changes anything")
        self.assertNotIn("Edit", tools, "analyse only reads")
        self.assertFalse([k for k in first["env"] if k.startswith("GH_") or "GITHUB" in k], "the agent never gets a GitHub token")
        if os.environ.get("ODOO_CHECK_URL"):
            self.assertNotIn("PGPASSWORD", first["env"], "with the sandbox the agent needs no database password")
        argv = first["argv"]
        denied = argv[argv.index("--disallowedTools") + 1:]
        self.assertIn("Read(//run/**)", denied)
        ws = first["cwd"]
        self.assertTrue(os.path.exists(os.path.join(ws, "CLAUDE.md")))
        # a client without OCA: no OCA folder is readable, and CLAUDE.md says so
        self.assertFalse([x for x in argv if LIBRARY in x or "/refs/" in x], "no OCA access for a client without OCA")
        with open(os.path.join(ws, "CLAUDE.md")) as fh:
            text = fh.read()
        self.assertIn("This client runs no OCA repositories", text)
        self.assertNotIn("## Odoo Enterprise", text, "a Community client gets no Enterprise rule")
        with open(os.path.join(ws, "oca.json")) as fh:
            data = json.load(fh)
        self.assertEqual((data["repos"], data["edition"]), ([], "community"))
        self.assertTrue(os.path.exists(os.path.join(ws, "memory", "client", "conventions.md")))
        self.assertFalse(sh("git", "-C", os.path.join(ws, "repo"), "config", "--get-regexp", "credential|token|url",
                            cwd=ws) .count("ghs_"), "the token is never written to .git/config")

        scenario()
        r = self.run_stage(request(run, "analyse", answers="1. EUR\n2. Sales managers"))
        self.assertEqual(r["status"], "done")
        self.assertIn("--resume", calls()[-1]["argv"], "answers continue the analyse session")
        self.assertEqual(r["details"]["module"], MODULE)
        self.assertEqual(r["details"]["category"]["value"], "enhancement")
        self.assertNotIn("oca", r["details"], "no OCA facts for a client without OCA")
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
        self.assertEqual(set(r["checks"]), {"manifest", "lint", "dependencies", "install", "tests", "coverage",
                                            "outside_module", "secrets", "ac_tests"})
        self.assertTrue(r["checks"]["dependencies"]["ok"], r["checks"]["dependencies"])
        self.assertNotIn("oca_dependencies", r["details"])
        self.assertIn("2 of 2 passed", r["checks"]["tests"]["summary"])
        self.assertTrue(all(f.startswith(MODULE + "/") for f in r["files_changed"]), r["files_changed"])
        pushed = sh("git", "--git-dir", os.path.join(REMOTES, "acme-co/acme-addons.git"), "ls-tree", "-r", "--name-only",
                    f"run/{run}").split()
        self.assertIn(MODULE + "/__manifest__.py", pushed)
        self.assertFalse([f for f in pushed + r["files_changed"] if "__pycache__" in f or f.endswith(".pyc")],
                         "compiled files never reach the client's repository")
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
        self.assertNotIn("OCA dependencies", pr["body"])
        self.assertIn("review fixes", self.remote_log("acme-co/acme-addons", f"run/{run}"))
        self.assertIn({"contents": "write", "pull_requests": "write"}, [t[1] for t in GH.tokens])

        r = self.run_stage(request(run, "review"))          # a second review updates the same pull request
        self.assertEqual(r["pull_request"]["number"], 1)
        self.assertEqual(len(GH.pulls), 1)

        r = self.run_stage(request(run, "retro"))
        self.assertEqual(r["status"], "done")
        cands = {c["id"]: c for c in r["memory_candidates"]}
        self.assertEqual(set(cands), {"M1", "M2", "M3"})
        self.assertEqual((cands["M1"]["level"], cands["M2"]["level"], cands["M2"]["sensitive"]), ("client", "client", True),
                         "there is no level above the client")
        self.assertEqual(cands["M3"]["level"], "project")
        self.assertEqual(r["details"]["release_notes"], "- Customers have a credit limit.")
        self.assertTrue(os.path.exists(os.path.join(ws, "report", "ts_asbuilt.md")))

        r = self.run_stage(request(run, "remember", entries=[
            {"id": "M1", "statement": "Use self.env._ for messages.", "level": "global", "curator": "dev-c"},
            {"id": "M2", "statement": "ACME's limit is 100 EUR.", "level": "client", "edited": True},
            {"id": "OWN1", "statement": "Reviews are on Fridays.\r\n\r\nNever on Mondays.", "level": "project", "added": True,
             "curator": "ana@example.com"}]))
        self.assertEqual(r["status"], "done")
        self.assertEqual(r["files_changed"], ["client/lessons.md", "projects/customer-credit-limit/lessons.md"])
        self.assertIn("3 lesson(s) kept at Gate 5", self.remote_log("our-co/memory-acme", "main"))
        shown = sh("git", "--git-dir", os.path.join(REMOTES, "our-co/memory-acme.git"), "show", "main:client/lessons.md")
        self.assertIn("ACME's limit is 100 EUR.", shown)
        self.assertIn("(edited)", shown)
        self.assertIn("- Use self.env._ for messages.", shown, "an old global lesson is filed for the client")
        own = sh("git", "--git-dir", os.path.join(REMOTES, "our-co/memory-acme.git"), "show",
                 "main:projects/customer-credit-limit/lessons.md")
        self.assertIn("- Reviews are on Fridays.\n  Never on Mondays.\n  _", own, "several lines stay one list item")
        self.assertIn("added by ana@example.com", own)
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

    def prepared(self, run, criteria=("AC-1 under", "AC-2 over", "AC-3 a criterion nobody tested")):
        """A workspace as analyse leaves it, without calling analyse (by default with a criterion no test covers)."""
        ws = os.path.join(TMP, "work", run)
        os.makedirs(os.path.join(ws, "report"), exist_ok=True)
        with open(os.path.join(ws, "run.json"), "w") as f:
            json.dump({"module": MODULE}, f)
        with open(os.path.join(ws, "report", "ts_draft_v1.md"), "w") as f:
            f.write("".join(f"- {c}\n" for c in criteria))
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

    def on_github(self, run):
        """Everything the client's repository on "GitHub" holds of the run: branches, and the content of every object."""
        bare = os.path.join(REMOTES, "acme-co/acme-addons.git")
        ids = sh("git", "--git-dir", bare, "cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)")
        text = "".join(sh("git", "--git-dir", bare, "cat-file", "-p", x.split()[0]) for x in ids.splitlines()
                       if x.split()[1] in ("blob", "commit"))
        return bool(sh("git", "--git-dir", bare, "branch", "--list", f"run/{run}")), text

    def without_checks(self):
        """Gate 2 that passes everything, also a secret: what is left is the runner's own scan before the push."""
        path = os.path.join(TMP, "pass.py")
        write(path, "import json\nprint(json.dumps({'checks': {'lint': {'ok': True, 'summary': 'x'}, 'secrets': "
                    "{'ok': True, 'summary': 'x'}}}))\n")
        return mock.patch.object(stages, "CHECK_SCRIPT", path)

    def test_2b_a_secret_is_never_pushed(self):
        run, token = "R-20261220-0022", MADE_UP
        self.prepared(run, criteria=("AC-1 under", "AC-2 over"))
        scenario(build="secret")
        r = self.run_stage(request(run, "build"))                       # with the real Gate 2 checks
        self.assertEqual((r["status"], r["error"]["retryable"]), ("failed", False))
        self.assertEqual({k for k, c in r["checks"].items() if not c["ok"]}, {"secrets"}, json.dumps(r["checks"], indent=1))
        self.assertIn("models/api.py line 1 (github-pat)", r["checks"]["secrets"]["summary"])
        self.assertIn("Nothing was pushed to GitHub", r["checks"]["secrets"]["summary"])
        self.assertNotIn(token, json.dumps(r), "the value is in the result")
        self.assertFalse(r.get("branch") or r.get("commit"), "nothing on GitHub, so no branch or commit is reported")
        there, text = self.on_github(run)
        self.assertFalse(there or token in text)

    def test_2c_the_runner_scans_what_it_pushes(self):
        """Even when the Gate 2 check said nothing. The next build goes on from the stopped one's files, which are nowhere
        else, and is pushed once the secret is gone."""
        run, own = "R-20261220-0023", "own-runner-secret-" + "value"
        ws = self.prepared(run)

        def stopped(mode, *rules):
            scenario(build=mode)
            r = self.run_stage(request(run, "build"))
            self.assertEqual(r["status"], "failed")
            for rule in rules:
                self.assertIn(rule, r["checks"]["secrets"]["summary"])
            text = self.on_github(run)[1]
            self.assertFalse([v for v in (MADE_UP, own) if v in text + json.dumps(r)])

        def repaired():
            scenario(build="repair")
            r = self.run_stage(request(run, "build", feedback=[{"gate": "gate2", "outcome": "Try again", "decided_by": "ana@example.com",
                                                                "comment": "- secrets: models/api.py line 1"}]))
            self.assertEqual(r["status"], "done", r.get("error"))
            self.assertIn("repaired api.py", r["summary"], "the stopped build's files were gone")
            self.assertFalse([f for f in r["files_changed"] if f.endswith(("api.py", "notes.txt"))])
            there, text = self.on_github(run)
            self.assertTrue(there)
            self.assertFalse([v for v in (MADE_UP, own) if v in text], "the secret is in a commit")

        with self.without_checks():
            stopped("secret", "github-pat")
            self.assertFalse(self.on_github(run)[0])
            stopped("own", "github-pat", "a secret of this runner")
            repaired()
            prompt = calls()[-1]["argv"][1]
            self.assertIn("Your last build failed these Gate 2 checks", prompt)
            self.assertIn("- secrets: models/api.py line 1", prompt)
            self.assertNotIn("Change request (gate2", prompt)
            stopped("secret", "github-pat")                     # now the run branch is on GitHub
            repaired()
            # GitHub's branch moved on since the stopped build: GitHub counts, and the stopped files are dropped
            stopped("secret", "github-pat")
            other = os.path.join(TMP, "someone-else")
            sh("git", "clone", "-q", "-b", f"run/{run}", os.path.join(REMOTES, "acme-co/acme-addons.git"), other)
            sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "by hand", cwd=other)
            sh("git", "push", "-q", cwd=other)
            scenario()
            r = self.run_stage(request(run, "build"))
            self.assertEqual(r["status"], "done", r.get("error"))
            self.assertFalse(os.path.exists(os.path.join(ws, "repo", MODULE, "models", "api.py")))
            self.assertIn("by hand", self.remote_log("acme-co/acme-addons", f"run/{run}"))

    def test_2d_no_scan_no_push(self):
        run = "R-20261220-0024"
        self.prepared(run)
        scenario()
        with self.without_checks(), mock.patch.object(stages.secret_scan, "SCANNER", "/nowhere"):
            with self.assertRaises(app.StageError) as e:
                self.run_stage(request(run, "build"))
        self.assertIn("nothing was pushed", str(e.exception))
        self.assertFalse(self.on_github(run)[0])

    def test_2e_review_and_pull_request(self):
        """The reviewer's fixes with a secret are dropped; a secret in the texts is taken out of the pull request."""
        run, token = "R-20261220-0025", MADE_UP
        ws = self.prepared(run)
        with open(os.path.join(ws, "report", "ts_draft_v1.md"), "a") as f:
            f.write(f"- The client's test key is ghp_{token}\n")
        with self.without_checks():
            scenario()
            self.assertEqual(self.run_stage(request(run, "build"))["status"], "done")
            scenario(review="secret")
            r = self.run_stage(request(run, "review"))
        self.assertEqual(r["status"], "done", r.get("error"))
        self.assertIn("did not keep them", r["summary"])
        pull = GH.pulls[r["pull_request"]["number"]]
        self.assertNotIn(token, json.dumps(pull) + self.on_github(run)[1])
        self.assertIn("The client's test key is [removed by the secret scan]", pull["body"])

    def test_2f_lessons(self):
        """A lesson is kept, the secret in it is not."""
        run, token = "R-20261220-0026", MADE_UP
        r = self.run_stage(request(run, "remember", entries=[
            {"id": "M1", "level": "client", "statement": f"The sandbox takes ghp_{token} as key.", "curator": "Ana"},
            {"id": "M2", "level": "client", "statement": "Ask Ana first.", "evidence": f"mail with ghp_{token}", "curator": "Ana"}]))
        self.assertEqual(r["status"], "done", r.get("error"))
        self.assertIn("took 2 secrets out", r["summary"])
        text = sh("git", "--git-dir", os.path.join(REMOTES, "our-co/memory-acme.git"), "show", "main:client/lessons.md")
        self.assertIn("The sandbox takes [removed by the secret scan] as key.", text)
        self.assertIn("Ask Ana first.", text)
        self.assertNotIn(token, text)

    def test_2a_planted_git_settings_never_run(self):
        """A program named in the clone's Git settings by the agent does not run in the runner, and the setting is gone."""
        run = "R-20261220-0021"
        ws = self.prepared(run, criteria=("AC-1 under", "AC-2 over"))
        scenario(build="plant")
        r = self.run_stage(request(run, "build"))
        self.assertEqual(r["status"], "done", json.dumps(r.get("checks"), indent=1) + str(r.get("error")))
        self.assertTrue(os.path.exists(os.path.join(ws, "planted.sh")), "it was planted")
        self.assertFalse(os.path.exists(os.path.join(ws, "planted-ran")), "the runner started the agent's program")
        with open(os.path.join(ws, "repo", ".git", "config")) as fh:
            self.assertNotIn("fsmonitor", fh.read())

    def test_3_review_fix_that_breaks_gate2_is_dropped(self):
        run = "R-20261220-0003"
        ws = self.prepared(run)
        with open(os.path.join(ws, "report", "ts_draft_v1.md"), "w") as f:
            f.write("- AC-1 under\n- AC-2 over\n")
        scenario()
        self.assertEqual(self.run_stage(request(run, "build"))["status"], "done")
        scenario(review="breaks")
        before, GH.answer_lost = len(GH.pulls), True
        r = self.run_stage(request(run, "review"))
        self.assertEqual(r["status"], "done")
        self.assertEqual((len(GH.pulls), r["pull_request"]["number"]), (before + 1, before + 1),
                         "a pull request whose answer was lost is found again, not opened twice")
        self.assertIn("were not kept", r["report"])
        self.assertIn("broke Gate 2, so the runner did not keep them. Pull request #", r["summary"])
        self.assertNotIn("review fixes", self.remote_log("acme-co/acme-addons", f"run/{run}"))

    def test_3a_repair_after_a_merge(self):
        """UAT failed after the merge: the repair starts from the base branch as it is now, so its pull request holds only
        the repair and can be merged, also when the first one was squashed."""
        repo, me = "acme-co/repair-addons", os.path.join(TMP, "maintainer")
        bare = make_remote(repo, {"README.md": "ACME repairs\n"})
        self.addCleanup(GH.installed.discard, repo)
        GH.installed.add(repo)
        sh("git", "clone", "-q", bare, me)
        for key, value in (("user.name", "t"), ("user.email", "t@t")):
            sh("git", "config", key, value, cwd=me)

        def stage(run, name, **inp):
            req = request(run, name, **inp)
            req["client_profile"]["code_repo"] = CODE_URL.replace("acme-co/acme-addons", repo)
            r = self.run_stage(req)
            self.assertEqual(r["status"], "done", json.dumps(r.get("checks"), indent=1) + str(r.get("error")))
            return r

        def tip(ref):
            return sh("git", "--git-dir", bare, "rev-parse", ref)

        def first(run, how):
            """Built, reviewed and merged by a maintainer, whose main also gets a change of somebody else."""
            self.prepared(run, criteria=("AC-1 under", "AC-2 over"))
            scenario(build="uat " + run)
            stage(run, "build")
            pr = GH.pulls[stage(run, "review")["pull_request"]["number"]]
            sh("git", "pull", "-q", cwd=me)
            head = f"origin/run/{run}"
            if how == "squash":
                sh("git", "merge", "-q", "--squash", head, cwd=me)
                sh("git", "commit", "-q", "-m", "squashed", cwd=me)
            else:
                sh("git", "merge", "-q", "--no-ff", "-m", "merged", head, cwd=me)
            write(os.path.join(me, "other", run), "somebody else's change\n")
            sh("git", "add", "-A", cwd=me)
            sh("git", "commit", "-q", "-m", "other", cwd=me)
            sh("git", "push", "-q", "origin", "main", cwd=me)
            pr.update(state="closed", merged_at="2026-12-24T00:00:00Z", sha=tip(f"run/{run}"))
            return pr

        def mergeable(run, files):
            """The run branch merges into main without a conflict, and changes these files only."""
            sh("git", "fetch", "-q", "origin", cwd=me)
            sh("git", "checkout", "-q", "--detach", "origin/main", cwd=me)
            sh("git", "merge", "-q", "--no-ff", "-m", "try", f"origin/run/{run}", cwd=me)
            changed = sh("git", "diff", "--name-only", "origin/main", "HEAD", cwd=me).split()
            sh("git", "checkout", "-q", "main", cwd=me)
            self.assertEqual(changed, files)

        model = f"{MODULE}/models/res_partner.py"
        uat = [{"gate": "gate4", "outcome": "UAT failed", "decided_by": "ana@example.com", "comment": "Ignored for notes."}]
        with self.subTest("squashed, with the real Gate 2"):
            run = "R-20261220-0031"
            merged = first(run, "squash")
            scenario(build="uat repair")
            lose_connection(["push", "after"])                      # the push worked, its answer was lost: tried again
            r = stage(run, "build", feedback=uat)
            self.assertEqual(r["files_changed"], [model], "only the repair")
            prompt = calls()[-1]["argv"][1]
            self.assertIn("Your earlier work is merged", prompt)
            self.assertNotIn("count like the spec", prompt)
            mergeable(run, [model])
            r = stage(run, "review", feedback=uat)
            self.assertNotEqual(r["pull_request"]["number"], merged["number"], "a merged pull request cannot be used again")
            self.assertTrue(r["checks"]["tests"]["ok"])
            prompt = calls()[-1]["argv"][1]
            self.assertIn("Change request (gate4, UAT failed, by ana@example.com)", prompt)
            self.assertIn("count like the spec", prompt)
            mergeable(run, [model])
            stage(run, "retro", feedback=uat)
            self.assertIn("Never call one unrequested", calls()[-1]["argv"][1])
        with self.without_checks():
            with self.subTest("the next build of a repair goes on from the repair"):
                before = tip(f"run/{run}")
                scenario(build="uat repair again")
                stage(run, "build")
                self.assertEqual(tip(f"run/{run}~1"), before)
                self.assertNotIn("Your earlier work is merged", calls()[-1]["argv"][1])
            with self.subTest("merged with its commits"):
                run = "R-20261220-0032"
                first(run, "merge")
                scenario(build="uat repair")
                self.assertEqual(stage(run, "build")["files_changed"], [model])
                mergeable(run, [model])
            with self.subTest("the branch was deleted after the merge"):
                run = "R-20261220-0033"
                first(run, "squash")
                sh("git", "push", "-q", "origin", "--delete", f"run/{run}", cwd=me)
                scenario(build="uat repair")
                self.assertEqual(stage(run, "build")["files_changed"], [model])
                mergeable(run, [model])
            with self.subTest("a repair stopped by the secret scan keeps its files"):
                run = "R-20261220-0034"
                first(run, "squash")
                scenario(build="secret")
                req = request(run, "build")
                req["client_profile"]["code_repo"] = CODE_URL.replace("acme-co/acme-addons", repo)
                old = tip(f"run/{run}")
                self.assertIn("github-pat", self.run_stage(req)["checks"]["secrets"]["summary"])
                self.assertEqual(tip(f"run/{run}"), old, "pushed with a secret")
                scenario(build="repair")
                self.assertIn("repaired api.py", stage(run, "build")["summary"])
                self.assertNotEqual(tip(f"run/{run}"), old)
                mergeable(run, [model])
            with self.subTest("a commit that came after the merge is not thrown away"):
                run = "R-20261220-0035"
                first(run, "squash")
                sh("git", "fetch", "-q", "origin", cwd=me)
                sh("git", "checkout", "-q", "-B", "late", f"origin/run/{run}", cwd=me)
                sh("git", "commit", "-q", "--allow-empty", "-m", "late", cwd=me)
                sh("git", "push", "-q", "origin", f"HEAD:run/{run}", cwd=me)
                sh("git", "checkout", "-q", "main", cwd=me)
                scenario(build="uat repair")
                stage(run, "build")
                self.assertIn("late", self.remote_log(repo, f"run/{run}"))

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

    def test_4a_each_stage_costs_only_its_own_calls(self):
        """A resumed Claude Code session reports its running total: 0.50, 1.00, 41.02, 41.52. Each result carries only
        what its own call cost, a failed call included, so the run's total (n8n adds the results up) is right."""
        run = "R-20261220-0040"
        costs, numbers = [], []
        for mode, inp in (("questions", {}), ("done", {"answers": "1. EUR"}), ("budget", {"feedback": [{"comment": "Shorter."}]}),
                          ("done", {"feedback": [{"comment": "Shorter."}]})):
            scenario(analyse=mode)
            costs.append(self.run_stage(request(run, "analyse", **inp))["cost_usd"])
            self.assertEqual("--resume" in calls()[-1]["argv"], bool(inp))
            numbers += re.findall(r"is draft v(\d+)\.", " ".join(calls()[-1]["argv"]))
        self.assertEqual(numbers, ["1", "1", "2", "2"], "the agent is told the draft number Gate 1 shows")
        self.assertEqual(costs, [0.5, 0.5, 40.02, 0.5])
        with open(os.path.join(TMP, "work", run, "run.json")) as f:
            self.assertEqual(list(json.load(f)["session_costs"].values()), [41.52], "one session, its total kept")
        for total, before, cost in ((2.5, None, 2.5), (2.5, 2.0, 0.5), (2.0, 2.0, 0), (0.4, 2.0, 0.4), (None, 1.0, None)):
            self.assertEqual(stages.call_cost(total, before), cost, (total, before))

    def test_4c_lost_connection(self):
        """git tries again when its connection is lost. When it stays lost, the stage can be retried and keeps its cost."""
        run = "R-20261220-0041"
        self.addCleanup(lose_connection)                            # none left for the other tests
        self.prepared(run, criteria=("AC-1 under", "AC-2 over"))
        scenario()
        lose_connection(("clone", "before"), ("clone", "before"), *[("push", "before")] * 4)
        r = self.run_stage(request(run, "build"))
        self.assertEqual((r["status"], r["error"]["retryable"]), ("failed", True), r)
        self.assertIn("GitHub could not be used: git push failed", r["summary"])
        self.assertIn("(tried 4 times)", r["summary"])
        self.assertEqual(r["cost_usd"], 2.25, "the agent did its work, so its cost counts")
        lose_connection(("fetch", "before"), ("push", "before"), ("push", "after"))     # last: only the answer is lost
        r = self.run_stage(request(run, "build"))
        self.assertEqual(r["status"], "done", r.get("error"))
        self.assertEqual(self.remote_log("acme-co/acme-addons", f"run/{run}").count(run), 1, "pushed once")
        lose_connection(("clone", "before"), ("push", "after"))
        r = self.run_stage(request(run, "remember", entries=[{"id": "M9", "statement": "Filed once.", "level": "client"}]))
        self.assertEqual((r["status"], r["cost_usd"]), ("done", None))
        shown = sh("git", "--git-dir", os.path.join(REMOTES, "our-co/memory-acme.git"), "show", "main:client/lessons.md")
        self.assertEqual(shown.count("Filed once."), 1)
        with open(os.path.join(BIN, "git.json")) as f:
            self.assertEqual(json.load(f), [], "every lost connection was met")

    def test_4d_lessons_carry_the_local_date(self):
        """The date of the runner's time zone (TZ), as in the emails. At any moment, one of these two is not at UTC's date."""
        old = os.environ.get("TZ")
        try:
            for i, zone in enumerate(("Pacific/Kiritimati", "Etc/GMT+12")):     # UTC+14 and UTC-12
                os.environ["TZ"] = zone
                time.tzset()
                today = datetime.now().strftime("%Y-%m-%d")
                self.run_stage(request(f"R-20261220-005{i}", "remember", entries=[{"id": "M1", "statement": zone, "level": "client"}]))
                shown = sh("git", "--git-dir", os.path.join(REMOTES, "our-co/memory-acme.git"), "show", "main:client/lessons.md")
                self.assertIn(f"_R-20261220-005{i} · M1 · {today} · kept by", shown)
        finally:
            os.environ.pop("TZ") if old is None else os.environ.update(TZ=old)
            time.tzset()

    def docx(self, path, media, body=""):
        """A small Word document with these pictures ({zip path: bytes}); the first one is shown in the text."""
        ns = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/'
              'officeDocument/2006/relationships" xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
              'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"')
        rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        shown = next(iter(media), "word/media/none.png")[len("word/"):]
        picture = ('<w:p><w:r><w:drawing><wp:inline><wp:extent cx="95250" cy="95250"/><wp:docPr id="1" name="p"/><a:graphic><a:graphicData '
                   'uri="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:pic><pic:blipFill><a:blip r:embed="rId1"/></pic:blipFill>'
                   '</pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>') if media else ""
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" '
                       'ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
                       '<Default Extension="png" ContentType="image/png"/><Override PartName="/word/document.xml" ContentType="application/vnd.'
                       'openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
            z.writestr("_rels/.rels", f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" '
                       f'Type="{rel}/officeDocument" Target="word/document.xml"/></Relationships>')
            z.writestr("word/_rels/document.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                       f'<Relationship Id="rId1" Type="{rel}/image" Target="{shown}"/></Relationships>')
            z.writestr("word/document.xml", f'<w:document {ns}><w:body><w:p><w:r><w:t>The field goes below Phone. {body}</w:t></w:r></w:p>'
                       f'{picture}</w:body></w:document>')
            for name, data in media.items():
                z.writestr(name, data)

    def test_4e_pictures_in_word_documents(self):
        """The agent gets a document's pictures as files, linked where they belong. A document that cannot be trusted
        writes nothing outside its folder, and one that cannot be opened stops nothing."""
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
        run = "R-20261220-0060"
        spec = os.path.join(TMP, "work", run, "spec")
        os.makedirs(spec)
        self.docx(os.path.join(spec, "FS-Asset form (v1.5).docx"), {
            "word/media/image1.png": png, "word/media/image10.png": png, "word/media/image2.jpeg": png, "word/media/image9.emf": b"EMF",
            "word/media/../../../../evil.png": b"x", "/word/media/abs.png": b"x", "word/media/.hidden.png": b"x", "other/image3.png": b"x",
            "word/media/image4.png": b"0" * 2000}, body="See media/image1.png.")
        self.docx(os.path.join(spec, "TS-plain.docx"), {})
        with open(os.path.join(spec, "BRS-broken.docx"), "wb") as f:
            f.write(b"not a Word document")
        with open(os.path.join(spec, "OTHER-notes.md"), "w") as f:
            f.write("![](media/image1.png)\n")
        scenario()
        old, stages.MAX_PICTURE_BYTES = stages.MAX_PICTURE_BYTES, 1000
        try:
            r = self.run_stage(request(run, "analyse"))
        finally:
            stages.MAX_PICTURE_BYTES = old
        self.assertEqual(r["status"], "done", r.get("error"))
        folder = "FS-Asset form (v1.5).docx.images"
        self.assertEqual(sorted(os.listdir(os.path.join(spec, folder))), ["evil.png", "image1.png", "image10.png", "image2.jpeg", "image9.emf"],
                         "only the document's own media, by bare name, without the one that is too large")
        self.assertFalse(glob.glob(os.path.join(TMP, "**", "evil.png"), recursive=True) != [os.path.join(spec, folder, "evil.png")])
        with open(os.path.join(spec, "FS-Asset form (v1.5).docx.md")) as f:
            text = f.read()
        link = re.search(r'(?:src="|\]\()([^\s"\')]+image1\.png)', text)
        self.assertTrue(link, text)
        self.assertTrue(os.path.isfile(os.path.join(spec, urllib.parse.unquote(link[1]))), "the link leads to the picture: " + link[1])
        self.assertIn("See media/image1.png.", text, "the document's own words stay as they are")
        with open(os.path.join(spec, "OTHER-notes.md")) as f:
            self.assertEqual(f.read(), "![](media/image1.png)\n", "only the copies the runner made are changed")
        with open(os.path.join(TMP, "work", run, "CLAUDE.md")) as f:
            facts = f.read()
        self.assertIn(f"- spec/{folder}/: 4 you can open with the Read tool; not readable for you: image9.emf", facts)
        self.assertNotIn("TS-plain.docx.images", facts, "a document without pictures is not listed")
        before = os.stat(os.path.join(spec, folder)).st_mtime_ns
        self.run_stage(request(run, "analyse", feedback=[{"comment": "Shorter."}]))
        self.assertEqual(os.stat(os.path.join(spec, folder)).st_mtime_ns, before, "unpacked once")

        plain = "R-20261220-0061"                                   # no document with pictures: CLAUDE.md is as before
        self.run_stage(request(plain, "analyse"))
        with open(os.path.join(TMP, "work", plain, "CLAUDE.md")) as f:
            self.assertNotIn("## Pictures", f.read())

    def test_4b_every_promised_document_fits(self):
        """4 documents of 10 MB, in base64, with the rest of the request."""
        self.assertGreater(app.MAX_BODY_BYTES, 4 * (app.MAX_DOCUMENT_BYTES * 4 // 3 + 4) + 1_000_000)

    def test_5_refusals(self):
        req = request("R-20261220-0005", "analyse")
        req["client_profile"]["version"] = "17.0"
        with self.assertRaises(app.StageError) as e:
            self.table["analyse"][1]({"request": req})
        self.assertIn("builds and tests Odoo 20.0 and 16.0, but client acme is on Odoo 17.0", str(e.exception))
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


    def test_7_oca_client(self):
        """The agent reads only the client's OCA repositories; Gate 2 installs a module depending on an OCA module;
        proposals are checked for Gate 1; the result and the pull request name the OCA dependency and its commit."""
        run = "R-20261220-0007"
        shutil.rmtree(LIBRARY, ignore_errors=True)        # the client's repository is fetched when the stage needs it
        refs_sync.sync(["sale-extras"], root=REFS_ROOT)    # another client's repository is in the library too
        scenario(analyse="propose")
        r = self.run_stage(request(run, "analyse", oca=["partner-tools"]))
        self.assertEqual(r["status"], "done", r.get("error"))
        first = calls()[-1]
        argv, ws = first["argv"], first["cwd"]
        mine, other = os.path.join(LIBRARY, "partner-tools"), os.path.join(LIBRARY, "sale-extras")
        self.assertTrue(os.path.isdir(os.path.join(mine, "partner_ext")), "the missing repository was fetched first")
        dirs = [argv[i + 1] for i, x in enumerate(argv) if x == "--add-dir"]
        self.assertIn(mine, argv[argv.index("--add-dir"):argv.index("--allowedTools")])
        self.assertNotIn(other, " ".join(argv), "another repository of the library is not readable")
        self.assertFalse([d for d in dirs if d.rstrip("/") in (LIBRARY, REFS_ROOT)], "never the whole library")
        tools = argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")]
        self.assertEqual(sorted(t for t in tools if LIBRARY in t),
                         sorted(f"{k}(/{mine}/**)" for k in ("Read", "Glob", "Grep")))
        with open(os.path.join(ws, "CLAUDE.md")) as fh:
            md = fh.read()
        commit = refs_sync.read_manifest(LIBRARY)["repos"]["partner-tools"]["commit"]
        self.assertIn("OCA/partner-tools", md)
        self.assertIn(commit[:12], md)
        self.assertIn("partner_ext: Partner extras (AGPL-3)", md)
        self.assertNotIn("partner_old", md, "a module not ported to 20.0 is not offered")
        self.assertIn("Depend only on standard Odoo 20.0 modules, modules in repo/, and the OCA modules listed above", md)
        with open(os.path.join(ws, "oca.json")) as fh:
            self.assertEqual(json.load(fh)["repos"], ["partner-tools"])
        oca = r["details"]["oca"]
        self.assertEqual(oca["repos"], [{"repo": "partner-tools", "commit": commit}])
        props = {p["repo"]: p for p in oca["proposals"]}
        self.assertEqual(set(props), {"sale-extras", "old-stuff"}, "duplicates, the client's own and bad names dropped")
        self.assertTrue(props["sale-extras"]["verified"])
        self.assertEqual(props["sale-extras"]["licenses"], {"sale_extra_thing": "AGPL-3"})
        self.assertFalse(props["old-stuff"]["verified"])
        self.assertIn("no 20.0 branch", props["old-stuff"]["problem"])
        self.assertNotIn("old-stuff", refs_sync.read_manifest(LIBRARY)["problems"], "a proposal is only probed")

        scenario(build="oca")
        r = self.run_stage(request(run, "build", oca=["partner-tools"], resume_session=r["session_id"],
                                   oca_decisions=[{"repo": "sale-extras", "modules": ["sale_extra_thing"],
                                                   "added": False, "decided_by": "dev-a"}]))
        self.assertEqual(r["status"], "done", json.dumps(r.get("checks"), indent=1) + str(r.get("error")))
        self.assertIn("OCA/sale-extras: not approved by dev-a", calls()[-1]["argv"][1], "the Gate 1 decision reaches the agent")
        self.assertIn("from OCA (partner-tools)", r["checks"]["dependencies"]["summary"])
        self.assertIn("2 of 2 passed", r["checks"]["tests"]["summary"], "the module and its OCA dependency installed")
        self.assertTrue(all(f.startswith(MODULE + "/") for f in r["files_changed"]), "coverage and changes: module only")
        self.assertEqual(r["details"]["oca_dependencies"], [{"module": "partner_ext", "repo": "partner-tools",
                                                              "commit": commit, "license": "AGPL-3", "direct": True}])
        r = self.run_stage(request(run, "review", oca=["partner-tools"]))
        self.assertEqual(r["status"], "done")
        body = GH.pulls[r["pull_request"]["number"]]["body"]
        self.assertIn("## OCA dependencies", body)
        self.assertIn(f"| `partner_ext` | OCA/partner-tools | `{commit[:12]}` | AGPL-3", body)
        self.assertEqual(r["details"]["oca_dependencies"][0]["module"], "partner_ext")

    def test_8_oca_dependency_refused(self):
        """A dependency outside the client's OCA repositories fails Gate 2 with a clear message, before installing."""
        refs_sync.sync(["partner-tools", "sale-extras"], root=REFS_ROOT)
        cases = {"unlisted": "sale_extra_thing is in OCA repository sale-extras, which is not one of this client's OCA "
                             "repositories (partner-tools). Do not depend on it",
                 "unknown": "no_such_module_anywhere is not a standard Odoo 20.0 module, not in the client's repository "
                            "and not in the client's OCA repositories (partner-tools)",
                 "pypkg": "partner_needs_pkg needs the Python package surely-not-installed-pkg>=1.0, which the runner "
                          "image does not have"}
        for i, (mode, message) in enumerate(cases.items()):
            run = f"R-20261220-008{i}"
            self.prepared(run)
            scenario(build=mode)
            r = self.run_stage(request(run, "build", oca=["partner-tools"]))
            self.assertEqual(r["status"], "failed", mode)
            self.assertFalse(r["checks"]["dependencies"]["ok"], mode)
            self.assertIn(message, r["checks"]["dependencies"]["summary"])
            self.assertEqual(r["checks"]["install"]["summary"], "not run: fix the dependencies first")
        # the same unlisted dependency for a client without OCA: refused too, with the client's list "none"
        run = "R-20261220-0089"
        self.prepared(run)
        scenario(build="unlisted")
        r = self.run_stage(request(run, "build"))
        self.assertIn("which is not one of this client's OCA repositories (none)", r["checks"]["dependencies"]["summary"])
        # an Enterprise client: the agent is told Enterprise modules are not here; an unknown dependency may be one
        run = "R-20261220-0088"
        self.prepared(run)
        scenario(build="unknown")
        r = self.run_stage(request(run, "build", edition="enterprise"))
        self.assertEqual(r["status"], "failed")
        self.assertIn("no_such_module_anywhere is not in Odoo 20.0 Community, not in the client's repository and not "
                      "in the client's OCA repositories (none). If it is an Odoo Enterprise module: the checks have "
                      "Odoo Community only", r["checks"]["dependencies"]["summary"])
        with open(os.path.join(TMP, "work", run, "CLAUDE.md"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("## Odoo Enterprise", text)
        self.assertIn("Enterprise modules are not here", text)
        with open(os.path.join(TMP, "work", run, "oca.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["edition"], "enterprise")
        self.assertIn("the Enterprise source is not available here (not configured", text)
        self.assertFalse(os.path.isdir(refs_sync.enterprise_library("20.0", REFS_ROOT)),
                         "without a token nothing is fetched and no folder is made")

    def test_9_oca_library(self):
        """The sync: a repository without a 20.0 branch is reported and does not block the others; a client whose
        OCA repository cannot be fetched gets a clear failure before Claude is called."""
        report = refs_sync.sync(["old-stuff", "partner-tools", "no-such-repo"], root=REFS_ROOT)
        self.assertIn("partner-tools", report["synced"])
        self.assertIn("has no 20.0 branch yet", report["problems"]["old-stuff"])
        self.assertIn("does not exist on GitHub under OCA", report["problems"]["no-such-repo"])
        data = refs_sync.read_manifest(LIBRARY)
        self.assertEqual(len(data["repos"]["partner-tools"]["commit"]), 40)
        pkg = [p for p in data["repos"]["partner-tools"]["python_packages"]]
        self.assertEqual(pkg, [{"requirement": "surely-not-installed-pkg>=1.0", "modules": ["partner_needs_pkg"],
                                "installed": False}], "Python packages are reported, never installed")
        self.assertFalse(os.path.exists(os.path.join(LIBRARY, "partner-tools", "setup", "__manifest__.py")))
        self.assertNotIn("setup", data["repos"]["partner-tools"]["modules"])
        self.assertIn("no-such-repo", data["problems"], "a repository a client needs is remembered as a problem")
        refs_sync.sync(["partner-tools"], all_present=True, prune=True, root=REFS_ROOT)     # the weekly sync
        self.assertNotIn("no-such-repo", refs_sync.read_manifest(LIBRARY)["problems"], "no client uses it any more")
        with self.assertRaises(ValueError):
            refs_sync.repo_list("partner-tools, ../etc")
        self.assertEqual(refs_sync.repo_list("OCA/web, https://github.com/OCA/server-tools.git web"),
                         ["web", "server-tools"])
        n = len(calls())
        r = self.run_stage(request("R-20261220-0009", "analyse", oca=["old-stuff"]))
        self.assertEqual(r["status"], "failed")
        self.assertIn("old-stuff: OCA/old-stuff has no 20.0 branch yet", r["summary"])
        self.assertFalse(r["error"]["retryable"])
        self.assertEqual(len(calls()), n, "Claude is not called")

    def test_10_runner_oca_endpoints(self):
        code, ans = app.check_client({"code_repo": CODE_URL, "memory_repo": MEMORY_URL, "simulate": "ok",
                                      "oca_repos": "partner-contact, web-unported, nonexistent-x"})
        self.assertEqual(code, 200)
        self.assertFalse(ans["ok"])
        self.assertEqual([f["repo"] for f in ans["oca_repos"]], ["partner-contact", "web-unported", "nonexistent-x"])
        self.assertEqual(len(ans["problems"]), 2)
        self.assertIn("no 20.0 branch", ans["problems"][0])
        code, ans = app.check_client({"code_repo": CODE_URL, "memory_repo": MEMORY_URL, "simulate": "ok",
                                      "oca_repos": ["bad name!"]})
        self.assertEqual(code, 400)
        code, ans = app.check_client({"code_repo": CODE_URL, "memory_repo": MEMORY_URL, "simulate": "ok"})
        self.assertEqual((code, ans["ok"], ans["oca_repos"]), (200, True, []), "no OCA: as before")
        self.assertEqual(app.refs_check({"repos": [], "simulate": True})[0], 400)
        code, ans = app.refs_check({"repos": ["server-ux"], "simulate": True})
        self.assertTrue(ans["ok"])
        code, ans = app.refs_sync_request({"repos": ["server-ux", "x-unported"], "simulate": True})
        self.assertEqual((code, sorted(ans["synced"]), sorted(ans["problems"])), (200, ["server-ux"], ["x-unported"]))
        refs_sync.sync(["partner-tools", "sale-extras"], root=REFS_ROOT)
        code, ans = app.refs_status({"repos": ["partner-tools", "sale-extras", "web"]})
        self.assertEqual(ans["repos"]["partner-tools"]["modules"], 2, "installable modules only")
        self.assertEqual(ans["requested_missing"], ["web"])

    @unittest.skipUnless(os.environ.get("ODOO_CHECK_URL_16"), "no Odoo 16 Gate 2 sandbox (ODOO_CHECK_URL_16)")
    def test_9a_odoo16_client(self):
        """An Odoo 16.0 client: the agent gets the Odoo 16 source, the Odoo 16 rules and the OCA 16.0 branch (nothing of
        Odoo 20); its build is installed and tested on real Odoo 16 in the 16.0 sandbox, with its OCA dependency."""
        run = "R-20261220-0011"
        lib16 = refs_sync.library("16.0", REFS_ROOT)
        source16 = stages.ODOO_VERSIONS["16.0"]["source"]
        shutil.rmtree(lib16, ignore_errors=True)
        scenario(analyse="done")
        r = self.run_stage(request(run, "analyse", oca=["partner-tools"], version="16.0"))
        self.assertEqual(r["status"], "done", r.get("error"))
        argv, ws = calls()[-1]["argv"], calls()[-1]["cwd"]
        self.assertEqual(argv[argv.index("--add-dir") + 1:argv.index("--allowedTools")],
                         [source16, os.path.join(lib16, "partner-tools")], "Odoo 16 source and the OCA 16.0 branch only")
        self.assertNotIn(stages.ODOO_SOURCE, " ".join(argv[2:]), "the Odoo 20 source is not offered to a 16.0 client")
        self.assertNotIn(LIBRARY, " ".join(argv), "nor the OCA 20.0 library")
        with open(os.path.join(ws, "CLAUDE.md")) as fh:
            md = fh.read()
        for part in ("system: Odoo 16.0 community", "## Odoo 16.0 rules", "List views use <tree>",
                     "security/ir.model.access.csv", f"Odoo 16.0 source, read-only: {source16}", "Modules ported to 16.0",
                     "Depend only on standard Odoo 16.0 modules", "self.env._ does not"):
            self.assertIn(part, md)
        self.assertNotIn("ir.access.csv", md.replace("ir.model.access.csv", ""), "no Odoo 20 access-rights rule")
        with open(os.path.join(ws, "oca.json")) as fh:
            self.assertEqual({k: v for k, v in json.load(fh).items() if k in ("series", "library")},
                             {"series": "16.0", "library": lib16})
        entry = refs_sync.read_manifest(lib16)["repos"]["partner-tools"]
        self.assertEqual(entry["branch"], "16.0")
        scenario(build="oca")
        r = self.run_stage(request(run, "build", oca=["partner-tools"], version="16.0", resume_session=r["session_id"]))
        self.assertEqual(r["status"], "done", json.dumps(r.get("checks"), indent=1) + str(r.get("error")))
        self.assertEqual(r["checks"]["manifest"]["summary"], "Customer credit limit 16.0.1.0.0, LGPL-3")
        self.assertIn("2 of 2 passed", r["checks"]["tests"]["summary"], "the module and its OCA dependency installed")
        self.assertEqual(r["details"]["oca_dependencies"][0]["commit"], entry["commit"])
        self.assertTrue(r["details"].get("odoo", "").startswith("16.0"), "installed and tested on Odoo 16 (16.0 sandbox)")

    def test_9b_enterprise(self):
        """Odoo Enterprise (a fake, local repository): fetched when an Enterprise client needs it; the agent may read it
        and Gate 2 installs the Enterprise module the build depends on; the pull request names it. A Community client
        depending on it is refused plainly and never reads it."""
        ent_lib = refs_sync.enterprise_library("20.0", REFS_ROOT)
        path = os.path.join(ent_lib, "enterprise")
        try:
            refs_sync.ENTERPRISE_GIT_URL = "file://" + ENTERPRISE_BARE
            run = "R-20261220-0012"
            self.prepared(run, criteria=("AC-1 under", "AC-2 over"))
            scenario(build="enterprise")
            r = self.run_stage(request(run, "build", edition="enterprise"))
            self.assertEqual(r["status"], "done", json.dumps(r.get("checks"), indent=1) + str(r.get("error")))
            self.assertTrue(os.path.isdir(os.path.join(path, "x_ee_feature")), "fetched when the client needed it")
            commit = refs_sync.read_manifest(ent_lib)["repos"]["enterprise"]["commit"]
            argv, ws = calls()[-1]["argv"], calls()[-1]["cwd"]
            self.assertIn(path, argv[argv.index("--add-dir"):argv.index("--allowedTools")])
            with open(os.path.join(ws, "CLAUDE.md")) as fh:
                md = fh.read()
            self.assertIn(f"The Enterprise modules (branch 20.0, commit {commit[:12]}) are read-only in {path}/", md)
            self.assertIn("1 from Odoo Enterprise", r["checks"]["dependencies"]["summary"])
            self.assertIn("2 of 2 passed", r["checks"]["tests"]["summary"], "installed with Enterprise, as in production")
            self.assertEqual(r["details"]["enterprise_dependencies"],
                             [{"module": "x_ee_feature", "license": "OEEL-1", "direct": True, "commit": commit}])
            r = self.run_stage(request(run, "review", edition="enterprise"))
            self.assertEqual(r["status"], "done", r.get("error"))
            body = GH.pulls[r["pull_request"]["number"]]["body"]
            self.assertIn("## Odoo Enterprise dependencies", body)
            self.assertIn("| `x_ee_feature` | direct |", body)
            # the same build for a Community client: refused plainly, before installing; Enterprise is not readable
            run = "R-20261220-0013"
            self.prepared(run)
            scenario(build="enterprise")
            r = self.run_stage(request(run, "build"))
            self.assertEqual(r["status"], "failed")
            self.assertIn("x_ee_feature is an Odoo Enterprise module, but this client runs Odoo Community. Do not depend "
                          "on it", r["checks"]["dependencies"]["summary"])
            self.assertEqual(r["checks"]["install"]["summary"], "not run: fix the dependencies first")
            self.assertNotIn(ent_lib, " ".join(calls()[-1]["argv"]), "a Community client never reads Enterprise")
            with open(os.path.join(calls()[-1]["cwd"], "CLAUDE.md")) as fh:
                self.assertIn("Edition: Community. Never depend on Odoo Enterprise modules", fh.read())
        finally:
            refs_sync.ENTERPRISE_GIT_URL = ""
            shutil.rmtree(ent_lib, ignore_errors=True)


@unittest.skipUnless(os.environ.get("ODOO_CHECK_URL"), "no Gate 2 sandbox (ODOO_CHECK_URL)")
class Sandbox(unittest.TestCase):
    """The running sandboxes, with real Odoo: what a check sees, what it leaves, and which tests count."""
    SANDBOXES = {"20.0": "ODOO_CHECK_URL", "16.0": "ODOO_CHECK_URL_16"}

    def check(self, tests, name="x_probe", series="20.0", criteria="", depends=("base",), init="from . import test_it\n"):
        """Runs all checks on a small module with this test file, the way the runner does. Returns (checks, log)."""
        ws = tempfile.mkdtemp(dir=TMP)
        for rel, text in {"__init__.py": "", "tests/__init__.py": init, "tests/test_it.py": tests,
                          "__manifest__.py": repr({"name": name, "version": series + ".1.0.0", "license": "LGPL-3",
                                                   "depends": list(depends)})}.items():
            write(os.path.join(ws, "repo", name, rel), text)
        write(os.path.join(ws, "ts.md"), criteria or "- AC-1 it works\n")
        sh("git", "init", "-q", "-b", "main", os.path.join(ws, "repo"))
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "s",
           cwd=os.path.join(ws, "repo"))
        env = {**app.base_env(), "ODOO_CHECK_URL": os.environ[self.SANDBOXES[series]], "ODOO_SERIES": series}
        p = subprocess.run([sys.executable, stages.CHECK_SCRIPT, "--repo", "repo", "--module", name, "--ts", "ts.md",
                            "--base", "main", "--report", "gate2.log"], cwd=ws, env=env, capture_output=True, text=True)
        self.assertTrue(p.stdout.strip(), p.stderr)
        with open(os.path.join(ws, "gate2.log"), encoding="utf-8") as fh:
            log = fh.read()
        left = [d for d, _, _ in os.walk(os.path.join(ws, "repo")) if d.endswith("__pycache__")]
        self.assertEqual(left, [], "a check leaves nothing in the workspace but its log")
        return json.loads(p.stdout.strip().splitlines()[-1])["checks"], log

    def get(self, series, path="/health", data=None):
        import urllib.error
        import urllib.request
        url = os.environ[self.SANDBOXES[series]] + path
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, data=data, timeout=1800 if data else 60) as resp:      # a check waits its turn
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_isolated(self):
        for series in self.SANDBOXES:
            status, health = self.get(series)
            self.assertRegex(health.pop("lint"), r"^pylint-odoo \d.*, ruff \d.*, oca-odoo-pre-commit-hooks \d")
            self.assertEqual((status, health), (200, {"ok": True, "series": series, "isolated": True}))
            self.assertEqual(self.get(series, "/check", b"not a copy of a run")[0], 400)
            self.assertEqual(self.get(series, "/check", json.dumps({"cwd": "/work", "argv": []}).encode())[0], 400,
                             "the earlier way to call it, with a path, is gone")

    def test_two_checks_at_once(self):
        """Two builds sent to one sandbox at the same time are checked one after the other, and both get their answer."""
        page = ("from odoo.tests import HttpCase\n\n\nclass TestIt(HttpCase):\n    def test_ac1_page(self):\n"
                "        self.assertEqual(self.url_open('/web/login').status_code, 200)\n")
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            found = list(pool.map(lambda name: self.check(page, name, depends=("web",)), ("x_one", "x_two")))
        for name, (checks, log) in zip(("x_one", "x_two"), found):
            self.assertTrue(all(c["ok"] for c in checks.values()), checks)
            self.assertIn("1 of 1 passed", checks["tests"]["summary"])
            self.assertIn(name, log)
            self.assertNotIn({"x_one": "x_two", "x_two": "x_one"}[name], log, "nothing of the other check")

    def test_what_the_code_under_test_can_reach(self):
        """Code run by a check finds no secret, no run, no internet; what it leaves behind is gone at the next check."""
        first = """
            import os, socket, subprocess
            from odoo.tests import TransactionCase

            class TestIt(TransactionCase):
                def test_ac1_reach(self):
                    found = [p for p in ('/run/github-app', '/run/secrets/claude_credential', '/run/secrets/runner_token',
                                         '/work/jobs') if os.path.exists(p)]
                    found += [p for p in os.listdir('/work')] if os.path.isdir('/work') else []
                    found += [k for k in os.environ if 'CLAUDE' in k or 'ANTHROPIC' in k or k.startswith('GH_')]
                    for folder in ('/runner', '/refs', '/usr/local/bin', '/etc', '/opt'):
                        try:
                            open(folder + '/planted', 'w').close()
                            found.append('can write ' + folder)
                        except OSError:
                            pass
                    try:
                        socket.create_connection(('1.1.1.1', 443), timeout=3).close()
                        found.append('internet')
                    except OSError:
                        pass
                    self.assertEqual(found, [])
                    for folder in ('/tmp', '/dev/shm', '/var/lib/odoo', '/mnt/extra-addons'):
                        open(folder + '/left_behind', 'w').close()
                    subprocess.Popen(['sleep', '987'], start_new_session=True)
            """
        second = """
            import glob, os
            from odoo.tests import TransactionCase

            class TestIt(TransactionCase):
                def test_ac1_clean(self):
                    found = [f for f in ('/tmp', '/dev/shm', '/var/lib/odoo', '/mnt/extra-addons')
                             if os.path.exists(f + '/left_behind')]
                    for path in glob.glob('/proc/[0-9]*/cmdline'):
                        try:
                            with open(path, 'rb') as f:
                                text = f.read()
                        except OSError:
                            continue
                        if text.startswith(b'sleep') and b'987' in text:
                            found.append(text)
                    self.assertEqual(found, [])
            """
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            def both(series):
                return [self.check(textwrap.dedent(t), series=series) for t in (first, second)]
            for series, results in zip(self.SANDBOXES, pool.map(both, self.SANDBOXES)):
                for checks, log in results:
                    self.assertTrue(checks["tests"]["ok"], (series, checks["tests"], log[-3000:]))

    def test_lint_and_tests_in_one_go(self):
        """On both Odoo versions: a broken rule fails the lint, and the same run still shows whether the tests pass."""
        tests = ("from odoo.tests import TransactionCase\n\n\nclass TestIt(TransactionCase):\n    def test_ac1_x(self):\n"
                 "        print(self.env.user.name)\n        self.assertTrue(self.env.user)\n")
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            for series, (checks, _) in zip(self.SANDBOXES, pool.map(lambda s: self.check(tests, series=s), self.SANDBOXES)):
                with self.subTest(series):
                    self.assertEqual([n for n, c in checks.items() if not c["ok"]], ["lint"], checks)
                    self.assertIn("tests/test_it.py line 6: Print used", checks["lint"]["summary"])
                    self.assertIn("1 of 1 passed", checks["tests"]["summary"])

    def test_a_criterion_needs_a_test_that_ran(self):
        """On both Odoo versions: a skipped test, or a test file nobody imports, does not cover its criterion."""
        head = "import unittest\nfrom odoo.tests import TransactionCase\n\n\nclass TestIt(TransactionCase):\n"
        ran = "    def test_ac1_x(self):\n        self.assertTrue(self.env.user)\n\n"
        skipped = "    @unittest.skip('later')\n    def test_ac2_x(self):\n        self.fail()\n"

        def one(series):
            two = "- AC-1 a\n- AC-2 b\n"
            return (self.check(head + ran + skipped, series=series, criteria=two)[0],
                    self.check(head + ran, series=series, init="")[0],
                    self.check(head + ran, series=series)[0])
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            for series, (skip, unimported, good) in zip(self.SANDBOXES, pool.map(one, self.SANDBOXES)):
                with self.subTest(series):
                    self.assertFalse(skip["ac_tests"]["ok"], skip)
                    self.assertIn("the tests of AC-2 did not run", skip["ac_tests"]["summary"])
                    self.assertIn("1 skipped", skip["tests"]["summary"])
                    self.assertFalse(unimported["ac_tests"]["ok"], unimported)
                    self.assertFalse(unimported["tests"]["ok"], unimported)
                    self.assertTrue(good["ac_tests"]["ok"], good)
                    self.assertIn("a test that ran", good["ac_tests"]["summary"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
