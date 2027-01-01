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
import contextlib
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
import threading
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
REGRESSION = ("upgrade", "dependents", "standard_tests")     # not run, so not passed, while the module's own tests fail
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
    f.write(json.dumps({"stage": stage, "step": "tests" if "# Stage: build, step 1" in argv[1] or "The runner has checked your tests" in argv[1] else "", "argv": argv, "env": sorted(os.environ), "cwd": os.getcwd()}) + "\n")
step = "tests" if stage == "build" and "# Stage: build, step 1" in argv[1] or "The runner has checked your tests" in argv[1] else ""
mode = sc.get("tests", "") if step else ""             # what goes wrong in the tests step; the scenario's build mode is for the code
fix = "The runner has checked your tests" in argv[1]
mode = mode or sc.get(stage, "done")
resumed = argv[argv.index("--resume") + 1] if "--resume" in argv else None
def session_total(session, cost):
    """Like the real one: a resumed session keeps its id and reports the cost of all its calls so far."""
    path = os.path.join(here, "session_totals.json")
    totals = json.load(open(path)) if os.path.exists(path) else {}
    totals[session] = round((totals.get(session, 0) if resumed else 0) + cost, 6)
    json.dump(totals, open(path, "w"))
    return totals[session]
def points(told):
    """The playbook checklist: an answer for every number in rules/. points-fix and ask-points-fix forget one until the runner says so,
    points-bad always does, points-none and copied return no list."""
    ids = [i for name in sorted(os.listdir("rules")) for i in re.findall(r"^- \((\w+-\d+)\) ", open(os.path.join("rules", name), encoding="utf-8").read(), re.M)]
    if mode == "points-bad" or mode in ("points-fix", "ask-points-fix") and not told:
        ids.remove("domain-2")
    return [] if mode in ("points-none", "copied") else [{"id": i, "result": "answered", "note": "The specification says so, AC-7."} for i in ids]
def reply(answer, cost=0.5, **extra):
    if stage == "review" and "playbook" in props:
        told = "The playbook checklist (the field playbook) of your review" in argv[1]
        given = [] if mode == "points-none" else [{"id": i, "result": "followed", "note": "The check on the customer does it.", "places": ["models/res_partner.py: ResPartner.x_check_credit"]}
                 for i in re.findall(r"^- \(([\w-]+-\d+)\) ", "".join(open(os.path.join("rules", n), encoding="utf-8").read() for n in sorted(os.listdir("rules"))), re.M)]
        for x in given:
            if x["id"] == "domain-1" and (mode == "points-bad" or mode == "points-fix" and not told):
                x["places"] = ["models/none.py: Nothing"]
            if x["id"] == "domain-review-1" and mode == "points-open":
                x.update(result="open", note="The message says customer, the label says partner.", places=[])
        answer = {**answer, "playbook": given, **({} if mode == "points-none" else {"person_checks": [] if mode == "points-open" else
                  ["Print the order and compare it with the sample.", " Print the  order and compare it with the sample. ", "", "Read the email in a real mailbox."]})}
    if stage == "analyse" and "playbook" in props:
        answer = {**answer, "playbook": points("The playbook checklist (the field playbook)" in argv[1])}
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
if mode == "hang":                                            # still at work when the run is stopped
    import time
    write("./agent-started", "x")
    time.sleep(600)
if mode == "garbage":
    print("Something went wrong before the answer")
    sys.exit(1)
if stage == "analyse":
    if mode in ("questions", "ask-points-fix"):
        reply({"status": "needs_input", "summary": "Two points are open.", "questions": ["1. Which currency?", "2. Who may override?"]})
    elif mode.startswith("licence"):                          # licence:<what the draft says>:<module,module>
        said, wanted = mode.split(":")[1:]
        reply({"status": "done", "summary": "Credit limit.", "module": "x_credit_limit", **({"license": said} if said else {}), "depends": wanted.split(","),
               "ts_draft": "# TS\n\n- AC-1 under\n- AC-2 over\n", "acceptance_criteria": ["AC-1 under", "AC-2 over"],
               "category": {"value": "enhancement", "reason": "Changes how sales orders behave."},
               "oca_proposals": [{"repo": "sale-extras", "modules": ["sale_extra_thing"], "reason": "Does half of it.", "fallback": "A field."},
                                 {"repo": "old-stuff", "modules": ["old_thing"], "reason": "Older idea."}]})
    elif mode.startswith("name:"):                             # name:<first try>:<after the runner said so>:<reason>[:<what the text says>]
        first, second, why, *text = mode.split(":")[1:]
        told = "module name `" in argv[1] and "## The module's name" not in argv[1] or "cannot be named" in argv[1] or "does not name the module" in argv[1]
        name = second if told else first
        if name == "ask":
            reply({"status": "needs_input", "summary": "Which module?", "questions": ["1. The document changes x_other. Which module is meant?"]})
        else:
            reply({"status": "done", "summary": "Credit limit.", "module": name, **({"module_reason": why} if why else {}),
                   "ts_draft": f"# TS\n\nModule: `{text[0] if text and not told else name}`\n\n- AC-1 under\n- AC-2 over\n", "acceptance_criteria": ["AC-1 under", "AC-2 over"],
                   "requirements": [{"id": "REQ-1", "text": "Refuse an amount over the limit.", "criteria": ["AC-1", "AC-2"]}],
                   "category": {"value": "enhancement", "reason": "Changes how sales orders behave."}})
    elif mode == "copied":                                    # the draft before, with the runner's tables, but without AC-2 and without any list
        with open("report/ts_draft_v1.md", encoding="utf-8") as before:
            draft = "".join(x for x in before if not x.startswith("- AC-2"))
        reply({"status": "done", "summary": "Credit limit, one rule less.", "module": "x_credit_limit", "ts_draft": draft, "acceptance_criteria": ["AC-1 under"],
               "category": {"value": "enhancement", "reason": "Changes how sales orders behave."}})
    elif mode == "propose":
        reply({"status": "done", "summary": "Credit limit, reusing the client's OCA partner module.", "module": "x_credit_limit",
               "license": "LGPL-3", "depends": ["base", "partner_ext"],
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
        # a draft that names standard tests: "standard" repairs a wrong name when the runner says so, "wrongstandard" never does
        repaired = mode == "standard" and "cannot run" in argv[1]
        asked = "The list of requirements" in argv[1]
        good = [{"id": "REQ-1", "text": "Refuse an amount over the customer's limit.", "criteria": ["AC-1", "AC-2"]},
                {"id": "REQ-2", "text": "Print the limit on the invoice.", "criteria": [], "reason": "Out of scope, section 6 of the document."}]
        wrong = [{"id": "REQ-1", "text": "Refuse an amount over the customer's limit.", "criteria": ["AC-1", "AC-9"]},
                 {"id": "REQ-2", "text": "Print the limit on the invoice.", "criteria": []}]
        listed = {"requirements": good if mode in ("req", "req-standard") or mode in ("req-fix", "req-forgot") and asked else wrong if mode in ("req-fix", "req-bad") else []}
        if mode == "req-standard":
            mode, listed = "standard", listed if asked or "cannot run" in argv[1] else {"requirements": wrong}
            repaired = "cannot run" in argv[1]
        named = {"standard": "/base:TestPartner" if repaired else "/base:TestPartner, /base:TestNoSuch", "wrongstandard": "/x_none:TestX"}.get(mode)
        reply({"status": "done", "summary": "Credit limit on customers.", "module": "x_credit_limit",
               "ts_draft": (f"- Standard tests: {named}\n\n" if named else "") + "# TS\n\n## Acceptance criteria\n\n- AC-1 Given a limit, when the amount is under it, then it passes.\n"
                           "- AC-2 Given a limit, when the amount is over it, then it is refused.\n",
               "acceptance_criteria": ["AC-1 under the limit passes", "AC-2 over the limit is refused"], **(listed if "requirements" in props else {}),
               "category": {"value": mode[4:] if mode.startswith("fits") else "enhancement", "reason": "Changes how sales orders behave."}})
elif stage == "build":
    depends = {"oca": ["base", "partner_ext"], "newer": ["base", "partner_new"], "unlisted": ["base", "sale_extra_thing"],
               "pypkg": ["base", "partner_needs_pkg"], "unknown": ["base", "no_such_module_anywhere"],
               "enterprise": ["base", "x_ee_feature"]}.get(mode, ["base"])
    if step and mode in ("unlisted", "pypkg", "unknown", "newer"):
        depends = ["base"]                                    # these come in with the code
    if mode == "bad-dependency":
        depends = ["base", "sale_extra_thing"]
    manifest = repr({"name": "Customer credit limit", "version": SERIES + ".1.0.0", "license": "LGPL-3",
                     "depends": depends, "data": [], "installable": True}) + "\n"
    message = ("_('The amount is over the credit limit.')" if SERIES == "16.0"            # no self.env._ in Odoo 16
               else "self.env._('The amount is over the credit limit.')")
    over = "UserError" if mode != "bad" else "ValueError"     # bad: the AC-2 test expects the wrong exception
    head = ("from odoo.exceptions import UserError\n" if mode != "bad" else "") + "from odoo.tests import TransactionCase\n\n\n"
    ac1 = ("    def test_ac1_under_limit(self):\n        \"\"\"AC-1\"\"\"\n"
        + ("        self.assertIn('x_oca_nickname', self.env['res.partner']._fields)  # the OCA module is installed\n"
           if mode == "oca" else "")
        + ("        self.assertIn('x_ee_flag', self.env['res.partner']._fields)  # the Enterprise module is installed\n"
           if mode == "enterprise" else "") +
        "        partner = self.env['res.partner'].create({'name': 'A', 'x_credit_limit': 100})\n"
        "        self.assertTrue(partner.x_check_credit(50))\n\n")
    ac2 = ("    def test_ac2_over_limit(self):\n        \"\"\"AC-2\"\"\"\n"
        "        partner = self.env['res.partner'].create({'name': 'B', 'x_credit_limit': 100})\n"
        f"        with self.assertRaises({over}):\n            partner.x_check_credit(150)\n")
    passes = "    def test_ac2_over_limit(self):\n        \"\"\"AC-2\"\"\"\n        self.assertTrue(self.env.user)\n"
    # a change request: the number in the message, from the last one in the prompt
    asked = re.findall(r"## Change request (CR-\d+)", argv[1])
    number = asked[-1][3:] if asked else ""
    cr = ("\n    def test_cr" + number + "_message(self):\n        partner = self.env['res.partner'].create({'name': 'C', 'x_credit_limit': 100})\n"
          "        with self.assertRaisesRegex(UserError, 'request " + number + "'):\n            partner.x_check_credit(150)\n") if number else ""
    TESTS, explained = M + "/tests/test_credit_limit.py", []

    def test_file(body):                                      # no import that nothing uses: the lint would refuse it
        return (head if "UserError" in body else head.split("\n", 1)[1]) + "class TestCreditLimit(TransactionCase):\n" + body
    if step:
        body = ac1 + ac2
        if os.path.exists(TESTS) and (number or "test_cr" in open(TESTS).read()):                  # a change request adds its test to the ones that are there
            body = open(TESTS).read().split("(TransactionCase):\n", 1)[1]
            body += cr if mode not in ("no-cr", "explain-cr") and "test_cr" + number not in body else ""
        if mode == "explain-cr":
            explained = [{"id": "CR-" + number, "reason": "Only a comment in the code changes."}]
        if mode in ("passes", "explain") or (mode == "passes-first" and not fix):
            body = ac1 + passes
            explained = [{"id": "AC-2", "reason": "Odoo refuses this today already."}] if mode == "explain" else []
        if mode == "nothing-new":
            body = ac1.split("        partner =")[0] + "        self.assertTrue(self.env.user)\n\n" + passes
            explained = [{"id": i, "reason": "Odoo does this today already."} for i in ("AC-1", "AC-2")]
        write(M + "/tests/__init__.py", "from . import test_credit_limit\n")
        write(TESTS, (("from odoo.addons.x_credit_limit.models import res_partner  # noqa: F401\n" if mode == "own-import" else "")
                      + (test_file(body) if mode != "bad" else head + "class TestCreditLimit(TransactionCase):\n" + body)))
        if not os.path.exists(M + "/__manifest__.py"):
            write(M + "/__init__.py", "")
            write(M + "/__manifest__.py", manifest)
        if mode == "writes-code" or (mode == "writes-code-first" and not fix):
            write(M + "/models/res_partner.py", "SMUGGLED = 1\n")
            write("repo/.gitignore", "*.tmp\n")
            write(M + "/hidden.tmp", "ignored by the .gitignore it wrote itself\n")
            write("repo/README.md", "changed\n")
        if mode == "secret-in-tests":
            write(M + "/tests/data.py", 'TOKEN = "ghp_' + MADE_UP + '"\n')
        if mode == "ask":
            reply({"status": "needs_input", "summary": "One point is open.", "questions": ["1. Which currency?"]}, cost=0.75)
        else:
            reply({"status": "done", "summary": "Wrote the tests.", "explained": explained}, cost=0.75)
        sys.exit(0)
    write(M + "/__init__.py", "from . import models\n")
    write(M + "/__pycache__/left.cpython-312.pyc", "compiled\n")       # left by a check or by the agent
    write(M + "/models/__init__.py", "from . import res_partner\n")
    write(M + "/__manifest__.py", manifest)
    if number and mode != "ignores-cr":
        message = message.replace("credit limit.", "credit limit, request " + number + ".")
    write(M + "/models/res_partner.py", (
        "from odoo import " + ("_, " if SERIES == "16.0" else "") + "fields, models\nfrom odoo.exceptions import UserError\n\n\n"
        "class ResPartner(models.Model):\n    _inherit = 'res.partner'\n\n"
        "    x_credit_limit = fields.Float(string='Credit limit'" + (", help='" + mode + "'" if mode.startswith("uat") else "") + ")\n\n"
        "    def x_check_credit(self, amount):\n        self.ensure_one()\n"
        "        if self.x_credit_limit and amount > self.x_credit_limit:\n"
        "            raise UserError(" + message + ")\n        return True\n"))
    if mode == "weakens":                                     # after the proof, the AC-2 test is made to pass whatever the code does
        write(TESTS, test_file(ac1 + passes))
    if mode == "improves":                                    # a changed test that still needs the code
        write(TESTS, test_file(ac1 + ac2.replace("'B'", "'Better'")))
    if mode == "drops":                                       # the AC-2 test moves out of what is run
        write(TESTS, test_file(ac1 + ac2.replace(
            "    def test_ac2", "    @unittest.skip('later')\n    def test_ac2")))
        write(TESTS, "import unittest\n\n" + open(TESTS).read())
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
    if mode == "crash":                                       # the agent is cut off while it writes the code
        print("cut off")
        sys.exit(1)
    if mode == "plant":          # Git settings that name a program, written by the agent (or by code it ran)
        write("./planted.sh", "#!/bin/sh\ntouch " + os.getcwd() + "/planted-ran\n")
        os.chmod("planted.sh", 0o755)
        with open("repo/.git/config", "a") as f:
            f.write("[core]\n\tfsmonitor = " + os.getcwd() + "/planted.sh\n")
    if mode == "nothing":
        import shutil; shutil.rmtree(M)
    for how in sc.get("checks", []):                          # the agent runs the checks itself: full, quick, or the tests without the code
        import subprocess
        first = re.search(r"python3 \S+ .* --before \S+", argv[1]).group(0).split()
        end = first.index("--report")
        subprocess.run({"full": first[:end], "quick": first[:end] + ["--skip-install"], "before": first}[how], capture_output=True)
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
    reply({"status": "done", "summary": "One finding, fixed.", "report": "- Missing docstring on x_check_credit: fixed.",
           **({"code": [{"id": "AC-1", "places": ["models/res_partner.py: ResPartner.x_check_credit"]},
                        {"id": "AC-2", "places": ["repo/x_credit_limit/models/res_partner.py: ResPartner.no_such", "models/none.py: x", "tests/test_credit_limit.py: test_ac2_over_limit"]}]}
              if "code" in props else {})}, cost=0.61)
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
"before": nothing reached GitHub. "after": the work was done, only the answer was lost.
A token that has expired (tokens.json has the valid ones) is refused, in GitHub's own words."""
import json, os, subprocess, sys
here = os.path.dirname(os.path.abspath(__file__))
if "GH_TOKEN" in os.environ and os.environ["GH_TOKEN"] not in json.load(open(os.path.join(here, "tokens.json"))):
    sys.exit("remote: Invalid username or token. Password authentication is not supported for Git operations.\n"
             "fatal: Authentication failed for 'https://github.com/x/y.git/'")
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
        self.on_call = None             # called after each call was made, before its answer
        self.answer_lost = False        # the next new pull request is opened, but its answer is lost and asked for again
        self.on_token = None            # called whenever a stage asks for a token
        self.clock, self.kept, self.issued = 0, {}, []        # minutes; (repos, permissions) -> the token to use again; every token

    def minutes_pass(self, minutes):
        """The clock moves on, and tokens expire: GitHub's live for an hour. git and the REST calls below refuse an expired one."""
        self.clock += minutes
        with open(os.path.join(BIN, "tokens.json"), "w") as f:
            json.dump([t["token"] for t in self.issued if t["ends"] > self.clock], f)

    def installation_for(self, repo):
        return 7 if repo in self.installed else None

    def installation_token(self, installation, repos, permissions):
        """As app.installation_token: the same token again, until 5 minutes before its end."""
        if self.on_token:
            self.on_token()
        self.tokens.append((tuple(repos), dict(permissions)))
        key = (tuple(repos), tuple(sorted(permissions.items())))
        if key not in self.kept or self.kept[key]["ends"] - self.clock <= 5:
            self.kept[key] = {"token": f"ghs_test_token_{len(self.issued)}", "ends": self.clock + 60, "repo": repos[0]}
            self.issued.append(self.kept[key])
            self.minutes_pass(0)
        return self.kept[key]["token"]

    def github(self, method, path, auth, body=None, timeout=30, before=None):
        if before:
            before()
        self.calls.append((method, path, body))
        if auth not in [t["token"] for t in self.issued if t["ends"] > self.clock]:
            return 401, {"message": "Bad credentials"}
        if self.on_call:
            self.on_call(method, path)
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
             "run_process", "base_env", "stage_timeout_seconds", "db_password", "not_stopped", "pause", "keep")
    h = type("H", (), {n: (staticmethod(getattr(app, n)) if callable(getattr(app, n)) and not isinstance(getattr(app, n), type)
                           else getattr(app, n)) for n in names})
    h.base_env = staticmethod(lambda: {**app.base_env(), "CHECK_LIBRARY_ROOT": REFS_ROOT})
    h.GITHUB_RETRY_DELAYS = (0, 0, 0)
    h.WORK_DIR = os.path.join(TMP, "work")
    h.JOBS_DIR = os.path.join(TMP, "jobs")
    h.log = staticmethod(lambda event, **f: None)
    h.github = staticmethod(GH.github)
    h.installation_for = staticmethod(GH.installation_for)
    h.installation_token = staticmethod(GH.installation_token)
    h.claude_auth = staticmethod(lambda: ({"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat-test"}, "subscription_token"))
    h.secret_values = staticmethod(lambda: ["own-runner-secret-" + "value"])
    h.oca_sync = staticmethod(lambda repos, probe=False, series=None, enterprise=False, pins=(): refs_sync.sync(   # oca-sync
        repos, root=REFS_ROOT, probe=probe, series=series, enterprise=enterprise, **({"pins": pins} if pins else {})))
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


DOCUMENTS = [{"kind": "FS", "name": "FS credit limit.md", "bytes": 1200, "sha256": "0" * 64}]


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


def oca_moves_on(repo, add=None, remove=(), branch="20.0"):
    """The next commit on a fake OCA repository's branch: these files added or changed, these folders gone."""
    seed = os.path.join(TMP, f"seed-oca-{repo}-{branch}")
    for name in remove:
        shutil.rmtree(os.path.join(seed, name))
    for rel, text in (add or {}).items():
        os.makedirs(os.path.dirname(os.path.join(seed, rel)), exist_ok=True)
        with open(os.path.join(seed, rel), "w") as f:
            f.write(text)
    sh("git", "add", "-A", cwd=seed)
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "OCA goes on", cwd=seed)
    sh("git", "push", "-q", os.path.join(REMOTES, "OCA", repo + ".git"), branch, cwd=seed)
    return sh("git", "rev-parse", "HEAD", cwd=seed)


NICK = ("from odoo import fields, models\n\n\nclass ResPartner(models.Model):\n    _inherit = 'res.partner'\n\n"
        "    x_oca_nickname = fields.Char(string='Nickname')\n")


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
    if not os.path.isdir(stages.RULES_DIR):
        stages.RULES_DIR = os.path.join(os.path.dirname(RUNNER), "adapters", "odoo", "rules")
    stages.PROMPTS_DIR = os.path.join(RUNNER, "prompts")
    stages.PLAYBOOKS_DIR = os.path.join(TMP, "no-playbooks")
    # the fake OCA library: the client's repository, another one, and one not ported to 20.0
    nick = NICK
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
        self.assertNotIn("specs.md", text, "no as-built spec in the memory yet: CLAUDE.md does not speak of any")
        with open(os.path.join(ws, "oca.json")) as fh:
            data = json.load(fh)
        self.assertEqual((data["repos"], data["edition"]), ([], "community"))
        self.assertTrue(os.path.exists(os.path.join(ws, "memory", "client", "conventions.md")))
        self.assertFalse(sh("git", "-C", os.path.join(ws, "repo"), "config", "--get-regexp", "credential|token|url",
                            cwd=ws) .count("ghs_"), "the token is never written to .git/config")

        scenario(analyse="req")
        r = self.run_stage({**request(run, "analyse", answers="1. EUR\n2. Sales managers"), "documents": DOCUMENTS})
        self.assertEqual(r["status"], "done")
        self.assertEqual([(x["id"], x["criteria"]) for x in r["details"]["requirements"]], [("REQ-1", ["AC-1", "AC-2"]), ("REQ-2", [])])
        scenario()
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
        for call in calls()[-2:]:               # the tests, then the code
            argv = call["argv"]
            self.assertEqual(argv[argv.index("--resume") + 1], analyse_session, "the first build continues analyse")
        self.assertEqual(set(r["checks"]), {"manifest", "lint", "conventions", "dependencies", "install", "tests", "coverage",
                                            *REGRESSION, "outside_module", "secrets", "ac_tests", "test_first"})
        self.assertEqual(r["checks"]["upgrade"], {"ok": True, "summary": "a new module: nothing to upgrade"})
        self.assertEqual(r["checks"]["standard_tests"], {"ok": True, "summary": "the approved specification names none"})
        self.assertEqual(r["checks"]["test_first"], {"ok": True, "summary": "AC-1, AC-2: a test failed before the code was written"})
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
        self.assertEqual(r["cost_usd"], 3.0, "0.75 for the tests, 2.25 for the code")
        self.assertIn(("acme-addons",), [t[0] for t in GH.tokens])

        r = self.run_stage(request(run, "review"))
        self.assertEqual(r["status"], "done")
        self.assertEqual(r["pull_request"]["number"], 1)
        self.assertEqual(r["summary"], "One finding, fixed. The runner committed the reviewer's fixes. Pull request #1 is open.")
        pr = GH.pulls[1]
        self.assertEqual((pr["head"], pr["base"]), (f"run/{run}", "main"))
        self.assertIn("Gate 2: automated checks", pr["body"])
        self.assertIn("Missing docstring", pr["body"])
        self.assertIn("## Tests written first", pr["body"])
        self.assertIn("| AC-2 | `TestCreditLimit.test_ac2_over_limit` | `ValueError: Invalid field 'x_credit_limit'", pr["body"])
        self.assertIn("## From requirement to test", pr["body"])
        self.assertIn("| **REQ-1** Refuse an amount over the customer's limit. | AC-1 | Test: `TestCreditLimit.test_ac1_under_limit`<br>Code: "
                      "`x_credit_limit/models/res_partner.py: ResPartner.x_check_credit` |", pr["body"])
        self.assertIn("| **REQ-1** | AC-2 | Test: `TestCreditLimit.test_ac2_over_limit`<br>Code: `x_credit_limit/models/res_partner.py` |", pr["body"],
                      "a name that is not in the file, a file that is not there and a test are not shown as code")
        self.assertIn("| **REQ-2** Print the limit on the invoice.<br>**Not covered:** Out of scope, section 6 of the document. | **None** | - |", pr["body"])
        self.assertEqual([[c["id"] for c in x["criteria"]] for x in r["details"]["traceability"]], [["AC-1", "AC-2"], []])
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
        self.assertEqual((r["details"]["module"], r["details"]["module_version"]), (MODULE, ""), "not merged in this test: no version")
        self.assertNotIn("deployment", r["details"], "nothing is said about a module that is not merged")
        with open(os.path.join(ws, "run.json")) as fh:
            self.assertEqual(json.load(fh)["needs"], {"oca": [], "enterprise": []}, "the review keeps what the module depends on")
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

    def prepared(self, run, criteria=("AC-1 under", "AC-2 over")):
        """A workspace as analyse leaves it, without calling analyse."""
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
        self.assertEqual(failing, {"tests", "outside_module", *REGRESSION}, json.dumps(r["checks"], indent=1))
        self.assertEqual({r["checks"][k]["summary"] for k in REGRESSION}, {"not run: the module's own tests have to pass first"})
        self.assertIn("README.md", r["checks"]["outside_module"]["summary"])
        self.assertIn("1 of 2 failed", r["checks"]["tests"]["summary"])
        self.assertFalse(r["error"]["retryable"])
        self.assertIn("Gate 2 failing", self.remote_log("acme-co/acme-addons", f"run/{run}"),
                      "a failing build is still pushed, so people can see it")
        self.assertEqual(["--resume" in c["argv"] for c in calls()[-2:]], [False, True], "the code follows in the session of the tests")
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

    def test_9l_the_clients_glossary(self):
        """Every draft says whether the client has a glossary, and the starter's example rows never reach the agent as the client's words."""
        import glossary
        own = "| Voucher | A paid order for one guest | `sale.order` | A discount voucher |\n"
        cases = (("none", {"client/conventions.md": "# Conventions\n"}, "missing", []), ("starter", {"client/glossary.md": glossary.STARTER}, "empty", ["Job", "Site"]),
                 ("mixed", {"client/glossary.md": glossary.STARTER + own}, "there", ["Job", "Site"]), ("own", {"client/glossary.md": own}, "there", []))
        for number, (name, files, state, examples) in enumerate(cases, 1):
            with self.subTest(name):
                repo = f"our-co/memory-{name}"
                bare = make_remote(repo, files)
                GH.installed.add(repo)
                scenario(analyse="done")
                req = request(f"R-20261226-08{number:02d}", "analyse")
                req["client_profile"]["memory_repo"] = f"https://github.com/{repo}.git"
                r = self.run_stage(req)
                self.assertEqual(r["status"], "done", r.get("error"))
                said = r["details"]["glossary"]
                self.assertEqual((said["state"], said["examples"], said["problem"]), (state, examples, ""))
                self.assertIn(f"https://github.com/{repo}/{'new' if state == 'missing' else 'edit'}/main", said["url"])
                self.assertEqual(app.schema_errors(r["details"], app.RESULT_SCHEMA["properties"]["details"]), [])
                seen = os.path.join(calls()[-1]["cwd"], "memory", "client", "glossary.md")
                self.assertEqual(os.path.exists(seen), state == "there", "an empty glossary is none")
                if state == "there":
                    with open(seen, encoding="utf-8") as fh:
                        text = fh.read()
                    self.assertIn(own, text)
                    for gone in ("| Job |", "| Site |", glossary.HINT):
                        self.assertNotIn(gone, text)
                for path, text in files.items():
                    self.assertEqual(sh("git", "--git-dir", bare, "show", f"main:{path}").strip(), text.strip(), "the repository itself stays as it is")
        # a link instead of a file is left alone, and nothing is said about it
        repo = "our-co/memory-link"
        make_remote(repo, {"client/conventions.md": "x\n"})
        seed = os.path.join(TMP, "seed-our-co-memory-link")
        os.symlink("/etc/hostname", os.path.join(seed, "client", "glossary.md"))
        sh("git", "add", "-A", cwd=seed)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "link", cwd=seed)
        sh("git", "push", "-q", os.path.join(REMOTES, repo + ".git"), "main", cwd=seed)
        GH.installed.add(repo)
        req = request("R-20261226-0809", "analyse")
        req["client_profile"]["memory_repo"] = f"https://github.com/{repo}.git"
        r = self.run_stage(req)
        self.assertEqual((r["status"], r["details"]["glossary"]["state"]), ("done", "unknown"), r.get("error"))
        # a memory repository that cannot be reached stops the stage, as before
        req = request("R-20261226-0810", "analyse")
        req["client_profile"]["memory_repo"] = "https://github.com/our-co/memory-away.git"
        with self.assertRaisesRegex(app.StageError, "memory-away"):
            self.run_stage(req)

    def test_9j_licences_at_gate1(self):
        """The licences of what a draft wants to depend on are looked up in the library and the client's repository, not believed."""
        GH.installed.add("acme-co/licence-addons")
        manifest = lambda licence, *depends: repr({"name": "x", "version": "20.0.1.0.0", "license": licence, "depends": ["base", *depends]})      # noqa: E731
        make_remote("acme-co/licence-addons", {"x_base/__manifest__.py": manifest("LGPL-3", "partner_ext"), "x_free/__manifest__.py": manifest("LGPL-3"),
                                               "x_blank/__manifest__.py": repr({"name": "x", "version": "20.0.1.0.0", "depends": ["base"]}),
                                               # old modules with odd manifests never stop a run
                                               "x_odd/__manifest__.py": repr({"depends": None, "license": ["x"], "external_dependencies": "none"}),
                                               "x_broken/__manifest__.py": "{'name': ", "setup/x.txt": "x"})

        def draft(number, said, wanted, repo="acme-co/acme-addons", version="20.0"):
            scenario(analyse=f"licence:{said}:{wanted}")
            req = request(f"R-20261226-07{number:02d}", "analyse", oca=["partner-tools"], version=version)
            req["client_profile"]["code_repo"] = f"https://github.com/{repo}.git"
            r = self.run_stage(req)
            self.assertEqual(r["status"], "done", r.get("error"))
            return r["details"], [x["module"] for x in r["details"].get("license_warnings") or []]
        details, found = draft(1, "LGPL-3", "base,partner_ext")
        self.assertEqual((details["license"], found), ("LGPL-3", ["partner_ext"]))
        proposed = {p["repo"]: p for p in details["oca"]["proposals"]}
        self.assertIn("depends on sale_extra_thing (AGPL-3, OCA/sale-extras)", proposed["sale-extras"]["license_warnings"][0]["text"], "what adding it would mean")
        self.assertNotIn("license_warnings", proposed["old-stuff"], "it cannot be added")
        details, found = draft(2, "AGPL-3", "base,partner_ext")
        self.assertEqual((details["license"], found), ("AGPL-3", []))
        self.assertEqual(details["oca"]["proposals"][0]["license_warnings"], [])
        details, found = draft(3, "LGPL-3", "base,x_base,x_blank", "acme-co/licence-addons")
        self.assertEqual([(x["module"], x["via"], x["problem"]) for x in details["license_warnings"]],
                         [("partner_ext", ["x_base"], "copyleft"), ("x_blank", [], "unknown")], "through the client's own module; no licence is named, not guessed")
        details, found = draft(4, "my own licence", "base,partner_ext")
        self.assertEqual(details["license"], "")
        self.assertIn("The licence of x_credit_limit is not stated.", details["license_warnings"][0]["text"])
        details, found = draft(5, "LGPL-3", "base,x_free", "acme-co/licence-addons")
        self.assertEqual(found, [])
        # a module that is there already: its manifest counts, not what the draft says
        make_remote("acme-co/there-addons", {f"{MODULE}/__manifest__.py": manifest("OPL-1", "partner_ext")})
        make_remote("acme-co/odd-addons", {f"{MODULE}/__manifest__.py": repr({"depends": None, "license": None})})
        GH.installed.add("acme-co/odd-addons")
        self.assertEqual(draft(9, "LGPL-3", "base,partner_ext", "acme-co/odd-addons")[0]["license"], "", "the manifest states none")
        GH.installed.add("acme-co/there-addons")
        details, found = draft(6, "AGPL-3", "base", "acme-co/there-addons")
        self.assertEqual((details["license"], found, details["license_warnings"][0]["before"]), ("OPL-1", ["partner_ext"], True))
        # an answer without the two fields (a session from before there were any): nothing is said
        scenario(analyse="done")
        r = self.run_stage(request("R-20261226-0707", "analyse", oca=["partner-tools"]))
        self.assertFalse({"license", "license_warnings"} & set(r["details"]))
        if os.path.isdir(stages.ODOO_VERSIONS["16.0"]["source"]):
            with mock.patch.dict(os.environ, {"ODOO_CHECK_URL_16": os.environ.get("ODOO_CHECK_URL_16") or "http://127.0.0.1:1"}):
                self.assertEqual(draft(8, "LGPL-3", "base,partner_ext", version="16.0")[1], ["partner_ext"])

    def test_9k_licences_of_the_change(self):
        """What the sandbox reports about licences is shown as plain text; another licence than the approved one is named; an answer without
        it (an older sandbox) says nothing."""
        path = os.path.join(TMP, "licences_said.py")

        def built(number, approved, said):
            write(path, textwrap.dedent("""
                import json, sys
                a, good = sys.argv, {'ok': True, 'summary': 'x'}
                test = {'test': 'T.test_x', 'result': 'failed', 'how': 'AssertionError: no'}
                print(json.dumps({'checks': {'test_first': good}, 'criteria': {c: {'ok': True, 'tests': [test]} for c in ('AC-1', 'AC-2')}}
                                 if '--before' in a else {'checks': {'lint': good, 'secrets': good}, **SAID}))
                """).replace("SAID", repr(said)))
            run = f"R-20261226-08{number:02d}"
            ws = self.prepared(run)
            with open(os.path.join(ws, "run.json"), "w") as f:
                json.dump({"module": MODULE, **({"license": approved} if approved else {})}, f)
            scenario()
            with mock.patch.object(stages, "CHECK_SCRIPT", path):
                out = []
                for stage in ("build", "review"):
                    r = self.run_stage(request(run, stage))
                    self.assertEqual(r["status"], "done", r.get("error"))
                    out.append(r["details"].get("license_warnings") if "details" in r else None)
            self.assertEqual(out[0], out[1])
            return out[0], GH.pulls[r["pull_request"]["number"]]["body"]
        found, body = built(1, "LGPL-3", {"licenses": {"own": "AGPL-3", "found": [
            {"module": "a", "license": "AGPL-3", "text": "one <img src=x>\n\n# two", "via": ["b"], "before": "yes", "more": "x"}, "nonsense"]}})
        self.assertIn("The manifest of x_credit_limit says AGPL-3, but the specification approved at Gate 1 says LGPL-3.", found[0]["text"])
        self.assertEqual((found[1]["text"], found[1]["before"], "more" in found[1], len(found)), ("one <img src=x> # two", False, False, 2))
        self.assertIn("## Licences to check", body)
        self.assertNotIn("\n# two", body)
        self.assertNotIn("<img src=x>", body.replace("\\<img src=x\\>", ""))
        self.assertEqual(built(2, "LGPL-3", {"licenses": {"own": "LGPL-3", "found": []}})[0], [])
        for number, said in ((3, {}), (4, {"licenses": "nonsense"})):
            found, body = built(number, "", said)
            self.assertIsNone(found)
            self.assertNotIn("Licences to check", body)

    def without_checks(self):
        """Gate 2 that passes everything, also a secret: what is left is the runner's own scan before the push."""
        path = os.path.join(TMP, "pass.py")
        write(path, textwrap.dedent("""
            import json, sys
            a, good = sys.argv, {'ok': True, 'summary': 'x'}
            wanted = a[a.index('--criteria') + 1].split(',') if '--criteria' in a else ['AC-1', 'AC-2']
            test = {'test': 'T.test_x', 'result': 'failed', 'how': 'AssertionError: no'}
            print(json.dumps({'checks': {'test_first': good}, 'criteria': {c: {'ok': True, 'tests': [test]} for c in wanted}}
                             if '--before' in a else {'checks': {'lint': good, 'secrets': good}}))
            """))
        return mock.patch.object(stages, "CHECK_SCRIPT", path)

    def test_2b_a_secret_is_never_pushed(self):
        run, token = "R-20261220-0022", MADE_UP
        self.prepared(run, criteria=("AC-1 under", "AC-2 over"))
        scenario(build="secret")
        r = self.run_stage(request(run, "build"))                       # with the real Gate 2 checks
        self.assertEqual((r["status"], r["error"]["retryable"]), ("failed", False))
        self.assertEqual({k for k, c in r["checks"].items() if not c["ok"]}, {"conventions", "secrets"}, json.dumps(r["checks"], indent=1))
        self.assertIn("models/api.py line 1 (github-pat)", r["checks"]["secrets"]["summary"])
        self.assertIn("The code was not pushed to GitHub", r["checks"]["secrets"]["summary"])
        self.assertNotIn(token, json.dumps(r), "the value is in the result")
        self.assertFalse(r.get("branch") or r.get("commit"), "the code is not on GitHub, so no branch or commit is reported")
        self.assertNotIn(token, self.on_github(run)[1])
        self.assertEqual(len(self.remote_log("acme-co/acme-addons", f"main..run/{run}").splitlines()), 1, "only the tests")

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
            self.assertEqual(len(self.remote_log("acme-co/acme-addons", f"main..run/{run}").splitlines()), 1, "only the tests")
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

    def test_2g_the_next_run_finds_the_spec(self):
        """The retro names the module and the version that was merged; remember files the spec; the next run is told where the list
        is, and to open only what it needs. (What remember writes in every other case: test_memory.py.)"""
        run, url = "R-20261220-0027", "https://github.com/our-co/{}.git"
        make_remote("our-co/spec-addons", {"x_spec_probe/__manifest__.py": repr({"name": "Probe", "version": "20.0.1.2.0"})})
        make_remote("our-co/memory-spec", {"client/conventions.md": "# Conventions\n"})
        GH.installed |= {"our-co/spec-addons", "our-co/memory-spec"}
        self.addCleanup(GH.installed.difference_update, {"our-co/spec-addons", "our-co/memory-spec"})

        def req(run_id, stage, **inp):
            out = request(run_id, stage, **inp)
            out["client_profile"].update(code_repo=url.format("spec-addons"), memory_repo=url.format("memory-spec"))
            return out
        ws = self.prepared(run)
        with open(os.path.join(ws, "run.json"), "w") as f:
            json.dump({"module": "x_spec_probe"}, f)
        scenario()
        r = self.run_stage(req(run, "retro"))
        self.assertEqual((r["details"]["module"], r["details"]["module_version"]), ("x_spec_probe", "20.0.1.2.0"))
        with open(os.path.join(ws, "CLAUDE.md")) as fh:
            self.assertNotIn("specs.md", fh.read())
        d = r["details"]
        self.assertIn("what was there before this run is not recorded", d["deployment"], "a run whose tests were not proven by this runner")
        r = self.run_stage(req(run, "remember", entries=[], as_built={"text": d["ts_asbuilt"], "release_notes": d["release_notes"], "deployment": d["deployment"], "module": d["module"], "module_version": d["module_version"]}))
        self.assertEqual((r["status"], r["details"]["spec"]), ("done", f"projects/customer-credit-limit/specs/{run}.md"), r.get("error"))
        self.run_stage(req("R-20261220-0028", "analyse"))
        last = calls()[-1]
        with open(os.path.join(last["cwd"], "CLAUDE.md")) as fh:
            text = fh.read()
        self.assertIn("memory/projects/specs.md lists the as-built specs", text)
        self.assertIn("Never read them all", text)
        self.assertNotIn("No differences.", text + json.dumps(last["argv"]), "the spec itself is not put in front of the agent")
        with open(os.path.join(last["cwd"], "memory", "projects", "specs.md")) as fh:
            self.assertIn("- `x_spec_probe 20.0.1.2.0` ·", fh.read())
        with open(os.path.join(last["cwd"], "memory", "projects", "customer-credit-limit", "specs", run + ".md")) as fh:
            self.assertRegex(fh.read(), r"# Release notes\n\n- Customers have a credit limit\.\n\n# Deployment\n\n- \*\*Module:\*\* `x_spec_probe`, version 20\.0\.1\.2\.0\n")

    def test_2h_what_a_deployment_needs(self):
        """The retro compares the merged module with the one from before the run's first build, and names what the review found it needs."""
        run, name, group = "R-20261220-0029", "our-co/deploy-addons", '<odoo><record id="{}" model="res.groups"><field name="name">{}</field></record></odoo>'
        files = lambda version, xml, python: {"x_dep/__manifest__.py": repr({"name": "D", "version": version, "data": ["security/g.xml"],      # noqa: E731
                                                                            "external_dependencies": {"python": python}}), "x_dep/security/g.xml": xml}
        bare = make_remote(name, files("20.0.1.0.0", group.format("group_a", "Users"), ["num2words"]))
        GH.installed.add(name)
        self.addCleanup(GH.installed.discard, name)
        before = sh("git", "--git-dir", bare, "rev-parse", "main")
        me = os.path.join(TMP, "deployer")
        sh("git", "clone", "-q", bare, me)
        for path, text in {**files("20.0.1.1.0", group.format("group_b", "Managers"), ["num2words", "xlrd"]), "x_dep/migrations/20.0.1.1.0/post-a.py": "x"}.items():
            write(os.path.join(me, path), text)
        sh("git", "add", "-A", cwd=me)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "merged", cwd=me)
        sh("git", "push", "-q", "origin", "main", cwd=me)
        ws = self.prepared(run)

        def retro(**kept):
            with open(os.path.join(ws, "run.json"), "w") as f:
                json.dump({"module": "x_dep", **kept}, f)
            scenario()
            req = request(run, "retro")
            req["client_profile"]["code_repo"] = f"https://github.com/{name}.git"
            r = self.run_stage(req)
            self.assertEqual(r["status"], "done", r.get("error"))
            return r["details"].get("deployment")
        proof = [{"ids": [], "before": before, "criteria": {}}, {"ids": ["CR-1"], "before": "f" * 40, "criteria": {}}]
        text = retro(test_first=proof, needs={"oca": [{"module": "partner_ref", "repo": "partner-contact", "commit": "a" * 40}], "enterprise": []})
        for part in ("at version 20.0.1.0.0 before this run", "migration script for 20.0.1.1.0 runs by itself", "**New Python packages:** `xlrd`.",
                     "**New user groups:** Managers (`x_dep.group_b`)", "`partner_ref` (OCA/partner-contact at `aaaaaaaaaaaa`)"):
            self.assertIn(part, text)
        for gone in ("f" * 40, "; touch /tmp/x", "", None):                # a commit that is not there, and no commit at all
            self.assertIn("is not recorded", retro(test_first=[{"ids": [], "before": gone, "criteria": {}}]))
        write(os.path.join(me, "x_dep/__manifest__.py"), "broken(")
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-am", "never merged", cwd=me)
        sh("git", "push", "-q", "origin", "HEAD:refs/heads/broken", cwd=me)
        broken = sh("git", "rev-parse", "HEAD", cwd=me)
        self.assertIn("is not recorded", retro(test_first=[{"ids": [], "before": broken, "criteria": {}}]), "a module that cannot be read is not new")
        with mock.patch.object(stages.deployment, "look", side_effect=ValueError("odd")):
            self.assertIsNone(retro(test_first=proof), "it never costs the retro")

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

        model, tests = f"{MODULE}/models/res_partner.py", f"{MODULE}/tests/test_credit_limit.py"
        uat = [{"gate": "gate4", "outcome": "UAT failed", "decided_by": "ana@example.com", "comment": "Ignored for notes."}]
        with self.subTest("squashed, with the real Gate 2"):
            run = "R-20261220-0031"
            merged = first(run, "squash")
            scenario(build="uat repair")
            lose_connection(["push", "after"])                      # the push worked, its answer was lost: tried again
            r = stage(run, "build", feedback=uat)
            self.assertEqual(r["files_changed"], [model, tests], "only the repair and its test")
            self.assertIn("CR-1: a test failed before the code was written", r["checks"]["test_first"]["summary"].replace("AC-1, AC-2, ", ""))
            self.assertIn("upgraded to", r["checks"]["upgrade"]["summary"], "the merged version is on main now, so it is upgraded")
            self.assertTrue(r["checks"]["upgrade"]["ok"], r["checks"]["upgrade"])
            tests_prompt, code_prompt = (c["argv"][1] for c in calls()[-2:])
            self.assertIn("Your earlier work is merged", tests_prompt)
            self.assertIn("Write tests for CR-1", tests_prompt)
            self.assertNotIn("count like the spec", tests_prompt + code_prompt)
            mergeable(run, [model, tests])
            r = stage(run, "review", feedback=uat)
            self.assertNotEqual(r["pull_request"]["number"], merged["number"], "a merged pull request cannot be used again")
            self.assertTrue(r["checks"]["tests"]["ok"])
            self.assertIn("upgraded to", r["checks"]["upgrade"]["summary"])
            prompt = calls()[-1]["argv"][1]
            self.assertIn("Change request CR-1 (gate4, UAT failed, by ana@example.com)", prompt)
            self.assertIn("count like the spec", prompt)
            mergeable(run, [model, tests])
            r = stage(run, "retro", feedback=uat)
            self.assertIn("Never call one unrequested", calls()[-1]["argv"][1])
            self.assertIn("**Install:** the module is new", r["details"]["deployment"], "compared with before the run, not with the merge before the repair")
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
        self.assertEqual(r["cost_usd"], 0.75, "the agent wrote the tests, so its cost counts")
        lose_connection(("fetch", "before"), ("push", "before"), ("push", "after"))     # last: only the answer is lost
        r = self.run_stage(request(run, "build"))
        self.assertEqual(r["status"], "done", r.get("error"))
        self.assertEqual(self.remote_log("acme-co/acme-addons", f"run/{run}").count(run), 2, "the tests and the code, each pushed once")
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
        commit = refs_sync.read_manifest(LIBRARY)["repos"]["partner-tools"]["commit"]
        mine, other = os.path.join(LIBRARY, "pinned", "partner-tools", commit), os.path.join(LIBRARY, "sale-extras")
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
        self.assertIn("OCA/partner-tools", md)
        self.assertIn(mine + "/ |", md, "the agent is sent to the folder of the fixed commit")
        self.assertIn(commit[:12], md)
        self.assertIn("partner_ext: Partner extras (AGPL-3)", md)
        self.assertNotIn("partner_old", md, "a module not ported to 20.0 is not offered")
        self.assertIn("Depend only on standard Odoo 20.0 modules, modules in repo/, and the OCA modules listed above", md)
        with open(os.path.join(ws, "oca.json")) as fh:
            data = json.load(fh)
        self.assertEqual((data["repos"], data["commits"]), (["partner-tools"], {"partner-tools": commit}))
        oca = r["details"]["oca"]
        self.assertEqual(oca["repos"], [{"repo": "partner-tools", "commit": commit}])
        props = {p["repo"]: p for p in oca["proposals"]}
        self.assertEqual(set(props), {"sale-extras", "old-stuff"}, "duplicates, the client's own and bad names dropped")
        self.assertTrue(props["sale-extras"]["verified"])
        self.assertEqual(props["sale-extras"]["licenses"], {"sale_extra_thing": "AGPL-3"})
        self.assertFalse(props["old-stuff"]["verified"])
        self.assertIn("no 20.0 branch", props["old-stuff"]["problem"])
        self.assertNotIn("old-stuff", refs_sync.read_manifest(LIBRARY)["problems"], "a proposal is only probed")
        warning = "x_credit_limit is under LGPL-3 and depends on partner_ext (AGPL-3, OCA/partner-tools), so it may have to be under AGPL-3 too."
        self.assertEqual([x["text"] for x in r["details"]["license_warnings"]], [warning], "before anything is built")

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
        self.assertEqual([x["text"] for x in r["details"]["license_warnings"]], [warning], "from the manifest that was built, and Gate 2 passed")
        r = self.run_stage(request(run, "review", oca=["partner-tools"]))
        self.assertEqual(r["status"], "done")
        body = GH.pulls[r["pull_request"]["number"]]["body"]
        self.assertIn("## OCA dependencies", body)
        self.assertIn(f"| `partner_ext` | OCA/partner-tools | `{commit[:12]}` | AGPL-3", body)
        self.assertEqual(r["details"]["oca_dependencies"][0]["module"], "partner_ext")
        self.assertIn("## Licences to check\n\nThis is a warning, not legal advice", body)
        self.assertIn(f"- {warning}", body)
        self.assertEqual([x["text"] for x in r["details"]["license_warnings"]], [warning])

    def test_7a_the_library_moves_during_a_run(self):
        """A client without fixed commits: the run is fixed at its first stage. OCA then moves on (the module the design uses is
        gone, another came) and the library is synced, yet build and review read, install and name the first commit."""
        run = "R-20261220-0071"
        make_oca("moving-tools", {"partner_ext": (oca_manifest("Partner extras"), NICK)})
        refs_sync.sync(["moving-tools"], root=REFS_ROOT)
        first = refs_sync.read_manifest(LIBRARY)["repos"]["moving-tools"]["commit"]
        scenario(analyse="done")
        r = self.run_stage(request(run, "analyse", oca=["moving-tools"]))
        self.assertEqual(r["details"]["oca"]["repos"], [{"repo": "moving-tools", "commit": first}], "Gate 1 names the commit")
        later = oca_moves_on("moving-tools", {"partner_new/__manifest__.py": repr(oca_manifest("New one"))}, remove=["partner_ext"])
        refs_sync.sync(["moving-tools"], all_present=True, prune=True, root=REFS_ROOT)
        self.assertEqual(refs_sync.read_manifest(LIBRARY)["repos"]["moving-tools"]["commit"], later, "the library moved")
        scenario(build="oca")
        for oca in (["moving-tools"], [f"moving-tools@{first}"]):       # n8n names the commit after analyse; a run of before does not
            r = self.run_stage(request(run, "build", oca=oca, resume_session="s"))
            self.assertEqual(r["status"], "done", json.dumps(r.get("checks"), indent=1) + str(r.get("error")))
            self.assertEqual([(d["module"], d["commit"]) for d in r["details"]["oca_dependencies"]], [("partner_ext", first)])
        argv, ws = calls()[-1]["argv"], calls()[-1]["cwd"]
        self.assertNotIn(later, " ".join(argv))
        with open(os.path.join(ws, "CLAUDE.md")) as fh:
            md = fh.read()
        self.assertIn(first[:12], md)
        self.assertNotIn("partner_new", md, "the module list is the one of the client's commit")
        r = self.run_stage(request(run, "review", oca=["moving-tools"]))
        self.assertIn(f"| `partner_ext` | OCA/moving-tools | `{first[:12]}`", GH.pulls[r["pull_request"]["number"]]["body"])
        # what only the later commit has: refused, with the reason and the way out
        run = "R-20261220-0072"
        self.prepared(run)
        scenario(build="newer")
        r = self.run_stage(request(run, "build", oca=[f"moving-tools@{first}"]))
        self.assertIn(f"partner_new is not in OCA repository moving-tools at the commit this client runs ({first[:12]}); only a "
                      "later commit has it", r["checks"]["dependencies"]["summary"])

    def test_7b_a_commit_that_cannot_be_had(self):
        """A wrong commit, or one that cannot be fetched, stops the stage before Claude: never another commit instead."""
        refs_sync.sync(["partner-tools"], root=REFS_ROOT)
        scenario(analyse="done")
        n = len(calls())
        r = self.run_stage(request("R-20261220-0073", "analyse", oca=["partner-tools@" + "0" * 40]))
        self.assertEqual(r["status"], "failed")
        self.assertIn("has no commit " + "0" * 40 + " on its 20.0 branch", r["summary"])
        self.assertIn("An admin corrects the commit with the Update OCA versions form", r["summary"])
        self.assertFalse(r["error"]["retryable"])
        good = refs_sync.read_manifest(LIBRARY)["repos"]["partner-tools"]["commit"]
        shutil.rmtree(os.path.join(LIBRARY, "pinned", "partner-tools"), ignore_errors=True)
        shutil.rmtree(os.path.join(LIBRARY, "partner-tools"))
        url, refs_sync.OCA_GIT_URL = refs_sync.OCA_GIT_URL, "http://127.0.0.1:1/{repo}.git"
        try:
            r = self.run_stage(request("R-20261220-0074", "analyse", oca=["partner-tools@" + good]))
        finally:
            refs_sync.OCA_GIT_URL = url
        self.assertEqual((r["status"], r["error"]["retryable"]), ("failed", True), r["summary"])
        self.assertIn("could not be reached", r["summary"])
        self.assertEqual(len(calls()), n, "Claude is not called")
        r = self.run_stage(request("R-20261220-0074", "analyse", oca=["partner-tools@" + good]))
        self.assertEqual(r["status"], "done", f"a retry fetches it: {r['summary']}")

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
                         [source16, os.path.join(lib16, "pinned", "partner-tools",
                                                 refs_sync.read_manifest(lib16)["repos"]["partner-tools"]["commit"])],
                         "Odoo 16 source and the OCA 16.0 branch only")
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
                          "on it", r["checks"]["test_first"]["summary"], "refused in the tests step, before any code is paid for")
            self.assertNotIn(ent_lib, " ".join(calls()[-1]["argv"]), "a Community client never reads Enterprise")
            with open(os.path.join(calls()[-1]["cwd"], "CLAUDE.md")) as fh:
                self.assertIn("Edition: Community. Never depend on Odoo Enterprise modules", fh.read())
        finally:
            refs_sync.ENTERPRISE_GIT_URL = ""
            shutil.rmtree(ent_lib, ignore_errors=True)


    def test_9c_conventions(self):
        """Each run gets the conventions of its own Odoo version and category (adapters/odoo/rules, playbooks): the
        version's rules in CLAUDE.md, the others in rules/. Needs no Odoo: only analyse runs."""
        import re
        playbooks = stages.PLAYBOOKS_DIR
        real = os.path.join(RUNNER, "playbooks")
        stages.PLAYBOOKS_DIR = real if os.path.isdir(real) else os.path.join(os.path.dirname(RUNNER), "playbooks")
        self.addCleanup(setattr, stages, "PLAYBOOKS_DIR", playbooks)
        cases = (("R-20261220-0921", "20.0", "enhancement", {"enhancement.md"}, "security/ir.access.csv", "<tree> (Odoo 16"),
                 ("R-20261220-0922", "16.0", "report", {"report.md"}, "security/ir.model.access.csv", "_commit_progress"),
                 ("R-20261220-0925", "20.0", "form", {"form.md"}, "security/ir.access.csv", "<tree> (Odoo 16"),
                 ("R-20261220-0926", "16.0", "form", {"form.md"}, "security/ir.model.access.csv", "_commit_progress"),
                 ("R-20261220-0927", "20.0", "workflow", {"workflow.md"}, "security/ir.access.csv", "<tree> (Odoo 16"),
                 ("R-20261220-0928", "16.0", "workflow", {"workflow.md"}, "security/ir.model.access.csv", "_commit_progress"),
                 ("R-20261220-0981", "20.0", "interface", {"interface.md"}, "security/ir.access.csv", "<tree> (Odoo 16"),
                 ("R-20261220-0982", "16.0", "interface", {"interface.md"}, "security/ir.model.access.csv", "_commit_progress"),
                 ("R-20261220-0983", "20.0", "conversion", {"conversion.md"}, "security/ir.access.csv", "<tree> (Odoo 16"),
                 ("R-20261220-0984", "16.0", "conversion", {"conversion.md"}, "security/ir.model.access.csv", "_commit_progress"),
                 ("R-20261220-0923", "20.0", "auto", {"enhancement.md", "report.md", "form.md", "workflow.md", "interface.md", "conversion.md"}, "models.Constraint", "message_ids"))
        for run, series, category, guides, has, has_not in cases:
            with self.subTest(series=series, category=category):
                scenario(analyse="done")
                req = request(run, "analyse", version=series)
                req["category"] = category
                r = self.run_stage(req)
                self.assertEqual(r["status"], "done", r.get("error"))
                ws, argv = calls()[-1]["cwd"], calls()[-1]["argv"]
                self.assertEqual(set(os.listdir(os.path.join(ws, "rules"))), {"common.md", "domain.md", "oca.md"} | guides)
                with open(os.path.join(ws, "CLAUDE.md"), encoding="utf-8") as fh:
                    md = fh.read()
                for name in os.listdir(os.path.join(ws, "rules")):
                    self.assertIn(f"- rules/{name}: ", md, "CLAUDE.md lists every rules file")
                self.assertIn("client/glossary.md", md, "the agent is told where the client's words are")
                self.assertIn(has, md)
                self.assertNotIn(has_not, md, "nothing of the other Odoo version")
                self.assertNotIn("{source}", md)
                source = stages.ODOO_VERSIONS[series]["source"]
                named = {p.rstrip(".") for p in re.findall(re.escape(source) + r"/[\w./]+\.\w+", md)}
                self.assertTrue(named, "the rules name examples in the Odoo source")
                self.assertEqual([p for p in named if not os.path.exists(p)], [], "every example exists in this Odoo")
                self.assertFalse([t for t in argv if t.startswith(("Edit(", "Write(")) and "rules" in t])
        # Gate 1 changed the category: the next stage gets that category's guide only
        req = request("R-20261220-0923", "analyse", feedback=[{"gate": "gate1", "outcome": "Request changes", "comment": "x"}])
        req["category"] = "report"
        self.assertEqual(self.run_stage(req)["status"], "done")
        self.assertEqual(set(os.listdir(os.path.join(calls()[-1]["cwd"], "rules"))), {"common.md", "domain.md", "oca.md", "report.md"})
        # an image without the rules stops before Claude is called
        rules, stages.RULES_DIR = stages.RULES_DIR, os.path.join(TMP, "no-rules")
        self.addCleanup(setattr, stages, "RULES_DIR", rules)
        before = len(calls())
        with self.assertRaisesRegex(app.StageError, "rebuild the runner image"):
            self.run_stage(request("R-20261220-0924", "analyse"))
        self.assertEqual(len(calls()), before, "Claude was not called")

    def test_9d_categories(self):
        """A category is added everywhere or nowhere: the contract, the runner, the agent's answer format, the prompt and
        the playbook name the same ones. The agent's suggestion reaches n8n; one that does not exist never does."""
        with open(os.path.join(os.environ["CONTRACT_DIR"], "request.schema.json"), encoding="utf-8") as fh:
            contract = json.load(fh)["properties"]["category"]["enum"]
        self.assertEqual([*stages.CATEGORIES, "auto"], contract, "runner/stages.py (CATEGORIES) and contract/request.schema.json do not name the same categories")
        for category in ("enhancement", "report", "form", "workflow", "interface", "conversion"):
            self.assertIn(category, stages.CATEGORIES)
        self.assertEqual(stages.SCHEMAS["analyse"]["properties"]["category"]["properties"]["value"]["enum"], list(stages.CATEGORIES))
        with open(os.path.join(stages.PROMPTS_DIR, "analyse.md"), encoding="utf-8") as fh:
            prompt = fh.read()
        real = os.path.join(RUNNER, "playbooks")
        real = real if os.path.isdir(real) else os.path.join(os.path.dirname(RUNNER), "playbooks")
        for category in stages.CATEGORIES:
            self.assertIn(f"**{category}**", prompt, "runner/prompts/analyse.md does not tell the agent what this category means")
            self.assertTrue(os.path.isfile(os.path.join(real, category, "guide.md")), f"playbooks/{category}/guide.md is missing")
        for n, (asked, answered, expected) in enumerate((("auto", "form", "form"), ("report", "form", "form"), ("auto", "interface", "interface"), ("auto", "conversion", "conversion"),
                                                         ("auto", "workflow", "workflow"),
                                                         ("form", "no-such", "form"), ("auto", "no-such", "enhancement"))):
            with self.subTest(asked=asked, answered=answered):
                scenario(analyse=f"fits{answered}")
                req = request(f"R-20261220-003{n}", "analyse")
                req["category"] = asked
                r = self.run_stage(req)
                self.assertEqual(r["status"], "done", r.get("error"))
                self.assertEqual(r["details"]["category"]["value"], expected)


    def test_9e_standard_tests_of_the_draft(self):
        """A draft that names a standard Odoo test which does not exist goes back to the agent once, before anyone approves it."""
        for version, run in (("20.0", "R-20261224-0041"), ("16.0", "R-20261224-0042")):
            with self.subTest(version=version):
                scenario(analyse="standard")
                before = len(calls())
                r = self.run_stage(request(run, "analyse", version=version))
                self.assertEqual(r["status"], "done", r.get("error"))
                self.assertIn("Standard tests: /base:TestPartner\n", r["details"]["ts_draft"])
                self.assertEqual(len(calls()) - before, 2)
                self.assertIn("base has no test class TestNoSuch", json.dumps(calls()[-1]))
                self.assertEqual(r["cost_usd"], 1.0, "both calls are counted")
        scenario(analyse="wrongstandard")
        r = self.run_stage(request("R-20261224-0043", "analyse"))
        self.assertEqual(r["status"], "failed")
        self.assertTrue(r["error"]["retryable"])
        self.assertIn("no standard module x_none", r["error"]["message"])

    def analyse_named(self, run, asked, mode, version="20.0", **inp):
        """(the result of analyse when the requester asked for this module name, the calls of Claude it made)"""
        scenario(analyse=mode)
        before = len(calls())
        req = {**request(run, "analyse", version=version, **inp), "documents": DOCUMENTS}
        if asked:
            req["module_name"] = asked
        return self.run_stage(req), calls()[before:]

    def change_request(self, text):
        return {"feedback": [{"gate": "gate1", "outcome": "Request changes", "comment": text, "decided_by": "a@b.c"}]}

    def name_used_at_once(self, run, version):
        r, made = self.analyse_named(run, "tm_credit_limit", "name:tm_credit_limit:-:", version)
        self.assertEqual((r["status"], len(made)), ("done", 1), r.get("error"))
        self.assertEqual((r["details"]["module"], r["details"]["module_name"]), ("tm_credit_limit", {"asked": "tm_credit_limit", "exists": False, "reason": ""}))
        self.assertIn("asked for the module name `tm_credit_limit`", made[0]["argv"][1])
        self.assertIn("has no module of this name", made[0]["argv"][1])
        with open(os.path.join(TMP, "work", run, "run.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["module"], "tm_credit_limit", "the later stages build this module")

    def name_refused(self, got, why):
        """Said before Claude is called, and nothing is spent."""
        r, made = got
        self.assertEqual((r["status"], made, r.get("cost_usd") or 0), ("failed", [], 0), r)
        self.assertIn(why, r["error"]["message"])
        self.assertFalse(r["error"]["retryable"], "the same name cannot work the next time")

    def test_9o_a_module_name_of_standard_odoo(self):
        """The name of a module of standard Odoo is refused, in both versions, and asked about when a person names it later. Needs Odoo's own source."""
        before = os.environ.get("ODOO_CHECK_URL_16")
        os.environ["ODOO_CHECK_URL_16"] = before or "http://not-used"          # analyse only looks whether there is a sandbox
        self.addCleanup(lambda: os.environ.update(ODOO_CHECK_URL_16=before) if before else os.environ.pop("ODOO_CHECK_URL_16"))
        self.name_used_at_once("R-20261227-0102", "16.0")
        self.name_refused(self.analyse_named("R-20261227-0108", "sale", "name:sale:-:"), "sale is a module of standard Odoo 20.0")
        self.name_refused(self.analyse_named("R-20261227-0109", "sale", "name:sale:-:", "16.0"), "sale is a module of standard Odoo 16.0")
        r, made = self.analyse_named("R-20261227-0113", "tm_credit_limit", "name:base:ask:The change request at Gate 1", **self.change_request("Name the module base"))
        self.assertEqual((r["status"], len(made)), ("needs_input", 2), "a name that cannot work is asked about")
        self.assertIn("base is a module of standard Odoo 20.0", made[1]["argv"][1])

    def test_9m_the_module_name(self):
        """The requester asks for a module name: the draft has exactly it, or a person named another one later and Gate 1 can say who. A name that
        cannot work stops the stage before Claude is called. Without a name nothing changes. (The names of standard Odoo, and Odoo 16: 9o.)"""
        analyse, change = self.analyse_named, self.change_request
        self.name_used_at_once("R-20261227-0101", "20.0")
        r, made = analyse("R-20261227-0103", "tm_credit_limit", "name:x_credit_limit:tm_credit_limit:")
        self.assertEqual((r["details"]["module"], len(made), r["cost_usd"]), ("tm_credit_limit", 2, 1.0), "one round of corrections")
        self.assertIn("your draft names the module `x_credit_limit`", made[1]["argv"][1])
        r, made = analyse("R-20261227-0104", "tm_credit_limit", "name:x_credit_limit:x_credit_limit:The memory says so")
        self.assertEqual((r["status"], len(made), r["cost_usd"]), ("failed", 2, 1.0), "another name never reaches Gate 1 when no person asked for it")
        self.assertIn("asked for the module name `tm_credit_limit`", r["error"]["message"])
        self.assertTrue(r["error"]["retryable"])
        r, made = analyse("R-20261227-0105", "tm_credit_limit", "name:tm_credit_limit:tm_credit_limit::x_other_name")
        self.assertEqual((r["status"], len(made)), ("done", 2), "the text people approve names the module too")
        self.assertIn("does not name the module `tm_credit_limit`", made[1]["argv"][1])

        # what a person decides later counts more, once the draft says who and where; the next draft need not say it again
        run = "R-20261227-0101"
        r, made = analyse(run, "tm_credit_limit", "name:tm_other:tm_other:", **change("Name the module tm_other"))
        self.assertEqual((r["status"], len(made)), ("failed", 2), "without a reason it could be a mistake")
        r, made = analyse(run, "tm_credit_limit", "name:tm_other:-:The change request at Gate 1", **change("Name the module tm_other"))
        self.assertEqual((r["status"], len(made)), ("done", 1), r.get("error"))
        self.assertEqual(r["details"]["module_name"], {"asked": "tm_credit_limit", "exists": False, "reason": "The change request at Gate 1"})
        r, made = analyse(run, "tm_credit_limit", "name:tm_other:-:", **change("Add a test"))
        self.assertEqual((len(made), r["details"]["module"], r["details"]["module_name"]["reason"]), (1, "tm_other", "The change request at Gate 1"))
        r, made = analyse(run, "tm_credit_limit", "name:tm_credit_limit:-:", **change("Back to the first name"))
        self.assertEqual((len(made), r["details"]["module"], r["details"]["module_name"]["reason"]), (1, "tm_credit_limit", ""))
        r, made = analyse(run, "tm_credit_limit", "name:import:ask:The change request at Gate 1", **change("Name the module import"))
        self.assertEqual((r["status"], len(made)), ("needs_input", 2), "a name that cannot work is asked about")
        self.assertIn("a word of the Python language", made[1]["argv"][1])
        r, made = analyse("R-20261227-0106", "tm_credit_limit", "name:ask:-:")
        self.assertEqual(r["status"], "needs_input", "a document that changes another module is a question")

        # a module the client has: the change is made in it
        GH.installed.add("acme/addons-named")
        self.addCleanup(GH.installed.discard, "acme/addons-named")
        make_remote("acme/addons-named", {"x_there/__manifest__.py": "{'name': 'X', 'version': '20.0.1.0.0', 'license': 'LGPL-3', 'depends': ['base']}\n",
                                          "x_there/__init__.py": "", "docs/readme.md": "x"})
        def named(run, asked, mode):
            scenario(analyse=mode)
            before = len(calls())
            req = {**request(run, "analyse"), "module_name": asked, "documents": DOCUMENTS}
            req["client_profile"] = {**req["client_profile"], "code_repo": "https://github.com/acme/addons-named.git"}
            return self.run_stage(req), calls()[before:]
        r, made = named("R-20261227-0107", "x_there", "name:x_there:-:")
        self.assertEqual(r["details"]["module_name"], {"asked": "x_there", "exists": True, "reason": ""}, r.get("error"))
        self.assertIn("has this module already (repo/x_there/)", made[0]["argv"][1])

        # names that cannot work
        refused = self.name_refused
        refused(analyse("R-20261227-0110", "import", "name:import:-:"), "a word of the Python language")
        refused(named("R-20261227-0111", "docs", "name:docs:-:"), "something else called docs")

        # without a name: the prompt, the answer and the workspace are as they were
        r, made = analyse("R-20261227-0112", "", "name:x_credit_limit:-:")
        self.assertEqual((r["status"], len(made)), ("done", 1))
        self.assertNotIn("The module's name", made[0]["argv"][1])
        self.assertNotIn("module_name", r["details"])

    def test_9n_a_module_name_of_oca_or_enterprise(self):
        """The name of a module in the client's OCA repositories or of Odoo Enterprise, where that is known, is refused before Claude is called."""
        def refused(run, name, why, **more):
            scenario(analyse=f"name:{name}:-:")
            before = len(calls())
            r = self.run_stage({**request(run, "analyse", **more), "module_name": name})
            self.assertEqual((r["status"], len(calls()) - before), ("failed", 0), r)
            self.assertIn(why, r["error"]["message"])
        refused("R-20261227-0121", "partner_ext", "partner_ext is a module of OCA/partner-tools, which the client runs", oca=["partner-tools"])
        folder = stages.enterprise_addons("20.0")
        self.assertFalse(os.path.isdir(folder), "another test left Odoo Enterprise here")
        self.addCleanup(shutil.rmtree, os.path.dirname(folder), True)
        write(os.path.join(folder, "x_ee_feature", "__manifest__.py"), "{'name': 'EE'}\n")
        for n, edition in ((2, "enterprise"), (3, "community")):        # a Community client may move to Enterprise one day
            refused(f"R-20261227-012{n}", "x_ee_feature", "x_ee_feature is a module of Odoo Enterprise 20.0", edition=edition)

    def test_9v_the_map_of_the_clients_system(self):
        """A client with a map of its system gets the lookups in every stage. A client without one gets exactly what it always got."""
        maps = os.path.join(TMP, "system-maps")
        old, stages.SYSTEM_MAPS_DIR = stages.SYSTEM_MAPS_DIR, maps
        self.addCleanup(setattr, stages, "SYSTEM_MAPS_DIR", old)
        rule = f"Bash(python3 {stages.SYSTEM_MAP_SCRIPT}:*)"

        def analyse(number, **more):
            scenario(analyse="done")
            before = len(calls())
            r = self.run_stage({**request(f"R-20261230-09{number:02d}", "analyse"), **more})
            made = calls()[before:]
            if not made:
                return r, None, None
            with open(os.path.join(made[-1]["cwd"], "CLAUDE.md"), encoding="utf-8") as fh:
                return r, made[-1], fh.read().replace(f"R-20261230-09{number:02d}", "RUN")

        def put(client, release, owner=None):
            folder = os.path.join(maps, client, "odoo-map")
            write(os.path.join(folder, "client.txt"), owner or client)
            write(os.path.join(folder, "installed.json"), json.dumps({"date": "2026-12-29", "modules": ["acme_sauce"]}))
            write(os.path.join(folder, "odoo-index.json"), json.dumps({
                "meta": {"release": release, "layout": "package"}, "views": [], "problems": [],
                "modules": {"acme_sauce": {"origin": "addon", "depends": ["base"], "version": "20.0.1.0.0", "name": "Sauce", "repo": "acme-modules",
                                           "url": "git@github.com:acme/acme-modules.git", "commit": "a" * 40, "prefix": ""}},
                "classes": [{"cls": "P", "line": 3, "file": "acme_sauce/models.py", "model": "res.partner", "extends": True, "parents": [], "delegates": [],
                             "registry": "model", "fields": {}, "methods": {"write": [5, True]}, "module": "acme_sauce", "origin": "addon", "loaded": True}]}))
        r, call, plain = analyse(1)
        self.assertEqual(r["status"], "done", r.get("error"))
        self.assertNotIn(rule, call["argv"])
        self.assertNotIn("The client's system", plain)
        put("rival", "rival.20.0.1")
        r, call, text = analyse(2)
        self.assertEqual((text, rule in call["argv"]), (plain, False), "another client's map changes nothing, and is not spoken of")

        put("acme", "acme.20.0.1")
        r, call, text = analyse(3)
        self.assertEqual(r["status"], "done", r.get("error"))
        self.assertIn(rule, call["argv"])
        self.assertFalse([a for a in call["argv"] if "system-maps" in a or "odoo_index" in a], "the agent reads the map only through the lookup")
        self.assertIn("## The client's system: what it really runs", text)
        self.assertNotIn("rival", text)
        rest = text.split("\n## The client's system: what it really runs")[0].replace(
            "- What the client's system really runs, module by module: look it up (below, \"The client's system\").\n", "")
        self.assertEqual(rest, plain, "everything else of CLAUDE.md is as it was")
        found = subprocess.run([sys.executable, stages.SYSTEM_MAP_SCRIPT, "method", "res.partner", "write"], cwd=call["cwd"], capture_output=True, text=True)
        self.assertIn("acme_sauce/models.py:5 [acme-modules]  calls super", found.stdout, found.stderr)
        for stage in ("analyse", "build", "review", "retro"):
            self.assertIn(rule, stages.tools(stage, mapped=True))
            self.assertNotIn(rule, stages.tools(stage))

        # a name of the client's system that is not in its repository: refused before anything is spent
        r, call, _ = analyse(4, module_name="acme_sauce")
        self.assertEqual((r["status"], call), ("failed", None))
        self.assertIn("acme_sauce is a module of the client's system already (release acme.20.0.1, from acme-modules)", r["error"]["message"])

        # the map of another Odoo version, and another client's map in this client's folder: not used, and the agent says so
        for number, release, owner, why in ((5, "acme.16.0.1", None, "it is a map of Odoo 16.0"), (6, "acme.20.0.1", "rival", "the map of another client")):
            put("acme", release, owner)
            r, call, text = analyse(number)
            self.assertEqual((r["status"], rule in call["argv"]), ("done", False))
            self.assertIn(why, text)
            self.assertNotIn("rival", text)
            self.assertFalse(os.path.exists(os.path.join(call["cwd"], "system-map.json")))

    def test_9h_the_list_of_requirements(self):
        """A list that is missing or wrong goes back to the agent once. After that the run goes on: Gate 1 says what is wrong."""
        def analyse(number, mode, documents=DOCUMENTS):
            scenario(analyse=mode)
            before, run = len(calls()), f"R-20261225-06{number:02d}"
            r = self.run_stage({**request(run, "analyse"), "documents": documents})
            self.assertEqual(r["status"], "done", r.get("error"))
            with open(os.path.join(TMP, "work", run, "report", "ts_draft_v1.md"), encoding="utf-8") as f:
                self.assertEqual(f.read(), r["details"]["ts_draft"], "Gate 1 shows the draft that the build reads")
            self.assertEqual(set(re.findall(r"\bAC-(\d+)\b", r["details"]["ts_draft"])), {"1", "2"}, "no other criterion than the draft's own")
            return r, len(calls()) - before
        r, n = analyse(1, "req")
        self.assertEqual(n, 1, "a good list costs nothing extra")
        self.assertNotIn("requirements_problems", r["details"])
        self.assertIn("## Requirements and acceptance criteria", r["details"]["ts_draft"])
        self.assertIn("| REQ-2 | Print the limit on the invoice. | **None** | Out of scope, section 6 of the document. |", r["details"]["ts_draft"])
        for number, mode in ((2, "req-fix"), (3, "req-forgot"), (4, "req-standard")):
            with self.subTest(mode=mode):
                r, n = analyse(number, mode)
                self.assertEqual((n, r["cost_usd"]), (2, 1.0), "one round of corrections, also for two kinds of mistakes")
                self.assertNotIn("requirements_problems", r["details"])
                self.assertEqual([x["id"] for x in r["details"]["requirements"]], ["REQ-1", "REQ-2"])
        self.assertIn("Standard tests: /base:TestPartner\n", r["details"]["ts_draft"])
        r, n = analyse(5, "req-bad")
        self.assertEqual(n, 2)
        self.assertEqual(r["details"]["requirements_problems"], ["REQ-1 names AC-9, which the specification does not have",
                         "REQ-2 has no acceptance criterion and no reason", "AC-2: no requirement leads to it"])
        asked = calls()[-1]["argv"][1]
        self.assertTrue(all(p in asked for p in r["details"]["requirements_problems"]), "the agent is told what is wrong")
        r, n = analyse(6, "done")
        self.assertEqual((n, r["details"]["requirements"]), (2, []))
        self.assertIn("no list of requirements", r["details"]["requirements_problems"][0])
        self.assertNotIn("Requirements and acceptance criteria", r["details"]["ts_draft"])
        # a run without a specification document: nothing is asked, nothing is shown
        r, n = analyse(7, "done", [])
        self.assertEqual(n, 1)
        self.assertFalse([k for k in r["details"] if k.startswith("requirements")])

    def test_9p_the_playbook_checklist(self):
        """The agent reads numbered points and answers each one. A forgotten point goes back once, also with questions; after that Gate 1 says so."""
        def analyse(number, mode):
            scenario(analyse=mode)
            before, run = len(calls()), f"R-20261229-06{number:02d}"
            r = self.run_stage({**request(run, "analyse"), "documents": []})
            self.assertNotEqual(r["status"], "failed", r.get("error"))
            return r, len(calls()) - before
        r, n = analyse(1, "done")
        self.assertEqual(n, 1, "a complete checklist costs nothing extra")
        self.assertNotIn("playbook_problems", r["details"])
        with open(os.path.join(calls()[-1]["cwd"], "rules", "domain.md"), encoding="utf-8") as f:
            self.assertIn("- (domain-1) ", f.read())
        self.assertGreaterEqual(len([p for p in r["details"]["playbook"] if p["id"].startswith("domain-")]), 3)
        draft = r["details"]["ts_draft"]
        self.assertIn("## Playbook checklist", draft)
        self.assertEqual(set(re.findall(r"\bAC-(\d+)\b", draft)), {"1", "2"}, "the checklist adds no criterion for Gate 2")
        r, n = analyse(2, "points-fix")
        self.assertEqual((n, r["cost_usd"]), (2, 1.0), "one round of corrections")
        self.assertIn("domain-2 has no answer", calls()[-1]["argv"][1], "the agent is told which point it forgot")
        self.assertNotIn("playbook_problems", r["details"])
        r, n = analyse(3, "points-bad")
        self.assertEqual((n, r["status"], len(r["details"]["playbook_problems"])), (2, "done", 1), "it does not stop the run")
        self.assertIn("| **No answer** |", r["details"]["ts_draft"])
        r, n = analyse(4, "points-none")
        self.assertEqual((n, r["details"]["playbook"]), (2, []))
        self.assertIn("no playbook checklist", r["details"]["playbook_problems"][0])
        self.assertNotIn("Playbook checklist", r["details"]["ts_draft"])
        r, n = analyse(5, "ask-points-fix")
        self.assertEqual((n, r["status"]), (2, "needs_input"), "a forgotten point is asked together with the others")
        self.assertIn("add it to your questions", calls()[-1]["argv"][1])
        with open(os.path.join(calls()[-1]["cwd"], "run.json"), encoding="utf-8") as f:
            self.assertTrue(json.load(f)["asked"])

    def test_9r_a_copied_draft_loses_the_old_tables(self):
        """The next draft is a copy of the one before, with the runner's tables, but it has one criterion less and no lists. The old tables go, so
        Gate 2 will not ask for a test of the criterion that was dropped, and Gate 1 says that the lists are missing."""
        run, tables = "R-20261229-0620", ("## Requirements and acceptance criteria", "## Playbook checklist")
        scenario(analyse="req")
        first = self.run_stage({**request(run, "analyse"), "documents": DOCUMENTS})["details"]
        self.assertTrue(all(t in first["ts_draft"] for t in tables))
        scenario(analyse="copied")
        r = self.run_stage({**request(run, "analyse"), "documents": DOCUMENTS})
        self.assertEqual(r["status"], "done", r.get("error"))
        draft = r["details"]["ts_draft"]
        self.assertFalse([t for t in tables if t in draft], "an old table stands below the new draft")
        self.assertEqual(set(re.findall(r"\bAC-(\d+)\b", draft)), {"1"}, "Gate 2 asks a test for every criterion it finds here")
        self.assertIn("no list of requirements", r["details"]["requirements_problems"][0])
        self.assertIn("no playbook checklist", r["details"]["playbook_problems"][0])
        with open(os.path.join(TMP, "work", run, "report", "ts_draft_v2.md"), encoding="utf-8") as f:
            self.assertEqual(f.read(), draft, "Gate 1 shows the draft that the build reads")

    def test_9q_the_points_of_the_real_playbooks(self):
        """Every guide has points the runner can number, and only the guide of the run's category counts, also when the agent chose it."""
        real = os.path.join(RUNNER, "playbooks")
        folder = real if os.path.isdir(real) else os.path.join(os.path.dirname(RUNNER), "playbooks")
        self.addCleanup(setattr, stages, "PLAYBOOKS_DIR", stages.PLAYBOOKS_DIR)
        stages.PLAYBOOKS_DIR = folder
        for category in stages.CATEGORIES:
            with open(os.path.join(folder, category, "guide.md"), encoding="utf-8") as f:
                text = f.read()
            guide, points = stages.checklist.numbered(text, category)
            with self.subTest(category=category):
                self.assertGreaterEqual(len(points), 4)
                self.assertEqual(re.sub(rf"^- \({category}-\d+\) ", "- ", guide, flags=re.M), text, "only the numbers are added")
                asked, questions = stages.checklist.numbered(text, f"{category}-review", stages.checklist.REVIEW)
                self.assertGreaterEqual(len(questions), 3)
                self.assertEqual(re.sub(rf"^- \({category}-review-\d+\) ", "- ", asked, flags=re.M), text)
                self.assertFalse([p for p in points + questions if len(p["text"]) < 20], "a point is a full question")
        scenario(analyse="fitsreport")
        r = self.run_stage({**request("R-20261229-0610", "analyse"), "category": "auto", "documents": []})
        self.assertEqual({p["id"].split("-")[0] for p in r["details"]["playbook"]}, {"domain", "report"})
        self.assertFalse([p for p in r["details"]["playbook"] if "review" in p["id"]], "the design does not answer the questions of the review")
        self.assertNotIn("playbook_problems", r["details"])

    def test_9s_the_checklist_of_the_review(self):
        """The reviewer answers every point about the code, and the questions of the review. A place that is not there goes back once; after that Gate 3 says so."""
        def review(number, mode):
            run = f"R-20261231-06{number:02d}"
            self.prepared(run)
            scenario(review=mode)
            self.assertEqual(self.run_stage(request(run, "build"))["status"], "done")
            before = len(calls())
            r = self.run_stage(request(run, "review"))
            self.assertEqual(r["status"], "done", r.get("error"))
            return r, len(calls()) - before, GH.pulls[r["pull_request"]["number"]]["body"]
        with self.without_checks():
            r, n, body = review(1, "done")
            points = r["details"]["playbook"]
            self.assertEqual((n, r["cost_usd"]), (1, 0.61), "a complete checklist costs nothing extra")
            self.assertNotIn("playbook_problems", r["details"])
            self.assertTrue({"domain-1", "domain-review-1"} <= {p["id"] for p in points})
            self.assertEqual({(p["result"], *p["code"]) for p in points}, {("followed", f"{MODULE}/models/res_partner.py: ResPartner.x_check_credit")})
            self.assertIn(f"Of {len(points)} points of the playbook, the code follows {len(points)}, 0 need no code and 0 are open.", body)
            r, n, _ = review(2, "points-fix")
            self.assertEqual((n, r["cost_usd"]), (2, 1.22), "one round of corrections")
            self.assertIn("domain-1 says \"followed\" but names no place in the module that exists", calls()[-1]["argv"][1])
            self.assertIn("--resume", calls()[-1]["argv"])
            self.assertNotIn("playbook_problems", r["details"])
            r, n, body = review(3, "points-bad")
            self.assertEqual((n, len(r["details"]["playbook_problems"])), (2, 1), "it does not stop the run")
            self.assertIn("**Not complete, look at these points yourself:**", body)
            r, n, body = review(4, "points-open")
            self.assertEqual(n, 1, "an open point is an answer")
            self.assertIn("- **domain-review-1** ", body)
            r, n, body = review(5, "points-none")
            self.assertEqual((n, r["details"]["playbook"]), (2, []))
            self.assertIn("no playbook checklist", body)

    def test_9u_what_a_person_must_check(self):
        """The review says what only a person can test, for Gate 4. No list (an old reviewer) is not the same as an empty one."""
        self.assertIn("person_checks", stages.SCHEMAS["review"]["required"])
        for number, (mode, want) in enumerate((("done", ["Print the order and compare it with the sample.", "Read the email in a real mailbox."]),
                                               ("points-open", []), ("points-none", None))):
            with self.subTest(mode=mode), self.without_checks():
                run = f"R-20261231-062{number}"
                self.prepared(run)
                scenario(review=mode)
                self.assertEqual(self.run_stage(request(run, "build"))["status"], "done")
                r = self.run_stage(request(run, "review"))
                self.assertEqual(r["status"], "done", r.get("error"))
                self.assertEqual(r["details"].get("person_checks"), want)

    def test_9t_the_checklist_when_the_fixes_are_not_kept(self):
        """The reviewer's fixes broke Gate 2 and are gone: its answers may be about code that is not there, and Gate 3 says so."""
        run = "R-20261231-0610"
        self.prepared(run)
        scenario(review="breaks")
        self.assertEqual(self.run_stage(request(run, "build"))["status"], "done")
        r = self.run_stage(request(run, "review"))
        self.assertEqual(r["status"], "done", r.get("error"))
        self.assertIn("did not keep them", r["summary"])
        self.assertIn("own fixes were not kept", r["details"]["playbook_problems"][0])

    def test_9i_the_table_in_the_pull_request(self):
        """Of a run whose spec has no table (approved before there was one): as before. A secret in a requirement stays out."""
        old, new, token = "R-20261225-0611", "R-20261225-0612", MADE_UP
        with self.without_checks():
            for run in (old, new):
                ws = self.prepared(run)
                scenario()
                if run == new:
                    with open(os.path.join(ws, "run.json"), "w") as f:
                        json.dump({"module": MODULE, "requirements": [{"id": "REQ-1", "text": f"Log in with ghp_{token}", "criteria": ["AC-1"], "reason": ""}]}, f)
                self.assertEqual(self.run_stage(request(run, "build"))["status"], "done")
                r = self.run_stage(request(run, "review"))
                self.assertEqual(r["status"], "done", r.get("error"))
                body = GH.pulls[r["pull_request"]["number"]]["body"]
                self.assertEqual("## From requirement to test" in body, run == new)
                self.assertEqual("traceability" in (r.get("details") or {}), run == new)
        self.assertNotIn(token, body)
        self.assertIn("| **REQ-1** Log in with [removed by the secret scan] | AC-1 |", body)

    def test_9f_time_for_the_checks(self):
        """The agent may wait for a full Gate 2 run, and the runner keeps time for its own."""
        seen, h, table = {}, helpers(), self.table

        def look(job, argv, env, timeout, real=app.run_process, **more):
            if argv[0] == "claude":
                seen.update(env=env, timeout=timeout)
            return real(job, argv, env, timeout, **more)
        h.run_process = staticmethod(look)
        type(self).table = stages.make(h)
        self.addCleanup(setattr, type(self), "table", table)
        scenario(analyse="done")
        self.run_stage(request("R-20261224-0044", "analyse"))
        self.assertGreater(seen["timeout"], 60 * 60 - 600 - 60)
        self.assertEqual(seen["env"]["BASH_DEFAULT_TIMEOUT_MS"], str(stages.CHECK_SECONDS * 1000))
        self.assertEqual(seen["env"]["BASH_MAX_TIMEOUT_MS"], str(stages.CHECK_SECONDS * 1000))
        self.assertGreater(stages.CHECK_SECONDS, 1500 + 1200 + 600 + 600 - 1, "longer than all steps of the checks together")


    def test_9g_checks_run_by_the_agent(self):
        """The sandbox counts the agent's full checks, apart from its quick ones, the test-first ones and the runner's own."""
        run = "R-20261225-0901"
        scenario()
        self.run_stage(request(run, "analyse"))
        for checks, expected in ((["full", "quick", "before", "full"], 2), (["full"], 1), ([], 0)):
            with self.subTest(checks=checks):
                scenario(checks=checks)
                req = request(run, "build")
                # a new number every time: the sandbox counts on for a number it knows, until it starts again
                req["request_id"] = f"{run}-build-{expected}-{time.time_ns()}"
                job = {"request": req, "started_at": app.now_iso(), "runner_version": "dev (x)", "agent_checks": 0}
                result = app.make_result(job, self.table["build"][1](job))
                self.assertEqual(result["status"], "done", result.get("error"))
                if not os.environ.get("ODOO_CHECK_URL"):
                    expected = None                            # no sandbox to count
                self.assertEqual((result["details"]["agent_checks"], result["runner_version"]), (expected, "dev (x)"))


class TestFirst(Stages):
    """The build in two steps: the tests are proven to fail without the change, then the code is written."""
    REPO = "acme-co/acme-addons"
    # only the tests of this class, not the inherited ones
    for _name in [n for n in dir(Stages) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def build(self, run, version="20.0", ok=True, **inp):
        """One build. Returns (result, the agent calls it made: "tests" or "")."""
        n = len(calls())
        r = self.run_stage(request(run, "build", version=version, **inp))
        self.assertEqual(r["status"] == "done", ok, json.dumps(r.get("checks"), indent=1) + str(r.get("error")))
        return r, [c["step"] for c in calls()[n:]]

    def log_of(self, run):
        return self.remote_log(self.REPO, f"main..run/{run}").splitlines()

    def files_of(self, ref):
        bare = os.path.join(REMOTES, self.REPO + ".git")
        return sorted(sh("git", "--git-dir", bare, "show", "--format=", "--name-only", ref).split())

    def only_test_first_fails(self, r, *parts):
        self.assertEqual({k for k, c in r["checks"].items() if not c["ok"]}, {"test_first"}, json.dumps(r["checks"], indent=1))
        for part in parts:
            self.assertIn(part, r["checks"]["test_first"]["summary"])

    def workspace_file(self, run, *path):
        return os.path.join(TMP, "work", run, *path)

    def test_a_tests_are_committed_before_the_code(self):
        run = "R-20261224-0001"
        self.prepared(run)
        scenario()
        r, steps = self.build(run)
        self.assertEqual(steps, ["tests", ""])
        log = self.log_of(run)
        self.assertEqual(len(log), 2, log)
        self.assertIn("(build 1, Gate 2 passed)", log[0])
        self.assertIn("tests first (AC-1, AC-2), before the code", log[1])
        self.assertEqual(self.files_of(f"run/{run}~1"), [f"{MODULE}/__init__.py", f"{MODULE}/__manifest__.py",
                                                         f"{MODULE}/tests/__init__.py", f"{MODULE}/tests/test_credit_limit.py"])
        tests, code = (c["argv"] for c in calls()[-2:])
        writes = lambda a: sorted(t for t in a[a.index("--allowedTools"):a.index("--disallowedTools")] if t.startswith(("Edit", "Write")))  # noqa: E731
        self.assertEqual(writes(tests), sorted(f"{t}(./repo/{MODULE}/{p})" for t in ("Edit", "Write")
                                               for p in ("tests/**", "__init__.py", "__manifest__.py")))
        self.assertEqual(writes(code), ["Edit(./repo/**)", "Write(./repo/**)"])
        cap = lambda a: a[a.index("--max-budget-usd") + 1]                       # noqa: E731
        self.assertEqual((cap(tests), cap(code)), ("70", "69.25"), "both steps share one spending cap")
        self.assertEqual(tests[tests.index("--json-schema") + 1], code[code.index("--json-schema") + 1], "one format: the prompt cache is kept")
        self.assertRegex(tests[1], r"check\.py .*--before [0-9a-f]{40}(\n|$)")

    def test_b_a_criterion_without_a_test(self):
        """No code is written or paid for. The next build goes on from the tests, and needs no second proof of what is done."""
        run = "R-20261224-0002"
        self.prepared(run, criteria=("AC-1 under", "AC-2 over", "AC-3 a criterion nobody tested"))
        scenario()
        r, steps = self.build(run, ok=False)
        self.assertEqual(steps, ["tests", "tests"], "one correction, then a person decides; no call for the code")
        self.assertEqual(list(r["checks"]), ["test_first"])
        self.only_test_first_fails(r, "No code was written yet", "AC-3: no new or changed test names AC-3")
        self.assertFalse(r["error"]["retryable"])
        self.assertEqual(r["cost_usd"], 1.5)
        self.assertFalse(r.get("branch") or r.get("commit") or self.on_github(run)[0], "nothing on GitHub")
        self.assertIn("AC-3: no new or changed test", calls()[-1]["argv"][1], "the agent is told what is missing")
        self.assertTrue(os.path.exists(self.workspace_file(run, "repo", MODULE, "tests", "test_credit_limit.py")), "the work is kept")
        write(self.workspace_file(run, "report", "ts_approved.md"), "- AC-1 under\n- AC-2 over\n")
        r, steps = self.build(run, feedback=[{"gate": "gate2", "outcome": "Try again", "decided_by": "ana@example.com",
                                              "comment": "- test_first: AC-3"}])
        self.assertEqual(steps, ["tests", ""])

    def test_c_a_test_that_passes_already(self):
        with self.subTest("repaired after the correction"):
            run = "R-20261224-0003"
            self.prepared(run)
            scenario(tests="passes-first")
            r, steps = self.build(run)
            self.assertEqual(steps, ["tests", "tests", ""])
            self.assertEqual(r["cost_usd"], 3.75)
            self.assertIn("test_ac2_over_limit: it passes already, without the change", calls()[-2]["argv"][1])
        with self.subTest("explained"):
            run = "R-20261224-0004"
            self.prepared(run)
            scenario(tests="explain", build="keeps")
            r, steps = self.build(run)
            self.assertEqual(steps, ["tests", ""])
            reason = "Odoo refuses this today already."
            self.assertEqual(r["checks"]["test_first"]["summary"], f"AC-1: a test failed before the code was written; AC-2 explained: {reason}")
            r = self.run_stage(request(run, "review"))
            self.assertIn(f"- AC-2: {reason}", calls()[-1]["argv"][1], "the second agent judges the reason")
            self.assertIn(f"| AC-2 | `TestCreditLimit.test_ac2_over_limit` | **no failing test:** {reason} | no |",
                          GH.pulls[r["pull_request"]["number"]]["body"])

    def test_d_nothing_to_build_is_a_question(self):
        run = "R-20261224-0005"
        self.prepared(run)
        scenario(tests="nothing-new")
        r, steps = self.build(run, ok=False)
        self.assertEqual((r["status"], steps), ("needs_input", ["tests"]))
        self.assertIn("Is there still something to build?", r["questions"][0])
        self.assertFalse(self.on_github(run)[0])
        r, steps = self.build(run, ok=False, answers="Go on.")
        self.assertEqual(steps, ["tests", ""], "asked once")
        self.assertTrue(r["checks"]["test_first"]["ok"])
        self.assertEqual({k for k, c in r["checks"].items() if not c["ok"]}, {"coverage"}, "code was written that no test needs")

    def test_e_tests_that_cannot_load(self):
        run = "R-20261224-0006"
        self.prepared(run)
        scenario(tests="own-import")
        r, steps = self.build(run, ok=False)
        self.assertEqual(steps, ["tests", "tests"])
        self.only_test_first_fails(r, "could not be judged", "ModuleNotFoundError: No module named 'odoo.addons.x_credit_limit.models'")

    def test_f_only_tests_in_the_tests_step(self):
        """Judged with Git, as the stand-in does not care about the agent's permissions."""
        repo = "repo", MODULE
        with self.subTest("once: put back, then right"):
            run = "R-20261224-0007"
            self.prepared(run)
            scenario(tests="writes-code-first")
            r, steps = self.build(run)
            self.assertEqual(steps, ["tests", "tests", ""])
            told = calls()[-2]["argv"][1]
            for path in (".gitignore", "README.md", f"{MODULE}/models/res_partner.py", f"{MODULE}/hidden.tmp"):
                self.assertIn(path, told)
            self.assertEqual([f for f in r["files_changed"] if not f.startswith(MODULE)], [])
            self.assertFalse(os.path.exists(self.workspace_file(run, *repo, "hidden.tmp")))
            self.assertEqual(self.files_of(f"run/{run}~1"), [f"{MODULE}/__init__.py", f"{MODULE}/__manifest__.py",
                                                             f"{MODULE}/tests/__init__.py", f"{MODULE}/tests/test_credit_limit.py"])
        with self.subTest("twice: stopped"):
            run = "R-20261224-0008"
            self.prepared(run)
            scenario(tests="writes-code")
            r, steps = self.build(run, ok=False)
            self.assertEqual(steps, ["tests", "tests"])
            self.only_test_first_fails(r, "4 other file(s) changed and were put back")
            self.assertFalse(os.path.exists(self.workspace_file(run, *repo, "models")) and os.listdir(self.workspace_file(run, *repo, "models")))
            self.assertFalse(self.on_github(run)[0])

    def test_g_a_secret_in_the_tests(self):
        """Not even the first commit may hold one: it would stay in the history."""
        run = "R-20261224-0009"
        self.prepared(run)
        scenario(tests="secret-in-tests")
        r, _ = self.build(run, ok=False)
        self.only_test_first_fails(r, "tests/data.py line 1", "Nothing was pushed to GitHub")
        there, text = self.on_github(run)
        self.assertFalse(there or MADE_UP in text + json.dumps(r))

    def test_h_an_interruption_does_not_repeat_the_tests_step(self):
        with self.without_checks():
            with self.subTest("the agent is cut off while it writes the code"):
                run = "R-20261224-0010"
                self.prepared(run)
                scenario(build="crash", tests="done")
                r, steps = self.build(run, ok=False)
                self.assertEqual((steps, r["error"]["retryable"], r["cost_usd"]), (["tests", ""], True, 0.75))
                scenario()
                r, steps = self.build(run)
                self.assertEqual((steps, r["cost_usd"]), ([""], 2.25), "the code only, and only its cost")
                self.assertIn("--resume", calls()[-1]["argv"])
                self.assertEqual(len(self.log_of(run)), 2)
            with self.subTest("the tests could not be pushed"):
                run = "R-20261224-0011"
                self.addCleanup(lose_connection)
                self.prepared(run)
                lose_connection(*[("push", "before")] * 4)
                r, steps = self.build(run, ok=False)
                self.assertEqual((steps, self.on_github(run)[0]), (["tests"], False))
                r, steps = self.build(run)
                self.assertEqual(steps, [""])
                self.assertEqual(len(self.log_of(run)), 2)
            for name, at in (("before the push", ("push", "before")), ("after the push", ("push", "after"))):
                with self.subTest(f"the runner is stopped {name}"):
                    run = f"R-20261224-001{2 if at[1] == 'before' else 3}"
                    self.prepared(run)

                    class Stopped(BaseException):
                        pass

                    def stop(job, argv, *a, real=app.run_process, **k):
                        if "push" not in argv:
                            return real(job, argv, *a, **k)
                        if at[1] == "after":
                            real(job, argv, *a, **k)
                        raise Stopped
                    table = self.table
                    h = helpers()
                    h.run_process = staticmethod(stop)
                    try:
                        type(self).table = stages.make(h)
                        with self.assertRaises(Stopped):
                            self.run_stage(request(run, "build"))
                    finally:
                        type(self).table = table
                    self.assertEqual(self.on_github(run)[0], at[1] == "after")
                    r, steps = self.build(run)
                    self.assertEqual((steps, r["cost_usd"]), ([""], 2.25))
                    self.assertEqual(len(self.log_of(run)), 2, "the tests commit and the code")
            with self.subTest("the tests commit is lost: the proof does not count"):
                run = "R-20261224-0014"
                self.prepared(run)
                lose_connection(*[("push", "before")] * 4)
                self.build(run, ok=False)
                lose_connection()
                shutil.rmtree(self.workspace_file(run, "repo"))
                r, steps = self.build(run)
                self.assertEqual(steps, ["tests", ""])

    def test_i_change_requests(self):
        """Each one needs a test of its own, which fails on the code as it is when the request is made."""
        run = "R-20261224-0020"
        self.prepared(run)
        scenario()
        self.build(run)
        one = {"gate": "gate3", "outcome": "Changes requested", "decided_by": "dev", "comment": "Say why."}
        two = {"gate": "gate4", "outcome": "UAT failed", "decided_by": "ana@example.com", "comment": "Still unclear."}
        r, steps = self.build(run, feedback=[one])
        self.assertEqual(steps, ["tests", ""])
        self.assertIn("## Change request CR-1 (gate3, Changes requested, by dev)", calls()[-2]["argv"][1])
        self.assertEqual(r["checks"]["test_first"]["summary"], "AC-1, AC-2, CR-1: a test failed before the code was written")
        self.assertIn("tests first (CR-1)", self.log_of(run)[1])
        _, steps = self.build(run, feedback=[one])
        self.assertEqual(steps, [""], "proven once")
        scenario(tests="no-cr")
        r, steps = self.build(run, ok=False, feedback=[one, two])
        self.assertEqual(steps, ["tests", "tests"])
        self.only_test_first_fails(r, "CR-2: no new or changed test names CR-2")
        scenario(tests="explain-cr", build="ignores-cr")          # the code for CR-1 is gone, its test is not
        r, steps = self.build(run, ok=False, feedback=[one, two])
        self.assertEqual({k for k, c in r["checks"].items() if not c["ok"]}, {"tests", *REGRESSION}, r["checks"])
        self.assertIn("CR-2 explained: Only a comment in the code changes.", r["checks"]["test_first"]["summary"])

    def test_j_tests_that_change_after_the_proof(self):
        run = "R-20261224-0021"
        self.prepared(run)
        with self.subTest("made to pass whatever the code does: every other check is fine with that"):
            scenario(build="weakens")
            r, steps = self.build(run, ok=False)
            self.only_test_first_fails(r, "not proven for the tests as they are now", "test_ac2_over_limit: it passes already")
        with self.subTest("skipped"):
            scenario(build="drops")
            r, _ = self.build(run, ok=False)
            self.assertIn("test_ac2_over_limit: it was skipped", r["checks"]["test_first"]["summary"])
        with self.subTest("changed, and it still needs the code"):
            scenario(build="improves")
            r, steps = self.build(run)
            self.assertEqual(steps, [""], "the proof of the first commit stays")
            r = self.run_stage(request(run, "review"))
            body = GH.pulls[r["pull_request"]["number"]]["body"]
            self.assertIn("yes, and proved again: `TestCreditLimit.test_ac2_over_limit` |", body)
            self.assertRegex(body, r"\| AC-1 \| .* \| no \|\n")

    def test_k_runs_from_before_and_lost_proofs(self):
        """"Not recorded" needs the runner's own record of a passed build without the check. All else is a missing proof."""
        def job_file(run, **result):
            write(os.path.join(TMP, "jobs", f"{run}-build-1.json"), json.dumps({
                "state": "delivered", "request": {**request(run, "build", feedback=result.pop("feedback", [])),
                                                  **({"simulate": "done"} if result.pop("simulated", 0) else {})},
                "result": {"status": "done", "checks": {"tests": {"ok": True, "summary": "x"}}, **result}}))

        def built(run):
            """Built and pushed, without a trace of the proof in run.json."""
            self.prepared(run)
            scenario()
            self.build(run)
            path = self.workspace_file(run, "run.json")
            with open(path) as f:
                state = json.load(f)
            del state["test_first"]
            write(path, json.dumps(state))
        good = {"ok": True, "summary": "x"}
        with self.without_checks():
            with self.subTest("built and passed before"):
                run = "R-20261224-0030"
                built(run)
                job_file(run)
                r = self.run_stage(request(run, "review"))
                self.assertEqual(r["checks"]["test_first"]["ok"], True)
                self.assertIn("not recorded", r["checks"]["test_first"]["summary"])
                os.remove(os.path.join(TMP, "jobs", f"{run}-build-1.json"))         # cleaned up after 30 days
                scenario()
                r, steps = self.build(run, feedback=[{"gate": "gate4", "outcome": "UAT failed", "comment": "x"}])
                self.assertEqual(steps, ["tests", ""], "its change requests do need a proof")
                self.assertIn("Write tests for CR-1", calls()[-2]["argv"][1])
                self.assertEqual(r["checks"]["test_first"]["summary"], "CR-1: a test failed before the code was written; the acceptance "
                                 "criteria: not recorded (this run was built before the check existed)")
            with self.subTest("a change request that was built before, too"):
                run, one = "R-20261224-0036", {"gate": "gate3", "outcome": "Changes requested", "comment": "x"}
                built(run)
                job_file(run, feedback=[one])
                scenario()
                _, steps = self.build(run, feedback=[one])
                self.assertEqual(steps, [""], "nothing to prove again")
                _, steps = self.build(run, feedback=[one, {**one, "gate": "gate4", "outcome": "UAT failed"}])
                self.assertEqual(steps, ["tests", ""])
                self.assertIn("Write tests for CR-2: ", calls()[-2]["argv"][1])
            for name, result in {"no record at all": None, "it had not passed": {"status": "failed"},
                                 "a new run, with the check": {"checks": {"tests": good, "test_first": good}},
                                 "only a simulation": {"simulated": True}}.items():
                with self.subTest(name):
                    run = f"R-20261224-003{['no record at all', 'it had not passed', 'a new run, with the check', 'only a simulation'].index(name) + 1}"
                    built(run)
                    if result is not None:
                        job_file(run, **result)
                    r = self.run_stage(request(run, "review"))
                    self.assertEqual(r["checks"]["test_first"]["ok"], False)
                    self.assertIn("no proof", r["checks"]["test_first"]["summary"])
                    _, steps = self.build(run)
                    self.assertEqual(steps, ["tests", ""], "the next build proves it")

    def test_l_tests_of_an_earlier_run_do_not_count(self):
        """A second run extends a module that has tests named AC-1 and AC-2 of the first one."""
        repo = "acme-co/second-addons"
        manifest = repr({"name": "Limit", "version": "20.0.1.0.0", "license": "LGPL-3", "depends": ["base"]})
        make_remote(repo, {f"{MODULE}/__init__.py": "from . import models\n", f"{MODULE}/__manifest__.py": manifest,
                           f"{MODULE}/models/__init__.py": "", f"{MODULE}/tests/__init__.py": "from . import test_credit_limit\n",
                           f"{MODULE}/tests/test_credit_limit.py": (
                               "from odoo.tests import TransactionCase\n\n\nclass TestCreditLimit(TransactionCase):\n"
                               "    def test_ac1_other(self):\n        self.assertTrue(self.env.user)\n\n"
                               "    def test_ac2_other(self):\n        self.assertTrue(self.env.user)\n")})
        self.addCleanup(GH.installed.discard, repo)
        GH.installed.add(repo)
        ws = self.prepared("R-20261224-0040")
        sh("git", "clone", "-q", os.path.join(REMOTES, repo + ".git"), os.path.join(ws, "repo"))
        self.assertTrue(self.judged(ws, "ac_tests")["ok"], "the check that was there before is satisfied with the old tests")
        r = self.judged(ws, "test_first", "--before", sh("git", "rev-parse", "HEAD", cwd=os.path.join(ws, "repo")))
        self.assertFalse(r["ok"])
        self.assertIn("AC-1: no new or changed test names AC-1 in its name or docstring (TestCreditLimit.test_ac1_other was there before)",
                      r["summary"])

    def judged(self, ws, name, *more):
        write(os.path.join(ws, "ts.md"), "- AC-1 a\n- AC-2 b\n")
        env = {**app.base_env(), "ODOO_CHECK_URL": os.environ["ODOO_CHECK_URL"], "ODOO_SERIES": "20.0"}
        p = subprocess.run([sys.executable, stages.CHECK_SCRIPT, "--repo", "repo", "--module", MODULE, "--ts", "ts.md", "--base",
                            "origin/main", "--report", "gate2.log", *more], cwd=ws, env=env, capture_output=True, text=True)
        self.assertTrue(p.stdout.strip(), p.stderr)
        return json.loads(p.stdout.strip().splitlines()[-1])["checks"][name]


@unittest.skipUnless(os.environ.get("ODOO_CHECK_URL"), "no Gate 2 sandbox (ODOO_CHECK_URL)")
class StopRun(Stages):
    """A run stopped in n8n while a real stage is at work: no step after the stop, above all no push and no pull request."""
    REPO = "acme-co/acme-addons"
    for _name in [n for n in dir(Stages) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def setUp(self):
        self.addCleanup(app.STOPPED.clear)
        self.addCleanup(app.JOBS.clear)
        self.addCleanup(setattr, GH, "on_call", None)

    def stopped_stage(self, run, stage):
        """Runs a stage that must be ended by the stop. Returns its result, as app.run_job makes it."""
        job = {"request": request(run, stage), "state": "running", "accepted_at": app.now_iso(), "started_at": app.now_iso()}
        app.JOBS[job["request"]["request_id"]] = job
        try:
            with self.assertRaises(app.StageStopped):
                self.table[stage][1](job)
        finally:
            job["state"] = "stopped"
        return app.make_result(job, app.stopped_result(job))

    def stop_after(self, run, *command):
        """Stops the run as soon as this command of a stage has ended: between two steps, with no process to kill."""
        real = app.run_process

        def run_process(job, argv, *a, **k):
            out = real(job, argv, *a, **k)
            if all(any(c == x or x.endswith(c) for x in argv) for c in command):
                app.save_stop(run)
            return out
        patch = mock.patch.object(type(self).table_helpers, "run_process", staticmethod(run_process))
        patch.start()
        self.addCleanup(patch.stop)

    @classmethod
    def setUpClass(cls):
        cls.table_helpers = helpers()
        cls.table = stages.make(cls.table_helpers)

    def branch_on_github(self, run):
        return sh("git", "--git-dir", os.path.join(REMOTES, self.REPO + ".git"), "for-each-ref", f"refs/heads/run/{run}")

    def test_a_between_the_checks_and_the_push(self):
        """The tests step has passed its check and is committed; the run is stopped before the push."""
        run = "R-20261224-0101"
        self.prepared(run)
        scenario()
        with self.without_checks():
            self.stop_after(run, "commit")
            r = self.stopped_stage(run, "build")
        self.assertEqual(self.branch_on_github(run), "", "the branch was pushed after the stop")
        self.assertEqual((r["error"]["code"], r.get("branch"), r["details"]["push_unsure"]), ("stopped", None, False))
        self.assertGreater(r["cost_usd"], 0, "what Claude had cost by then is kept")
        self.assertTrue(r["details"]["cost_complete"])

    def test_b_between_the_push_and_the_pull_request(self):
        """The reviewer's fixes are pushed; GitHub is asked for an open pull request, then the run is stopped."""
        run = "R-20261224-0102"
        self.prepared(run)
        scenario()
        with self.without_checks():
            self.assertEqual(self.run_stage(request(run, "build"))["status"], "done")
            GH.on_call = lambda method, path: app.save_stop(run) if "state=open" in path else None
            before = len(GH.pulls)
            r = self.stopped_stage(run, "review")
        self.assertEqual(len(GH.pulls), before, "a pull request was opened after the stop")
        self.assertEqual((r["branch"], r.get("pull_request"), r["details"]["push_unsure"]), (f"run/{run}", None, False))
        self.assertIn(r["commit"], self.branch_on_github(run), "the branch that is on GitHub is named")

    def test_c_an_open_pull_request_is_not_changed(self):
        run = "R-20261224-0103"
        self.prepared(run)
        scenario()
        with self.without_checks():
            self.run_stage(request(run, "build"))
            number = self.run_stage(request(run, "review"))["pull_request"]["number"]
            GH.on_call = lambda method, path: app.save_stop(run) if "state=open" in path else None
            seen = len(GH.calls)
            self.stopped_stage(run, "review")
        self.assertEqual([c[0] for c in GH.calls[seen:] if c[0] != "GET"], [])
        self.assertEqual(GH.pulls[number]["state"], "open", "it stays as it is")

    def test_d_while_claude_works(self):
        """Claude Code is ended; the cost of its call is unknown, and the result says so."""
        run = "R-20261224-0104"
        self.prepared(run)
        scenario(tests="hang")
        mark = os.path.join(TMP, "work", run, "agent-started")

        def stop():
            while not os.path.exists(mark):
                time.sleep(0.1)
            app.stop_run(run)
        thread = threading.Thread(target=stop, daemon=True)
        thread.start()
        t0 = time.time()
        r = self.stopped_stage(run, "build")
        thread.join(20)
        self.assertLess(time.time() - t0, 60)
        self.assertEqual((r["cost_usd"], r["details"]["cost_complete"], self.branch_on_github(run)), (None, False, ""))

    def test_e_the_lessons_are_not_pushed(self):
        run = "R-20261224-0105"
        self.stop_after(run, "add")
        job = {"request": request(run, "remember", entries=[{"id": "M1", "statement": "Never pushed 0105.", "level": "client"}]),
               "started_at": app.now_iso()}
        os.makedirs(os.path.join(TMP, "work", run), exist_ok=True)
        with self.assertRaises(app.StageStopped):
            self.table["remember"][1](job)
        self.assertNotIn(run, sh("git", "--git-dir", os.path.join(REMOTES, "our-co/memory-acme.git"), "log", "--format=%s", "main"))


class TokenEnds(TestFirst):
    """GitHub's tokens live for an hour, and one that was asked for earlier is used again. However long Claude works, every push and
    every call to GitHub has a token that is still valid (on 2026-12-28 a finished build was lost: its token was 47 minutes old at the start)."""
    for _name in [n for n in dir(TestFirst) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    @classmethod
    def setUpClass(cls):
        cls.table_helpers = helpers()
        cls.table = stages.make(cls.table_helpers)

    def setUp(self):
        self.addCleanup(setattr, GH, "on_token", None)
        GH.kept.clear()

    def after(self, *does):
        """does: (word, what to do) pairs. Done each time a command of a stage with this word has ended."""
        real = app.run_process

        def run_process(job, argv, *a, **k):
            out = real(job, argv, *a, **k)
            for word, do in does:
                if any(x == word or x.endswith("/" + word) for x in argv):
                    do()
            return out
        patch = mock.patch.object(self.table_helpers, "run_process", staticmethod(run_process))
        patch.start()
        self.addCleanup(patch.stop)

    def issued_for(self, repo, since):
        return len([t for t in GH.issued[since:] if t["repo"] == repo])

    def test_a_an_old_token_at_the_start(self):
        """As it happened: the token was 47 minutes old when the build began, and Claude worked for 15 minutes in each step."""
        run, since = "R-20261228-0001", len(GH.issued)
        self.prepared(run)
        scenario()
        GH.installation_token(7, ["acme-addons"], {"contents": "write", "pull_requests": "read"})        # an earlier run's build
        GH.minutes_pass(47)
        self.after(("claude", lambda: GH.minutes_pass(15)))
        with self.without_checks():
            r, steps = self.build(run)
        self.assertEqual((steps, r["error"] if "error" in r else None), (["tests", ""], None))
        self.assertEqual(len(self.log_of(run)), 2, "the tests and the code are on GitHub")
        self.assertEqual(self.issued_for("acme-addons", since), 2, "one new token, when it was needed: not one for each call")

    def test_b_steps_longer_than_a_tokens_life(self):
        run, since = "R-20261228-0002", len(GH.issued)
        self.prepared(run)
        scenario()
        self.after(("claude", lambda: GH.minutes_pass(70)))
        with self.without_checks():
            self.build(run)
            self.assertEqual((len(self.log_of(run)), self.issued_for("acme-addons", since)), (2, 3))
            r = self.run_stage(request(run, "review"))
        self.assertEqual(r["status"], "done", r.get("error"))
        self.assertEqual(len(self.log_of(run)), 3, "the reviewer's fixes are on GitHub")

    def test_c_between_the_push_and_the_pull_request(self):
        """The review pushes its fixes, then opens the pull request; a second review updates it."""
        run = "R-20261228-0003"
        self.prepared(run)
        scenario()
        with self.without_checks():
            self.build(run)
            self.after(("push", lambda: GH.minutes_pass(70)), ("claude", lambda: GH.minutes_pass(70)))
            before = len(GH.pulls)
            first, again = (self.run_stage(request(run, "review")) for _ in range(2))
        self.assertEqual((first["status"], again["status"]), ("done", "done"), first.get("error") or again.get("error"))
        self.assertEqual((len(GH.pulls), first["pull_request"]), (before + 1, again["pull_request"]))

    def test_d_the_lessons(self):
        run = "R-20261228-0004"
        os.makedirs(os.path.join(TMP, "work", run), exist_ok=True)
        self.after(("commit", lambda: GH.minutes_pass(70)))
        r = self.run_stage(request(run, "remember", entries=[{"id": "M1", "statement": "Kept after an hour.", "level": "client"}]))
        self.assertEqual(r["status"], "done", r.get("error"))
        self.assertIn("Kept after an hour.", sh("git", "--git-dir", os.path.join(REMOTES, "our-co/memory-acme.git"), "show", "main:client/lessons.md"))

    def test_e_between_two_tries(self):
        """The connection is lost, and the token expires before the next try."""
        run = "R-20261228-0005"
        self.addCleanup(lose_connection)
        self.prepared(run)
        scenario()
        patch = mock.patch.object(self.table_helpers, "pause", staticmethod(lambda job, seconds: GH.minutes_pass(70)))
        patch.start()
        self.addCleanup(patch.stop)
        lose_connection(("push", "before"), ("push", "before"))
        with self.without_checks():
            self.build(run)
        self.assertEqual(len(self.log_of(run)), 2)

    def test_f_no_new_token_can_be_had(self):
        """GitHub is away when the new token is needed: the stage can be tried again, and nothing Claude wrote is lost or paid twice."""
        run = "R-20261228-0006"
        self.prepared(run)
        scenario()

        def away():
            raise app.GitHubError("GitHub could not be reached: timed out (tried 4 times)")
        self.after(("claude", lambda: setattr(GH, "on_token", away)))
        with self.without_checks():
            r, steps = self.build(run, ok=False)
            self.assertEqual((steps, r["error"]["retryable"], r["cost_usd"]), (["tests"], True, 0.75))
            self.assertIn("GitHub could not be used: GitHub could not be reached", r["summary"])
            GH.on_token = None
            self.after(("claude", lambda: None))
            r, steps = self.build(run)
        self.assertEqual((steps, len(self.log_of(run))), ([""], 2), "the tests of the first try are used")

    def test_g_stopped_while_a_new_token_is_asked_for(self):
        """Nothing was pushed, so the record must not say that it is unsure."""
        run = "R-20261228-0007"
        self.addCleanup(app.STOPPED.clear)
        self.prepared(run)
        scenario()
        self.after(("commit", lambda: setattr(GH, "on_token", lambda: app.save_stop(run))))
        job = {"request": request(run, "build"), "state": "running", "accepted_at": app.now_iso(), "started_at": app.now_iso()}
        with self.without_checks(), self.assertRaises(app.StageStopped):
            self.table["build"][1](job)
        self.assertFalse((job.get("reached") or {}).get("push_unsure"))
        self.assertEqual(sh("git", "--git-dir", os.path.join(REMOTES, self.REPO + ".git"), "for-each-ref", f"refs/heads/run/{run}"), "")

    def test_h_every_token_of_the_stage_is_a_secret(self):
        """The scan before a push knows the token of now and the ones before it."""
        run, since, known = "R-20261228-0008", len(GH.issued), []
        self.prepared(run)
        scenario()
        self.after(("claude", lambda: GH.minutes_pass(70)))
        clean = stages.secret_scan.clean_texts
        with self.without_checks(), mock.patch.object(stages.secret_scan, "clean_texts", lambda texts, values: known.append(list(values)) or clean(texts, values)):
            self.build(run)
        used = [t["token"] for t in GH.issued[since:] if t["repo"] == "acme-addons"]
        self.assertEqual(len(used), 3)
        self.assertLessEqual(set(used[:2]), set(known[-1]))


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

    @contextlib.contextmanager
    def ended_after(self, *runs):
        """A failed test must not leave its slow checks running until their time limit."""
        try:
            yield
        finally:
            for run in runs:
                app.stop_run(run)

    def test_a_check_nobody_waits_for_is_ended(self):
        """The Gate 2 check of a stopped run: ended with everything it started, its database dropped, the sandbox clean, and the
        next run's check does not wait for it. Checks of other runs, waiting or running, are left alone."""
        import psycopg2
        slow = """
            import subprocess, time
            from odoo.tests import TransactionCase

            class TestIt(TransactionCase):
                def test_ac1_slow(self):
                    open('/tmp/left_behind', 'w').close()
                    subprocess.Popen(['sleep', '988'], start_new_session=True)
                    time.sleep(900)
            """
        quick = """
            import glob, os
            from odoo.tests import TransactionCase

            class TestIt(TransactionCase):
                def test_ac1_clean(self):
                    found = [p for p in ['/tmp/left_behind'] if os.path.exists(p)]
                    for path in glob.glob('/proc/[0-9]*/cmdline'):
                        try:
                            with open(path, 'rb') as f:
                                text = f.read()
                        except OSError:
                            continue
                        if text.startswith(b'sleep') and b'988' in text:
                            found.append(text)
                    self.assertEqual(found, [])
            """

        def databases(name):
            conn = psycopg2.connect(dbname="postgres", host=os.environ["ODOO_TEST_DB_HOST"], user=os.environ["ODOO_TEST_DB_USER"],
                                    password=app.db_password())
            with conn.cursor() as cur:
                cur.execute("SELECT datname FROM pg_database WHERE starts_with(datname, %s)", (f"ca_{name}_",))
                return [n for n, in cur.fetchall()]

        def stage(run, name, series, text):
            """A check as a stage makes it: a process of the run, which POST /runs/<run>/stop ends."""
            ws = tempfile.mkdtemp(dir=TMP)
            for rel, body in {"__init__.py": "", "tests/__init__.py": "from . import test_it\n", "tests/test_it.py": textwrap.dedent(text),
                              "__manifest__.py": repr({"name": name, "version": series + ".1.0.0", "license": "LGPL-3",
                                                       "depends": ["base"]})}.items():
                write(os.path.join(ws, "repo", name, rel), body)
            write(os.path.join(ws, "ts.md"), "- AC-1 it works\n")
            sh("git", "init", "-q", "-b", "main", os.path.join(ws, "repo"))
            sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "s", cwd=os.path.join(ws, "repo"))
            job = {"request": {"request_id": f"{run}-build-1", "run_id": run, "stage": "build"}, "state": "running", "accepted_at": app.now_iso()}
            app.JOBS[f"{run}-build-1"] = job
            env = {**app.base_env(), "ODOO_CHECK_URL": os.environ[self.SANDBOXES[series]], "ODOO_SERIES": series}
            try:
                _, out, err = app.run_process(job, [sys.executable, stages.CHECK_SCRIPT, "--repo", "repo", "--module", name, "--ts", "ts.md",
                                                    "--base", "main", "--report", "gate2.log"], env, 900, cwd=ws)
                return json.loads(out.strip().splitlines()[-1])["checks"]
            except app.StageStopped:
                return "stopped"
            finally:
                job["state"] = "stopped"

        def one(series):
            n = series[:2]
            before = databases(f"x_slow{n}") + databases(f"x_wait{n}")      # of an earlier test run that was killed
            new = lambda name: [d for d in databases(f"{name}{n}") if d not in before]
            stopped, waiting, other = (f"R-20261224-{n}{i}" for i in (1, 2, 3))
            with concurrent.futures.ThreadPoolExecutor(3) as pool, self.ended_after(stopped, waiting):
                running = pool.submit(stage, stopped, f"x_slow{n}", series, slow)
                end = time.time() + 300
                while not new("x_slow"):
                    self.assertLess(time.time(), end, "the slow check never started")
                    time.sleep(1)
                time.sleep(20)                                       # Odoo is installing, or in the slow test
                queued = pool.submit(stage, waiting, f"x_wait{n}", series, slow)
                time.sleep(2)
                last = pool.submit(stage, other, f"x_other{n}", series, quick)
                time.sleep(2)
                self.assertFalse(last.done())
                app.stop_run(waiting)                                # a check that waits for its turn
                self.assertEqual(queued.result(30), "stopped")
                self.assertFalse(running.done(), "the check of another run was ended")
                app.stop_run(stopped)
                self.assertEqual(running.result(30), "stopped")
                t0 = time.time()
                checks = last.result(400)                            # the next run's check: as if it had come first
                self.assertTrue(checks["tests"]["ok"], checks["tests"])
                self.assertEqual((new("x_slow"), new("x_wait")), ([], []), "a database was left behind")
                return time.time() - t0
        try:
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                for series, seconds in zip(self.SANDBOXES, pool.map(one, self.SANDBOXES)):
                    self.assertLess(seconds, 300, f"the next check on {series} waited")
        finally:
            app.STOPPED.clear()
            app.JOBS.clear()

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

    WHY = """
        import unittest
        from odoo.tests import Form, TransactionCase

        class TestWhy(TransactionCase):
            def helper(self, one):
                return one
            def test_ac1_model(self):
                self.assertTrue(self.env['x.not.there'].create({}))
            def test_ac2_field(self):
                self.assertTrue(self.env['res.partner'].create({'name': 'A', 'x_not_there': 1}))
            def test_ac3_method(self):
                self.assertTrue(self.env['res.partner'].x_not_there())
            def test_ac4_record(self):
                self.assertTrue(self.env.ref('x_probe.not_there'))
            def test_ac5_view(self):
                with Form(self.env['res.partner']) as form:
                    form.x_not_there = 1
                self.assertTrue(form)
            def test_ac6_value(self):
                self.assertEqual(self.env.user.name, 'somebody else')
            def test_ac7_subtest(self):
                for value in (1, 2):
                    with self.subTest(value=value):
                        self.assertEqual(value, 1)
            def test_ac8_search(self):
                self.assertFalse(self.env['res.partner'].search([('x_not_there', '=', 1)]))
            def test_ac9_values(self):
                self.assertTrue(self.env['res.partner'].read_group([], ['x_not_there'], ['x_not_there']))
            def test_ac20_typing_error(self):
                self.assertTrue(self.asertTrue(False))
            def test_ac21_none(self):
                self.assertTrue(None.name)
            def test_ac22_helper(self):
                self.assertTrue(self.helper(1, 2))
            def test_ac23_checks_nothing(self):
                self.env['x.not.there'].create({})
            @unittest.skip('later')
            def test_ac24_skipped(self):
                self.fail()
            def test_ac25_passes(self):
                self.assertTrue(self.env.user)
            def test_ac26_index(self):
                self.assertTrue([][0])

        class TestShared(TransactionCase):
            @classmethod
            def setUpClass(cls):
                super().setUpClass()
                cls.record = cls.env['x.not.there'].create({})
            def test_ac10_shared(self):
                self.assertTrue(self.record)

        class TestInherits(TestShared):
            def test_ac11_inherits(self):
                self.assertTrue(self.record)
        """

    def before(self, series, tests, criteria, init="from . import test_it\n"):
        ws = tempfile.mkdtemp(dir=TMP)
        for rel, text in {"README.md": "x\n"}.items():
            write(os.path.join(ws, "repo", rel), text)
        repo = os.path.join(ws, "repo")
        sh("git", "init", "-q", "-b", "main", repo)
        sh("git", "add", "-A", cwd=repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "s", cwd=repo)
        for rel, text in {"__init__.py": "from . import models\n", "models.py": "raise Exception('the change is never installed here')\n",
                          "tests/__init__.py": init, "tests/test_it.py": textwrap.dedent(tests),
                          "__manifest__.py": repr({"name": "P", "version": series + ".1.0.0", "license": "LGPL-3", "depends": ["base"],
                                                   "data": ["not_written_yet.xml"]})}.items():
            write(os.path.join(repo, "x_probe", rel), text)
        write(os.path.join(ws, "ts.md"), "".join(f"- AC-{n} x\n" for n in criteria))
        env = {**app.base_env(), "ODOO_CHECK_URL": os.environ[self.SANDBOXES[series]], "ODOO_SERIES": series}
        p = subprocess.run([sys.executable, stages.CHECK_SCRIPT, "--repo", "repo", "--module", "x_probe", "--ts", "ts.md", "--base", "main",
                            "--report", "gate2.log", "--before", sh("git", "rev-parse", "HEAD", cwd=repo)], cwd=ws, env=env,
                           capture_output=True, text=True)
        self.assertTrue(p.stdout.strip(), p.stderr)
        return json.loads(p.stdout.strip().splitlines()[-1])

    def test_why_a_test_fails(self):
        """On both Odoo versions, with the errors real Odoo gives: which ones prove that the change is missing."""
        right, wrong = [*range(1, 12)], {20: "another reason", 21: "another reason", 22: "helper of the tests is called wrongly", 23: "checks nothing",
                                         24: "skipped", 25: "passes already", 26: "another reason", 27: "no new or changed test"}
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            for series, out in zip(self.SANDBOXES, pool.map(lambda s: self.before(s, self.WHY, [*right, *wrong]), self.SANDBOXES)):
                self.assertEqual(out["problem"], "", series)
                for n in right:
                    with self.subTest(series, criterion=n):
                        self.assertTrue(out["criteria"][f"AC-{n}"]["ok"], out["criteria"][f"AC-{n}"])
                for n, why in wrong.items():
                    with self.subTest(series, criterion=n):
                        self.assertFalse(out["criteria"][f"AC-{n}"]["ok"])
                        self.assertIn(why, out["criteria"][f"AC-{n}"]["problem"])

    def test_tests_that_cannot_be_judged(self):
        """On both Odoo versions: a broken file, an import that fails and an unknown name stop everything, whatever Odoo says."""
        head = "from odoo.tests import TransactionCase\n"
        body = "\n\nclass TestIt(TransactionCase):\n    def test_ac1_x(self):\n        self.assertTrue(self.env['x.no'])\n"
        cases = {"syntax": (head + "class TestIt(:\n", "tests/test_it.py line 2"),
                 "import": (head + "from odoo.addons.x_probe import models" + body, "x_probe"),
                 "name": (head + body + "        unknown_thing()\n", "Undefined name `unknown_thing`")}

        def every(series):
            return {name: self.before(series, text, [1]) for name, (text, _) in cases.items()}
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            for series, found in zip(self.SANDBOXES, pool.map(every, self.SANDBOXES)):
                for name, (_, message) in cases.items():
                    with self.subTest(series, case=name):
                        self.assertFalse(found[name]["ok"])
                        self.assertIn(message, found[name]["problem"])

    def test_a_class_that_cannot_start_fails(self):
        """On both Odoo versions: none of its tests run, and Odoo logs that under another name than theirs."""
        tests = ("from odoo.tests import TransactionCase\n\n\nclass TestIt(TransactionCase):\n    def test_ac1_x(self):\n"
                 "        self.assertTrue(self.env.user)\n\n\nclass TestOther(TransactionCase):\n    @classmethod\n"
                 "    def setUpClass(cls):\n        super().setUpClass()\n        cls.env['x.not.there'].create({})\n\n"
                 "    def test_other(self):\n        self.fail()\n")
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            for series, (checks, _) in zip(self.SANDBOXES, pool.map(lambda s: self.check(tests, series=s), self.SANDBOXES)):
                with self.subTest(series):
                    self.assertFalse(checks["tests"]["ok"], checks["tests"])
                    self.assertIn("TestOther", checks["tests"]["summary"])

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
