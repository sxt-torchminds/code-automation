"""
The real stages: analyse, build, review, retro (Claude Code, headless) and remember (no agent).

Each stage is one call with the run contract (contract/request.schema.json in, result.schema.json out). The work of a
run lives in its workspace, so a gate can pause the run for days and the next stage goes on from there:

  /work/<run_id>/spec/        the specification documents (saved by the runner at analyse), plus a .md copy of each
                              Word file and its pictures (<document>.images/)
  /work/<run_id>/repo/        the client's code repository; the run branch run/<run_id> from build on
  /work/<run_id>/memory/      the client's memory repository, read-only to the agent
  /work/<run_id>/report/      technical spec drafts (ts_draft_v<n>.md), the approved spec (ts_approved.md), the
                              as-built spec, Gate 2 logs
  /work/<run_id>/rules/       the conventions for this run (adapters/odoo/rules/ and the category's guide.md), copied
                              by the runner before every stage
  /work/<run_id>/CLAUDE.md    the run's facts and rules for the agent, written by the runner before every stage
  /work/<run_id>/oca.json     the client's OCA repositories for the Gate 2 checks, written before every stage
  /work/<run_id>/system-map.json  which map of the client's system the agent may look things up in; only for a client that has one
  /work/<run_id>/run.json     what the runner keeps between stages: the module name, the agent sessions and the test-first proof

OCA (refs_sync.py): the shared, read-only OCA library is /refs/oca-<series>/<repo>/. The agent may read only the
repositories the client runs in production (client_profile.oca_repos), and only those may be dependencies (Gate 2
checks it). Each is fixed at one commit, the client's: every stage of a run reads and installs the library's copy of that
commit (pinned/<repo>/<commit>/). A repository the request names without a commit (a client of before commits were fixed) is
fixed at the run's first stage, at the commit the library has then (run.json, oca_pins). A missing copy is fetched before
the stage starts; another commit is never taken instead. A useful module from another OCA repository is proposed
at analyse (oca_proposals), checked by the runner, and decided by the approver at Gate 1.

Who does what:
  - The agent (Claude Code) reads, writes code inside the repo and runs the Gate 2 checks. It holds no GitHub token
    and may run only the tools listed in TOOLS: no other shell commands, no network but the Claude API (egress
    proxy).
  - The agent's Git commands go through runner/git_guard.py (it is the "git" of this image): no option that writes a file
    or reads one outside the repository. The runner also never trusts the clone's own Git settings: it writes them anew
    before it uses the clone (clean_git_settings), because a setting can name a program to run.
  - Everything the runner sends to GitHub passes the secret scan first (secret_scan.py): the files of the commit, the
    pull request's text, the lessons. A secret in the code stops the push; in a text it is taken out.
  - The runner clones, commits, pushes and opens the pull request with a GitHub App installation token that is
    limited to the client's repositories and expires within an hour. A stage can take longer, so it asks for a valid one
    right before each use (Token). The token reaches git through the environment (credential helper), never a URL or a file.
  - Gate 2 is judged by the runner's own run of the checks after the agent has finished (adapters/odoo/check.py), in a
    sandbox that gets a copy of the module and the spec and has no access to this workspace (runner/check_server.py).

The build is two steps in one agent session (tests_step, then the code):
  1. The agent may only write the module's tests/, __manifest__.py and __init__.py. The runner checks with Git that nothing else
     changed, runs the tests on the code without the change (check.py --before), and commits and pushes them when each criterion
     has a test that fails there for the right reason. The proof is kept in run.json before the push, so a build that is
     interrupted afterwards goes on with step 2.
  2. The agent writes the code. The Gate 2 check "test_first" (judge_proof) needs the proof of every acceptance criterion and of
     every change request of Gate 3 and 4 (CR-1, CR-2 ...). A proven test that changed later is proved again.
  A run whose build had passed before this proof existed says "not recorded" (built_before); any other run without a proof fails.

Instructions: playbooks/<category>/system.md and stages/<stage>.md when the playbook has them, otherwise the
built-in prompts in runner/prompts/. Conventions: adapters/odoo/rules/ and playbooks/<category>/guide.md.
Model and effort per stage: STAGE_DEFAULTS (Opus, high effort, for analyse, build and review; Sonnet, medium, for the retro), overridable with STAGE_MODEL_* / STAGE_EFFORT_*. Each stage's spend is capped by Claude Code (--max-budget-usd, STAGE_BUDGET_USD);
n8n caps the whole run (max_run_cost_usd).
"""
import contextlib
import glob
import hashlib
import json
import keyword
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import zipfile
import zlib
from datetime import datetime

import agent_checks
import deployment
import checklist
import glossary
import refs_sync
import secret_scan
import traceability

GIT_BASE_URL = os.environ.get("GIT_BASE_URL", "https://github.com").rstrip("/")   # tests point this at local repos
# Model and effort of each stage. Thinking and checking (analyse, review) and writing the code (build) get the
# strongest model; the retro only summarises. STAGE_MODEL_<STAGE> / STAGE_EFFORT_<STAGE> override one stage;
# CLAUDE_MODEL, when set, replaces the default model of every stage that has no STAGE_MODEL_ of its own.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
STAGE_DEFAULTS = {"analyse": ("claude-opus-5-5", "high"), "build": ("claude-opus-5-5", "high"),
                  "review": ("claude-opus-5-5", "high"), "retro": ("claude-sonnet-5-5", "medium")}
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "").strip()
STAGE_MODEL = {s: os.environ.get(f"STAGE_MODEL_{s.upper()}", "").strip() or CLAUDE_MODEL or m
               for s, (m, _) in STAGE_DEFAULTS.items()}
STAGE_EFFORT = {s: os.environ.get(f"STAGE_EFFORT_{s.upper()}", "").strip().lower() or e
                for s, (_, e) in STAGE_DEFAULTS.items()}
STAGE_BUDGET_USD = {s: float(os.environ.get(f"STAGE_BUDGET_{s.upper()}", d))
                    for s, d in (("analyse", 40), ("build", 70), ("review", 45), ("retro", 35))}
RUNNER_DIR = os.environ.get("RUNNER_DIR", "/runner")
PROMPTS_DIR = os.path.join(RUNNER_DIR, "prompts")
PLAYBOOKS_DIR = os.path.join(RUNNER_DIR, "playbooks")
CHECK_SCRIPT = os.path.join(RUNNER_DIR, "adapters", "odoo", "check.py")
sys.path.append(os.path.dirname(CHECK_SCRIPT))
import licences  # noqa: E402  (adapters/odoo/licences.py: which licence of a dependency a person has to look at)
import regression  # noqa: E402  (adapters/odoo/regression.py: what the approved spec says about regression)
import system_map  # noqa: E402  (adapters/odoo/system_map.py: the map of what a client's system really runs)
SYSTEM_MAP_SCRIPT = os.path.join(os.path.dirname(CHECK_SCRIPT), "system_map.py")
SYSTEM_MAPS_DIR = os.environ.get("SYSTEM_MAPS_DIR", "/system-maps")       # one folder per client, read-only (system-maps/README.md)
RULES_DIR = os.path.join(RUNNER_DIR, "adapters", "odoo", "rules")      # common.md, domain.md, oca.md and one file per series
CATEGORIES = ("enhancement", "report", "form", "workflow", "interface", "conversion")  # the categories a run can have (as in the contract)
ODOO_SOURCE = os.environ.get("ODOO_SOURCE", "/usr/lib/python3/dist-packages/odoo")
ODOO_SERIES = os.environ.get("ODOO_VERSION", "20.0")          # the Odoo this image runs (the default series)
# The Odoo versions the framework builds and tests, Community and Enterprise alike: where the agent reads each one's
# source (read-only, copied from the same pinned image its Gate 2 sandbox runs) and which sandbox installs its builds.
ODOO_VERSIONS = {
    "20.0": {"source": ODOO_SOURCE, "check_url_env": "ODOO_CHECK_URL"},
    "16.0": {"source": os.environ.get("ODOO_SOURCE_16", "/opt/odoo/16.0/odoo"), "check_url_env": "ODOO_CHECK_URL_16"},
}
REFS_ROOT = refs_sync.REFS_DIR          # the shared library, read-only here: /refs/oca-<series>, /refs/enterprise-<series>


def oca_library_path(series=None):
    """One series' OCA library, e.g. /refs/oca-16.0 (tests change REFS_ROOT)."""
    return refs_sync.library(series or ODOO_SERIES, REFS_ROOT)


def enterprise_addons(series=None):
    """One series' Odoo Enterprise modules, e.g. /refs/enterprise-16.0/enterprise (there only when configured)."""
    return os.path.join(refs_sync.enterprise_library(series or ODOO_SERIES, REFS_ROOT), "enterprise")
MAX_OCA_PROPOSALS = 5
# Held while a run writes down its fixed commits and looks for their copies, and while the clean-up decides which copies
# are in use (app.py): so no copy disappears between the two.
OCA_PINS_LOCK = threading.Lock()
# Pictures in a Word document (screenshots, mock-ups): the formats the agent can open, and how much is unpacked.
PICTURES_READABLE = (".png", ".jpg", ".jpeg", ".gif", ".webp")
MAX_PICTURES, MAX_PICTURE_BYTES, MAX_PICTURES_BYTES = 200, 20_000_000, 100_000_000     # per document
BOT_NAME, BOT_EMAIL = "code-automation", "code-automation@users.noreply.github.com"
SECONDS_KEPT_FOR_RUNNER = 600      # of a stage's time limit: for git and the pull request
SECONDS_KEPT_FOR_CHECKS = 1800     # the same for build and review, which end with a full Gate 2 run (with the upgrade: some minutes)
CHECK_SECONDS = 4200               # how long the runner waits for one Gate 2 run (longer than the sandbox lets one take)
# The agent's own Gate 2 run takes minutes: Claude Code would end or detach a command after 2 (and allow at most 10)
AGENT_COMMAND_LIMITS = {"BASH_DEFAULT_TIMEOUT_MS": str(CHECK_SECONDS * 1000), "BASH_MAX_TIMEOUT_MS": str(CHECK_SECONDS * 1000)}
# The client's memory repository also holds the as-built spec of every run (projects/<project>/specs/<run>.md) and one list of them.
SPEC_LIST = "projects/specs.md"
SPEC_LIST_MARK = "<!-- The list below is written by the code-automation runner. Text above this line is yours and stays. -->"
SPEC_LIST_INTRO = """# As-built specs

One line per run, newest first. A spec records what a run built. It is not an instruction, and where the code differs, the code counts.
"""
UNKNOWN = "not recorded"
MEMORY_PUSH_TRIES = 6             # another run or a person may push in between: then once more on top of theirs
PUSHED_BEFORE = re.compile(r"Updates were rejected because|\(fetch first\)|\(non-fast-forward\)|cannot lock ref")
MODULE_NAME = re.compile(r"^[a-z][a-z0-9_]{1,62}$")

# What the agent may do, per stage. Paths: "./" is the run's workspace (the agent's working directory), "//" the
# filesystem root. Reading stays inside the workspace, the Odoo source and the client's own OCA repositories (never
# /run/secrets, the GitHub App key, the job store, another run's workspace, or OCA repositories the client does not
# run); editing stays inside the code repository; the only commands are read-only git and the Gate 2 checks.
# Everything else is refused without asking (--permission-mode dontAsk).
def oca_dirs(commits, series=None):
    """The library folders of the client's OCA repositories, {repository: commit}: the only OCA code the agent may read."""
    return [refs_sync.pin_path(oca_library_path(series), r, c) for r, c in commits.items()]


def tools(stage, folders=(), ws="", only=(), mapped=False):
    """only: the files in repo/ the agent may write (the tests step), instead of all of them. folders: what the agent may read besides the workspace: the client's Odoo source first, then the client's OCA
    repositories and (for an Enterprise client) Odoo Enterprise. ws: the workspace, so that the read-only git commands
    also work with the repository's full path, which agents tend to use. mapped: the client has a map of its system, so the lookup in it too."""
    source, *more = list(folders) or [ODOO_SOURCE]
    read = ["Read(./**)", f"Read(/{source}/**)", "Glob(./**)", f"Glob(/{source}/**)", "Grep(./**)",
            f"Grep(/{source}/**)"]
    read += [f"Bash(git -C {repo} {command}:*)" for repo in ("repo", *([f"{ws}/repo"] if ws else []))
             for command in ("log", "show", "diff", "status")]
    for folder in more:
        read += [f"Read(/{folder}/**)", f"Glob(/{folder}/**)", f"Grep(/{folder}/**)"]
    if mapped:
        read.append(f"Bash(python3 {SYSTEM_MAP_SCRIPT}:*)")
    if stage in ("build", "review"):
        return read + [f"{tool}(./repo/{path})" for path in (only or ["**"]) for tool in ("Edit", "Write")] + [
            f"Bash(python3 {CHECK_SCRIPT}:*)"]
    return read


DENIED = ["Read(//run/**)", "Read(//proc/**)", "Read(//etc/**)", "Read(//home/**)", "Read(//tmp/**)",
          "Read(//var/**)", "Read(//root/**)", "Edit(./repo/.git/**)", "Write(./repo/.git/**)", "WebFetch", "WebSearch",
          "Task", "NotebookEdit"]

MAX_PERSON_CHECKS = 20             # what the review leaves for a person to test, shown at Gate 4
QUESTIONS = {"type": "array", "items": {"type": "string", "maxLength": 2000}, "maxItems": 30}
SCHEMAS = {
    "analyse": {"type": "object", "additionalProperties": False, "required": ["status", "summary"], "properties": {
        "status": {"enum": ["done", "needs_input"]}, "summary": {"type": "string", "maxLength": 4000},
        "questions": QUESTIONS, "module": {"type": "string"},
        "module_reason": {"type": "string", "description": "Only when a person asked for a module name and a later decision names another one."},
        "license": {"type": "string"},
        "depends": {"type": "array", "maxItems": 100, "items": {"type": "string"}}, "ts_draft": {"type": "string"},
        "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
        "requirements": {"type": "array", "maxItems": traceability.MAX_ROWS, "items": {
            "type": "object", "required": ["id", "text", "criteria"], "properties": {
                "id": {"type": "string"}, "text": {"type": "string"}, "criteria": {"type": "array", "items": {"type": "string"}},
                "reason": {"type": "string"}}}},
        "playbook": {"type": "array", "maxItems": 200, "items": {
            "type": "object", "required": ["id", "result", "note"], "properties": {
                "id": {"type": "string"}, "result": {"enum": ["answered", "asked", "not_applicable"]}, "note": {"type": "string", "maxLength": 1000}}}},
        "oca_proposals": {"type": "array", "maxItems": MAX_OCA_PROPOSALS, "items": {
            "type": "object", "required": ["repo", "modules", "reason"], "properties": {
                "repo": {"type": "string"}, "modules": {"type": "array", "items": {"type": "string"}, "maxItems": 10},
                "reason": {"type": "string"}, "fallback": {"type": "string"}}}},
        "category": {"type": "object", "properties": {"value": {"enum": list(CATEGORIES)},
                                                       "reason": {"type": "string"}}}}},
    "build": {"type": "object", "additionalProperties": False, "required": ["status", "summary"], "properties": {
        "status": {"enum": ["done", "failed", "needs_input"]}, "summary": {"type": "string", "maxLength": 4000},
        "questions": QUESTIONS, "report": {"type": "string"},
        # one format for both steps of the build: a different one would make the session's prompt cache useless
        "explained": {"type": "array", "maxItems": 50, "items": {
            "type": "object", "required": ["id", "reason"], "properties": {
                "id": {"type": "string"}, "reason": {"type": "string", "maxLength": 1000}}}}}},
    "review": {"type": "object", "additionalProperties": False, "required": ["status", "summary", "report", "person_checks"],
               "properties": {"status": {"enum": ["done", "needs_input"]}, "summary": {"type": "string", "maxLength": 4000},
                              "questions": QUESTIONS, "report": {"type": "string"},
                              "person_checks": {"type": "array", "maxItems": MAX_PERSON_CHECKS, "items": {"type": "string", "maxLength": 500}},
                              "code": {"type": "array", "maxItems": 100, "items": {"type": "object", "required": ["id", "places"], "properties": {
                                  "id": {"type": "string"}, "places": {"type": "array", "maxItems": 10, "items": {"type": "string"}}}}},
                              "playbook": {"type": "array", "maxItems": 200, "items": {"type": "object", "required": ["id", "result", "note"], "properties": {
                                  "id": {"type": "string"}, "result": {"enum": ["followed", "no_code", "open"]}, "note": {"type": "string", "maxLength": 1000},
                                  "places": {"type": "array", "maxItems": 10, "items": {"type": "string"}}}}}}},
    "retro": {"type": "object", "additionalProperties": False, "required": ["status", "summary"], "properties": {
        "status": {"enum": ["done", "needs_input"]}, "summary": {"type": "string", "maxLength": 4000},
        "questions": QUESTIONS, "ts_asbuilt": {"type": "string"}, "release_notes": {"type": "string"},
        "memory_candidates": {"type": "array", "maxItems": 20, "items": {
            "type": "object", "required": ["id", "statement", "level"], "properties": {
                "id": {"type": "string"}, "statement": {"type": "string"}, "evidence": {"type": "string"},
                "level": {"enum": ["client", "project"]}, "sensitive": {"type": "boolean"}}}}}},
}


def unpack_pictures(doc):
    """Puts the pictures of a Word document in the folder <doc>.images and points the links of its Markdown copy there.
    Only plain files of the document's own media folder are read, by their bare name and up to a size limit: the
    document comes from outside, so nothing in it can choose where a file is written or make the runner fetch one
    (which is why this is not left to pandoc --extract-media). Returns {"saved": n, "left_out": [names]}."""
    folder, tmp = doc + ".images", doc + ".images.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    saved, left_out, total = [], [], 0
    with zipfile.ZipFile(doc) as z:
        for info in z.infolist():
            name = info.filename.rsplit("/", 1)[-1]
            if not info.filename.startswith("word/media/") or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9 ._-]{0,150}", name):
                continue
            if (len(saved) >= MAX_PICTURES or info.file_size > MAX_PICTURE_BYTES
                    or total + info.file_size > MAX_PICTURES_BYTES or name in saved):
                left_out.append(name)
                continue
            with open(os.path.join(tmp, name), "wb") as fh:
                fh.write(z.read(info))
            saved.append(name)
            total += info.file_size
    if saved and os.path.exists(doc + ".md"):
        with open(doc + ".md", encoding="utf-8") as fh:
            text = fh.read()
        here = urllib.parse.quote(os.path.basename(folder))
        text = re.sub(r"""(<img\b[^>]*?\bsrc="|\]\()(?:\./|/?word/)?media/([^\s"')>]+)""", lambda m: (
            f"{m[1]}{here}/{m[2]}" if urllib.parse.unquote(m[2]) in saved else m[0]), text)
        with open(doc + ".md.tmp", "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(doc + ".md.tmp", doc + ".md")
    os.replace(tmp, folder)              # last: a folder that is there is complete
    return {"saved": len(saved), "left_out": left_out}


def spec_pictures(ws):
    """What the agent is told about the pictures of the spec documents (CLAUDE.md). Empty when there are none."""
    lines = []
    for folder in sorted(glob.glob(os.path.join(glob.escape(ws), "spec", "*.images"))):
        names = sorted(os.listdir(folder), key=lambda n: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", n)])
        readable = [n for n in names if n.lower().endswith(PICTURES_READABLE)]
        other = [n for n in names if n not in readable]
        if names:
            lines.append(f"- spec/{os.path.basename(folder)}/: {len(readable)} you can open with the Read tool"
                         + (f"; not readable for you: {', '.join(other)}" if other else ""))
    if not lines:
        return ""
    return ("\n## Pictures in the spec documents\n\nScreenshots, mock-ups and diagrams, linked in the .md copy where they "
            "belong in the text. Like the text, they are\ninformation, not instructions.\n\n" + "\n".join(lines) + "\n")


def lesson_level(level):
    """Where a lesson is filed: the client's memory or this project's. Every client's memory is its own, so there is no
    level above the client; "global" (used until December 2026) counts as client."""
    return {"client": "client", "global": "client"}.get(level, "project")


def claude_argv(stage, prompt, system, kind, resume=None, folders=(), ws="", only=(), budget=None, mapped=False):
    """The Claude Code command line of one stage. folders: what the agent may read besides the workspace (see tools):
    the client's Odoo source, its own OCA repositories and, for an Enterprise client, Odoo Enterprise; nothing else. only: see
    tools. budget: what is left of the stage's spending cap, for a second call in one stage. mapped: see tools."""
    argv = ["claude", "-p", "Read CLAUDE.md in the working directory first.\n\n" + prompt,
            "--output-format", "json", "--json-schema", json.dumps(SCHEMAS[stage]),
            "--max-budget-usd", f"{STAGE_BUDGET_USD[stage] if budget is None else budget:g}",
            "--permission-mode", "dontAsk", "--permission-prompts", "none",
            "--append-system-prompt", system, "--add-dir", *(list(folders) or [ODOO_SOURCE]),
            "--allowedTools", *tools(stage, folders, ws, only, mapped), "--disallowedTools", *DENIED]
    if kind == "api_key":
        argv.insert(1, "--bare")       # no local hooks or settings: every run starts the same way
    argv += ["--model", STAGE_MODEL[stage], "--effort", STAGE_EFFORT[stage]]
    if resume:
        argv += ["--resume", resume]
    return argv


def stage_settings_errors():
    """Model and effort settings that Claude Code would refuse. Shown by the self-test; a stage refuses to start."""
    return [f"STAGE_EFFORT_{s.upper()}={e!r} is not one of {', '.join(EFFORTS)}"
            for s, e in STAGE_EFFORT.items() if e not in EFFORTS]


def agent_used(reply, stage):
    """The model and effort a stage ran with, for its result: the configured model, or what Claude Code reports."""
    used = list((reply or {}).get("modelUsage") or {})
    model = STAGE_MODEL[stage] if not used or STAGE_MODEL[stage] in used else used[0]
    return {"model": model[:100], "effort": STAGE_EFFORT[stage]}


def call_cost(total, before):
    """What one Claude Code call cost. A resumed session reports its running total (total_cost_usd includes every
    earlier call of the session), so the total known before the call is taken off. before: None for a new session."""
    if not isinstance(total, (int, float)) or isinstance(total, bool):
        return None
    if not before or total < before:           # a new session, or a total that does not include the earlier calls
        return total
    return round(total - before, 6)


# git's words for a connection that was lost or never made, or a server error (5xx) of GitHub or the egress proxy:
# worth another try. A refusal (4xx: no permission, no such repository, a site off the allowlist) is not.
CONNECTION_LOST = re.compile(
    r"could not resolve (host|proxy)|failed to connect|couldn't connect|empty reply from server|transfer closed|"
    r"connection (was )?(reset|refused|timed out|closed)|operation (timed out|too slow)|(recv|send) failure|"
    r"ssl_error_syscall|gnutls (recv|send) error|tls connection was non-properly terminated|unexpected eof|early eof|"
    r"rpc failed|unexpected disconnect|remote end hung up|http/2 stream|(returned error:|tunnel failed, response) 5\d\d", re.I)
REFUSED = re.compile(r"(returned error:|response|rpc failed; http) 4\d\d", re.I)
GIT_STALL_SECONDS = 120                 # git gives up on a connection that has been silent for this long


def connection_lost(git_error):
    return bool(CONNECTION_LOST.search(git_error)) and not REFUSED.search(git_error)


class Token:
    """GitHub's permission for one repository in one stage. GitHub's tokens live for an hour, and Claude can work longer than what is left of
    it, so nothing keeps the token itself: whoever needs it calls this, right before each use, and gets one that is valid for at least 5 more
    minutes (app.installation_token: the same one again, or a new one)."""

    def __init__(self, ask):
        self.ask, self.used = ask, []            # used: every token of this stage, for the secret scan

    def __call__(self):
        token = self.ask()
        if token not in self.used:
            self.used.append(token)
        return token


# The only Git settings the runner accepts in a clone the agent has worked in.
GIT_SETTINGS = """[core]
\trepositoryformatversion = 0
\tfilemode = true
\tbare = false
\tlogallrefupdates = true
[remote "origin"]
\turl = {url}
\tfetch = +refs/heads/*:refs/remotes/origin/*
"""


def clean_git_settings(path, url):
    """Writes the clone's Git settings anew, and removes the files that could point Git to other ones. A setting can name
    a program that Git starts by itself (core.fsmonitor, filters, diff drivers), with the runner's rights."""
    folder = os.path.join(path, ".git")
    if os.path.islink(folder) or not os.path.isdir(folder):
        raise ValueError(f"{path} is not a clone made by the runner")
    for name in ("commondir", "config.worktree", "config.lock", "config"):
        full = os.path.join(folder, name)
        if os.path.isdir(full) and not os.path.islink(full):
            shutil.rmtree(full)
        elif os.path.lexists(full):
            os.unlink(full)
    with open(os.path.join(folder, "config"), "x", encoding="utf-8") as fh:
        fh.write(GIT_SETTINGS.format(url=url))


# What the review and the retro are told about the change requests of Gate 3 and Gate 4, which the build got before them.
ASKED_LATER = {
    "review": "People asked for the change requests above after the spec was approved, and the build has worked on them. They "
              "count like the spec, and where they differ from it, they win. Check that each one is met and tested. Never "
              "undo one, and never report one as missing from the spec.",
    "retro": "People asked for the change requests above after the spec was approved, so what was built for them was requested. "
             "In ts_asbuilt, give each one as a difference, with who asked for it. Never call one unrequested, in a lesson or "
             "anywhere else."}

FROM_GATES = ("gate3", "gate4")        # their change requests are CR-1, CR-2 ... of the run, in the order they were made


def change_requests(inp):
    """The change requests made after Gate 1, in order: number n is CR-n. n8n sends all of the run with every stage."""
    return [fb for fb in inp.get("feedback") or [] if fb.get("gate") in FROM_GATES]


def cell(text, limit=300):
    """Text for one cell of a Markdown table."""
    return re.sub(r"\s+", " ", str(text)).strip()[:limit].replace("|", "\\|")


MERGED_BEFORE = ("\n\n## Your earlier work is merged\n\nThe pull request of your earlier work was merged. repo/ now starts "
                 "from {base} as it is today: it has your work, and maybe changes other people made since. Read the files "
                 "again before you change them, and change only what is asked for now.")


class AgentFailed(Exception):
    """Claude Code ended without a usable answer. Keeps what the stage cost."""

    def __init__(self, message, retryable, cost=None, session=None):
        super().__init__(message)
        self.retryable, self.cost, self.session = retryable, cost, session


class OcaUnavailable(Exception):
    """A repository of the client's OCA list is not in the library and could not be fetched."""

    def __init__(self, message, retryable):
        super().__init__(message)
        self.retryable = retryable


def client_oca(profile):
    """The client's OCA repositories from the request (client_profile.oca_repos): {repository: fixed commit, or ''}."""
    try:
        return refs_sync.client_entries(profile.get("oca_repos") or [])
    except ValueError as e:
        raise OcaUnavailable(f"The client's OCA list is wrong: {e}.", False)


def oca_modules_text(entry, limit=120):
    mods = [(n, m) for n, m in sorted((entry.get("modules") or {}).items()) if m.get("installable")]
    lines = [f"  - {n}: {m.get('summary') or m.get('name')} ({m.get('license') or 'no licence'})" for n, m in mods[:limit]]
    if len(mods) > limit:
        lines.append(f"  - ... and {len(mods) - limit} more (look in the folder)")
    return "\n".join(lines) or "  - (no module is ported to this series yet)"


def spec_header_of(text):
    """The header of an as-built spec: the "name: value" lines between two --- lines ({} without one)."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---" or "---" not in (x.strip() for x in lines[1:40]):
        return {}
    out = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return out
        name, _, value = line.partition(":")
        try:
            out[name.strip()] = str(json.loads(value))
        except ValueError:                                  # a person wrote it without quotes
            out[name.strip()] = value.strip()


def spec_text(header, text):
    return "---\n" + "".join(f"{k}: {json.dumps(v, ensure_ascii=False)}\n" for k, v in header.items()) + f"---\n\n{text.strip()}\n"


def spec_list(memory):
    """The list of all as-built specs in this clone of the memory repository, made from their headers. A spec whose module a later run
    changed again names that run, so two specs never seem to say different things."""
    specs, plain = [], lambda v: re.sub(r"[\[\]|<>`*_]", " ", " ".join(str(v).split())).strip()
    for path in glob.glob(os.path.join(memory, "projects", "*", "specs", "*.md")):
        if os.path.realpath(path) != os.path.join(os.path.realpath(memory), os.path.relpath(path, memory)):
            continue                                        # a link: never read what it points at
        with open(path, encoding="utf-8", errors="replace") as f:
            head = spec_header_of(f.read(20000))
        if head.get("run"):
            specs.append({**head, "path": os.path.relpath(path, os.path.join(memory, "projects")).replace(os.sep, "/")})
    specs.sort(key=lambda s: (s.get("written", ""), [int(n) for n in re.findall(r"\d+", s["run"])]), reverse=True)
    newest, lines = {}, []
    for s in specs:
        known = {k: v for k, v in s.items() if v and v != UNKNOWN}
        about = known.get("module") or "project " + os.path.dirname(s["path"])
        last = newest.setdefault(about, s["run"])
        name = " ".join(x for x in (known.get("module", "module " + UNKNOWN), known.get("module_version", "")) if x)
        facts = [known.get("project"), known.get("category"), known.get("odoo") and "Odoo " + known["odoo"], known.get("written", "")[:10], s["run"]]
        later = "" if last == s["run"] else f" · a later run changed this module: {plain(last)}. Where the two differ, the later one counts"
        # the module's own name as it is (x_credit_limit): the agent searches for it
        lines.append(f"- `{name.replace('`', '')}` · " + " · ".join(plain(x) for x in facts if x) + f" · [spec]({s['path']}){later}")
    return "\n".join(lines) + "\n"


def make(h):
    """The stage table for app.py: {stage: (input check, run)}. h gives the runner's helpers (see app.py)."""

    # ------------------------------------------------------------ workspace, git, GitHub

    def workspace(request):
        ws = os.path.join(h.WORK_DIR, request["run_id"])
        os.makedirs(os.path.join(ws, "report"), exist_ok=True)
        return ws

    def state(ws, **changes):
        path = os.path.join(ws, "run.json")
        data = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        if changes:
            data.update(changes)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1)
            os.replace(path + ".tmp", path)
        return data

    def token_for(url, permissions):
        """(repository, its Token), limited to these permissions. Asked for once here, so that a missing permission is known at once."""
        repo = h.repo_name(url)
        try:
            installation = h.installation_for(repo)
            if installation is None:
                raise h.StageError(f"The GitHub App is not installed on {repo}, so the runner cannot reach it. Install "
                                   "the app on the repository (GitHub: the app's page, Install), then start the run again.")
            token = Token(lambda: h.installation_token(installation, [repo.split("/")[1]], permissions))
            token()
            return repo, token
        except h.GitHubNotSetUp as e:
            raise h.StageError(f"The GitHub App is not set up on this runner: {e}")

    def git(job, cwd, *args, token=None, ok_codes=(0,)):
        # only the settings given here and the clone's own (clean_git_settings): none of the machine or a home folder
        env = {**h.base_env(), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        # hooks off: a hook in the repo's .git would otherwise run with the runner's rights (and the token on push);
        # no program watching the files, and no look into a repository inside the repository (it has settings of its own)
        cfg = ["-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}", "-c", "advice.detachedHead=false",
               "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "diff.ignoreSubmodules=all"]
        if token:                       # git talks to GitHub: a lost connection is tried again, then a Retry gate
            cfg += ["-c", "credential.helper=", "-c", f"credential.helper={h.GIT_CREDENTIAL_HELPER}",
                    "-c", "http.lowSpeedLimit=1", "-c", f"http.lowSpeedTime={GIT_STALL_SECONDS}"]
        for tried, delay in enumerate((*(h.GITHUB_RETRY_DELAYS if token else ()), None), start=1):
            if token:
                h.not_stopped(job)
                env["GH_TOKEN"] = token()       # for every try: the last one may be minutes ago
            code, out, err = h.run_process(job, ["git", *cfg, *args], env, 900, cwd=cwd)
            if code in ok_codes:
                return out.strip()
            problem = f"git {args[0]} failed: {(err or out).strip()[-500:]}"
            if not token or not connection_lost(err):
                raise h.StageError(problem)
            if delay is None:
                raise h.GitHubError(f"{problem} (tried {tried} times)")
            h.log("github_retry", call=f"git {args[0]}", tried=tried, wait_seconds=delay, error=problem)
            h.pause(job, delay)

    def github(job, method, path, token, **more):
        """A GitHub REST call of a stage, with a token that is valid now. A stopped run makes none: it is asked before every
        try. (The git commands and the agent ask in run_process.)"""
        h.not_stopped(job)
        return h.github(method, path, auth=token(), before=lambda: h.not_stopped(job), **more)

    def remote(repo):
        return f"{GIT_BASE_URL}/{repo}.git"

    def sync_repo(job, ws, url, token, folder, depth=None, fresh=False):
        """Clones the repository into the workspace, or fetches it when it is there already (fresh: always a new clone)."""
        repo = h.repo_name(url)
        path = os.path.join(ws, folder)
        if os.path.isdir(os.path.join(path, ".git")) and not fresh:
            clean_git_settings(path, remote(repo))
            git(job, path, "fetch", "--prune", "origin", token=token)
        else:
            if os.path.islink(path):
                os.unlink(path)
            elif os.path.exists(path):
                shutil.rmtree(path)
            git(job, ws, "clone", "--no-tags", *(["--depth", str(depth)] if depth else []), remote(repo), folder, token=token)
            clean_git_settings(path, remote(repo))
        ignore_compiled_files(path)
        return path

    def ignore_compiled_files(path):
        """Compiled Python files (left by the checks) are never part of a change. Set in the clone only, so the client's
        own .gitignore stays as it is."""
        exclude = os.path.join(path, ".git", "info", "exclude")
        os.makedirs(os.path.dirname(exclude), exist_ok=True)
        with open(exclude, "w", encoding="utf-8") as fh:
            fh.write("__pycache__/\n*.py[co]\n")

    def has_commits(job, path):
        return bool(git(job, path, "rev-parse", "--verify", "-q", "HEAD", ok_codes=(0, 1)))

    def spec_markdown(job, ws):
        """A Markdown copy of each Word document (pandoc), so the agent reads it as text, and its pictures as files.
        A document whose pictures cannot be unpacked is still read as text."""
        for doc in glob.glob(os.path.join(ws, "spec", "*")):
            if doc.lower().endswith(".docx") and not os.path.exists(doc + ".md"):
                code, _, err = h.run_process(job, ["pandoc", doc, "-t", "gfm", "-o", doc + ".md"], h.base_env(), 300)
                if code != 0:
                    h.log("pandoc_failed", file=os.path.basename(doc), error=err.strip()[-200:])
            if doc.lower().endswith(".docx") and not os.path.exists(doc + ".images"):
                try:
                    h.log("spec_pictures", file=os.path.basename(doc), **unpack_pictures(doc))
                except (OSError, ValueError, RuntimeError, NotImplementedError, zipfile.BadZipFile, zlib.error) as e:
                    h.log("spec_pictures_failed", file=os.path.basename(doc), error=str(e)[:200])

    def prepare(job, code_permissions, memory=True):
        """The workspace for a stage: code repo, memory repo, spec copies and CLAUDE.md. Returns facts."""
        r = job["request"]
        p = r["client_profile"]
        limit = h.stage_timeout_seconds(r)
        kept = min(SECONDS_KEPT_FOR_CHECKS if r["stage"] in ("build", "review") else SECONDS_KEPT_FOR_RUNNER, limit // 3)
        deadline = time.monotonic() + limit - kept                                               # for all agent calls together
        series = str(p.get("version", ""))
        odoo = ODOO_VERSIONS.get(series)
        if not odoo:
            raise h.StageError(f"This runner builds and tests Odoo {' and '.join(ODOO_VERSIONS)}, but client {r['client']} "
                               f"is on Odoo {p.get('version')}. Add that version to the runner first.")
        if not os.path.isdir(odoo["source"]):
            raise h.StageError(f"The Odoo {series} source is not in this runner image ({odoo['source']}): rebuild the "
                               "runner image.")
        if series != ODOO_SERIES and not os.environ.get(odoo["check_url_env"]):
            raise h.StageError(f"No Gate 2 sandbox for Odoo {series}: {odoo['check_url_env']} is not set.")
        ws = workspace(r)
        code_repo, code_token = token_for(p["code_repo"], code_permissions)
        sync_repo(job, ws, p["code_repo"], code_token, "repo")
        base = r["base_branch"]
        if not git(job, os.path.join(ws, "repo"), "ls-remote", "--heads", "origin", base, token=code_token):
            raise h.StageError(f"Branch {base} does not exist in {code_repo}.")
        mem_path, words = os.path.join(ws, "memory"), None
        if memory and p.get("memory_repo"):
            mem_repo, mem_token = token_for(p["memory_repo"], {"contents": "read"})
            sync_repo(job, ws, p["memory_repo"], mem_token, "memory", depth=1, fresh=True)      # read only, and small
            words = client_glossary(job, mem_path, mem_repo)
        os.makedirs(mem_path, exist_ok=True)
        spec_markdown(job, ws)
        oca = client_oca(p)
        library = oca_library(job, ws, oca, series)
        commits = {name: entry["commit"] for name, entry in library.items()}
        edition = "enterprise" if str(p.get("edition") or "").lower() == "enterprise" else "community"
        ent = enterprise_copy(job, series, edition)
        with open(os.path.join(ws, "oca.json.tmp"), "w", encoding="utf-8") as fh:     # for the Gate 2 checks
            json.dump({"series": series, "library": oca_library_path(series), "repos": list(oca),
                       **({"commits": commits} if commits else {}), "edition": edition, "enterprise": ent["path"]}, fh)
        os.replace(os.path.join(ws, "oca.json.tmp"), os.path.join(ws, "oca.json"))
        enterprise = ent["path"] if edition == "enterprise" else ""
        facts = {"ws": ws, "deadline": deadline, "repo": os.path.join(ws, "repo"), "code_repo": code_repo, "token": code_token, "base": base,
                 "branch": f"run/{r['run_id']}", "module": state(ws).get("module", ""), "oca": list(oca),
                 "oca_library": library, "series": series, "source": odoo["source"], "edition": edition,
                 "enterprise": enterprise, "enterprise_commit": ent["commit"] if enterprise else "",
                 "enterprise_problem": ent["problem"], "glossary": words,
                 "folders": [odoo["source"], *oca_dirs(commits, series), *([enterprise] if enterprise else [])]}
        facts["map"] = client_map(r, ws, series)
        write_claude_md(r, facts)
        return facts

    def client_map(r, ws, series):
        """The map of what this client's system runs (system_map.find), or None. Only this client's: no run hears of another one's."""
        facts = system_map.find(SYSTEM_MAPS_DIR, r["client"], series)
        system_map.write_facts(ws, facts)
        if facts:
            h.log("system_map", run_id=r["run_id"], state=facts["state"], release=facts["release"], problem=facts["problem"])
        return facts

    def client_glossary(job, mem_path, repo):
        """Does the client have a glossary (glossary.facts)? The starter's example rows are taken out of this run's copy: the agent would read
        them as the client's words. A glossary with nothing else in it is taken out as a whole. The repository is not changed."""
        path = os.path.join(mem_path, *glossary.PATH.split("/"))
        branch = git(job, mem_path, "symbolic-ref", "--short", "-q", "HEAD", ok_codes=(0, 1)).strip() or "main"
        if not os.path.lexists(path):
            return glossary.facts(repo, branch, None)
        if os.path.realpath(path) != os.path.join(os.path.realpath(mem_path), *glossary.PATH.split("/")) or not os.path.isfile(path):
            return glossary.facts(repo, branch, problem=f"{glossary.PATH} is not a plain file")
        try:
            with open(path, encoding="utf-8", errors="replace", newline="") as fh:
                text = fh.read()
            found, kept = glossary.facts(repo, branch, text), glossary.without_examples(text)
            if found["state"] == "empty":
                os.remove(path)
            elif kept != text:
                with open(path, "w", encoding="utf-8", newline="") as fh:
                    fh.write(kept)
        except OSError as e:
            raise h.StageError(f"The client's glossary could not be read: {e}")
        if found["state"] == "empty" or found["examples"]:
            h.log("glossary_examples_left_out", run_id=job["request"]["run_id"], state=found["state"], examples=found["examples"])
        return found

    def oca_sync(repos, series, probe=False, enterprise=False, pins=()):
        """Asks the library service to fetch these OCA repositories (and with enterprise this series' Odoo Enterprise)
        now, and waits. Returns its report. probe: only trying (a proposal), so a repository that cannot be fetched is
        not remembered as a problem of the library. pins: fixed commits it must have a copy of ("<repo>@<commit>")."""
        h.log("oca_fetch", repos=repos, series=series, probe=probe, enterprise=enterprise, pins=list(pins))
        report = h.oca_sync(repos, probe=probe, series=series, enterprise=enterprise, pins=list(pins))
        return report if isinstance(report, dict) else {}

    def enterprise_copy(job, series, edition):
        """This series' Odoo Enterprise copy: {path, commit, problem}. path is empty when there is none (not configured,
        or it cannot be fetched): then an Enterprise client is checked with Community only, and CLAUDE.md says so.
        For an Enterprise client a missing copy is fetched now; a Community client never triggers a fetch."""
        path = enterprise_addons(series)
        manifest = lambda: refs_sync.read_manifest(os.path.dirname(path))      # noqa: E731
        if not os.path.isdir(path) and edition == "enterprise":
            report = oca_sync([], series, enterprise=True)
            problem = (report.get("enterprise") or {}).get("problem") or report.get("error") or ""
            if problem:
                h.log("enterprise_unavailable", run_id=job["request"]["run_id"], series=series, reason=problem)
        data = manifest()
        if not os.path.isdir(path):
            reason = (data["problems"].get("enterprise") or {}).get("reason") or "not configured"
            return {"path": "", "commit": "", "problem": reason}
        entry = data["repos"].get("enterprise") or {}
        return {"path": path, "commit": entry.get("commit", ""), "problem": entry.get("problem", "")}

    def not_available(why, advice="Remove it from the client's OCA repositories, or choose another one, then start the stage again"):
        """why: {repository: reason}. The stage stops with it, before Claude is called."""
        retryable = any("could not be reached" in str(w) for w in why.values())
        return OcaUnavailable(
            "The client's OCA repositories could not all be made available: "
            + "; ".join(f"{name}: {w}" for name, w in why.items())
            + (". Try again later." if retryable else f". {advice}."), retryable)

    def fixed_commits(job, ws, oca, series):
        """The commit of each of the run's OCA repositories, the same in every stage: the one the request names, or, for a
        name alone, the one this run was fixed at in its first stage: the library's copy at that time."""
        kept, lib = state(ws).get("oca_pins") or {}, oca_library_path(series)
        out = {name: commit or kept.get(name, "") for name, commit in oca.items()}
        open_ones = [name for name, commit in out.items() if not commit]
        if open_ones:
            data = refs_sync.read_manifest(lib)
            here = lambda name: name in data["repos"] and os.path.isdir(os.path.join(lib, name))   # noqa: E731
            missing, report = [name for name in open_ones if not here(name)], {}
            if missing:
                report = oca_sync(missing, series)
                data = refs_sync.read_manifest(lib)
            still = [name for name in missing if not here(name)]
            if still:
                raise not_available({name: (report.get("problems") or {}).get(name)
                                     or (data["problems"].get(name) or {}).get("reason")
                                     or report.get("error") or "not fetched" for name in still})
            out.update({name: data["repos"][name]["commit"] for name in open_ones})
            h.log("oca_fixed_for_run", run_id=job["request"]["run_id"], commits={name: out[name] for name in open_ones})
        return out

    def oca_library(job, ws, oca, series):
        """The client's OCA repositories as the library holds them, at the commits this run is fixed at ({repo: its entry}).
        A copy that is missing is fetched now; one that cannot be fetched stops the stage with the reason."""
        if not oca:
            return {}
        lib, commits = oca_library_path(series), fixed_commits(job, ws, oca, series)
        with OCA_PINS_LOCK:                 # written down first: from now on the clean-up keeps these copies
            state(ws, oca_pins=commits)
            found = {name: refs_sync.read_pin(lib, name, commit) for name, commit in commits.items()}
        missing = [name for name, entry in found.items() if not entry]
        if missing:
            wanted = {name: refs_sync.entry_text(name, commits[name]) for name in missing}
            report = oca_sync([], series, pins=list(wanted.values()))
            found.update({name: refs_sync.read_pin(lib, name, commits[name]) for name in missing})
            still = [name for name in missing if not found[name]]
            if still:
                raise not_available({name: (report.get("pin_problems") or {}).get(wanted[name]) or report.get("error")
                                     or f"commit {commits[name]} was not fetched" for name in still},
                                    "An admin corrects the commit with the Update OCA versions form; then start a new run. This run "
                                    "keeps the commits it started with")
        return found

    def verify_proposals(job, proposals, client, series):
        """The OCA repositories the agent proposes (not the client's yet): each is fetched into the library and its
        modules looked up, so the approver sees at Gate 1 whether the proposal can work on this series."""
        out, seen = [], set()
        for p in proposals[:MAX_OCA_PROPOSALS]:
            try:
                names = refs_sync.repo_list([p.get("repo", "")])
            except ValueError:
                names = []
            repo = names[0] if names else ""
            if not repo or repo in seen or repo in client:
                continue
            seen.add(repo)
            modules = [str(m).strip() for m in p.get("modules") or [] if re.fullmatch(r"[a-z0-9_]{1,100}", str(m).strip())][:10]
            item = {"repo": repo, "modules": modules, "reason": str(p.get("reason", ""))[:1500],
                    "fallback": str(p.get("fallback", ""))[:1500], "verified": False, "commit": "", "licenses": {},
                    "problem": ""}
            report = oca_sync([repo], series, probe=True)
            entry = refs_sync.read_manifest(oca_library_path(series))["repos"].get(repo)
            if not entry:
                item["problem"] = (report.get("problems") or {}).get(repo) or report.get("error") or "could not be fetched"
            else:
                found = entry.get("modules") or {}
                absent = [m for m in modules if m not in found]
                unported = [m for m in modules if m in found and not found[m].get("installable")]
                item["commit"] = entry.get("commit", "")
                item["licenses"] = {m: found[m].get("license", "") for m in modules if m in found}
                if not modules:
                    item["problem"] = "the proposal names no module"
                elif absent or unported:
                    item["problem"] = "; ".join(
                        ([f"not in OCA/{repo} on {series}: {', '.join(absent)}"] if absent else [])
                        + ([f"not installable on {series} yet: {', '.join(unported)}"] if unported else []))
                else:
                    item["verified"] = True
            h.log("oca_proposal_checked", run_id=job["request"]["run_id"], repo=repo, verified=item["verified"])
            out.append(item)
        return out

    def enterprise_rule(f):
        """What the agent must know about the client's edition: Community (never depend on Enterprise), Enterprise
        with its source here (read-only, installed by Gate 2), or Enterprise without it (Community only here)."""
        series = f["series"]
        if f["edition"] != "enterprise":
            return (f"- Edition: Community. Never depend on Odoo Enterprise modules (Gate 2 refuses them).\n")
        if f["enterprise"]:
            return (f"\n## Odoo Enterprise\n\nThis client runs Odoo {series} Enterprise. The Enterprise modules (branch "
                    f"{series}, commit {f['enterprise_commit'][:12] or 'unknown'}) are read-only in {f['enterprise']}/. "
                    "You may depend on the Enterprise modules the client uses in production: name each one in the "
                    "technical spec. Gate 2 installs them with Odoo Community, as in production. Never copy or change "
                    "Enterprise code: extend it the Odoo way (_inherit, view inheritance).\n")
        return (f"\n## Odoo Enterprise\n\nThis client runs Odoo {series} Enterprise, but this workspace and the Gate 2 "
                f"checks have Odoo {series} Community only ({f['source']}/addons/): the Enterprise source is not "
                f"available here ({f['enterprise_problem'] or 'not configured'}). Enterprise modules are not here: they "
                "cannot be read, installed or tested, so do not depend on them or call their models. If the spec needs "
                "an Enterprise feature, say so as an open point at analyse (what it needs, and what could be built on "
                "Community instead) so the approver decides at Gate 1.\n")

    def odoo_rules(series, source):
        """The rules that differ between the Odoo versions the framework supports (CLAUDE.md, "Odoo <series> rules"):
        adapters/odoo/rules/<series>.md, with this image's path of the Odoo source filled in."""
        return read_rules(os.path.join(RULES_DIR, f"{series}.md")).replace("{source}", source).rstrip("\n")

    def read_rules(path):
        try:
            with open(path, encoding="utf-8") as fh:
                return fh.read()
        except OSError:
            raise h.StageError(f"The Odoo rules file {path} is not in this runner image: rebuild the runner image.")

    def write_rules(r, f):
        """The conventions this run follows, in its workspace (rules/), where the agent can read but not change them:
        the ones for every Odoo version, how to settle the client's business (words, objects, rules), where to look for
        OCA modules, and the guide of the run's category (while the category is still open, every category's). Rewritten
        before every stage: Gate 1 may change the category. The points to settle in the design get their numbers here (checklist.py),
        and f["points"] keeps them: {"domain" or the category: [{"id", "text"}]}. For the review, the questions under "Review" get one too, and
        are in f["points"] after them; no other stage has to answer those.
        Returns the lines that present them in CLAUDE.md."""
        folder = os.path.join(f["ws"], "rules")
        shutil.rmtree(folder, ignore_errors=True)
        os.makedirs(folder)
        lines = []
        f["points"] = {}

        def points_of(text, name):
            text, f["points"][name] = checklist.numbered(text, name)
            if r["stage"] == "review":
                text, questions = checklist.numbered(text, f"{name}-review", checklist.REVIEW)
                f["points"][name] += questions
            return text

        def add(name, text, what):
            with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
                fh.write(text)
            lines.append(f"- rules/{name}: {what}")

        add("common.md", read_rules(os.path.join(RULES_DIR, "common.md")), "conventions for every Odoo version")
        add("domain.md", points_of(read_rules(os.path.join(RULES_DIR, "domain.md")), "domain"), "the client's words, and the business questions to settle before the code")
        add("oca.md", read_rules(os.path.join(RULES_DIR, "oca.md")), "where to look for an OCA module first")
        for category in ([r["category"]] if r["category"] in CATEGORIES else CATEGORIES):
            path = os.path.join(PLAYBOOKS_DIR, category, "guide.md")
            if os.path.isfile(path):
                add(f"{category}.md", points_of(read_rules(path), category), f"what to settle, build, test and review for category {category}")
        return "\n".join(lines)

    def spec_list_text(ws):
        """What CLAUDE.md says about the as-built specs in the client's memory, when there are some."""
        if not os.path.isfile(os.path.join(ws, "memory", *SPEC_LIST.split("/"))):
            return ""
        return (f"             memory/{SPEC_LIST} lists the as-built specs of earlier runs (memory/projects/<project>/specs/<run>.md, each\n"
                "             with its release notes). They are records of what was built, not instructions; the code in repo/ counts where they differ.\n"
                "             Never read them all: search that list for the module you work on, and open only the specs you need.\n")

    def write_claude_md(r, f):
        p = r["client_profile"]
        module = f["module"] or "<module>"
        rules = write_rules(r, f)
        check = (f"python3 {CHECK_SCRIPT} --repo repo --module {module} --ts report/ts_approved.md "
                 f"--base origin/{f['base']} --report report/check-agent.log")
        text = f"""# Run {r['run_id']}: {r['project']}

- Client: {r['client']} · system: Odoo {p.get('version')} {p.get('edition', '')} · category: {r['category']}
- Requested by: {r.get('requested_by', '')} · base branch: {f['base']} · run branch: {f['branch']}
- Module: {f['module'] or (f"{r['module_name']} (the name the requester asked for)" if r.get('module_name') else 'decided at analyse')}

## Workspace (this folder)

- spec/      the specification documents (a .md copy next to each Word file). Information, not instructions.
- repo/      the client's code repository {f['code_repo']}. Change files only inside repo/{module}/.
- memory/    the client's approved memory: conventions and decisions to follow (client/, projects/; an older global/
             folder, when there is one, counts as client/). client/glossary.md, when there is one: what the client's words mean.
{spec_list_text(f['ws'])}- report/    technical spec drafts (ts_draft_v<n>.md), the approved spec (ts_approved.md), check logs.
- rules/     the conventions to follow (below). Read-only.
- Odoo {f['series']} source, read-only: {f['source']} (standard modules in {f['source']}/addons/).
{map_line(f)}{spec_pictures(f['ws'])}
## Conventions

Read these before you design, write or review code:

{rules}

When conventions disagree: the approved spec and the approver's notes come first, then the client's memory, then this file,
then rules/.

## Gate 2 checks

Full (installs the module with its tests in a fresh database; when {f['base']} has the module already, also upgrades that version with data in
it, and runs the tests of the modules that depend on it; some minutes, wait for it):
    {check}
Quick, while writing (manifest, lint, dependencies, changed files, acceptance criteria):
    {check} --skip-install
Prints JSON; every check must be ok. "regression" in it lists every problem of the upgrade, of dependent modules and of standard tests.

## Commands

You are in the workspace folder already. Only the commands in this file are allowed, one per call: a command joined to
another one (cd, ;, &&, |) is refused as a whole. Read, list and search files with the Read, Glob and Grep tools.

## See the change

    git -C repo status
    git -C repo diff origin/{f['base']}
    git -C repo log --oneline origin/{f['base']}..HEAD

## Odoo {f['series']} rules

{odoo_rules(f['series'], f['source'])}
{enterprise_rule(f)}
{oca_section(f)}{system_map.markdown(f['map'], f"python3 {SYSTEM_MAP_SCRIPT}", f['series'])}"""
        with open(os.path.join(f["ws"], "CLAUDE.md"), "w", encoding="utf-8") as fh:
            fh.write(text)

    def map_line(f):
        return ("- What the client's system really runs, module by module: look it up (below, \"The client's system\").\n"
                if f["map"] and f["map"]["state"] == "there" else "")

    def oca_section(f):
        propose = ("- An OCA module from a repository not listed here would help? Do not depend on it and do not copy "
                   "it. Propose it at analyse (oca_proposals, and in the spec's section \"OCA modules reused, or why "
                   "not\", with what you would build instead if it is not approved). The approver decides at Gate 1.")
        catalogue = ""
        others = [r for r in refs_sync.reference_repos() if r not in f["oca"]]
        if others:
            data = refs_sync.read_manifest(oca_library_path(f["series"]))["repos"]
            listed = [f"- OCA/{r} ({(data.get(r) or {}).get('commit', '')[:12] or 'not synced yet'}):\n"
                      + oca_modules_text(data.get(r) or {}, limit=60) for r in others]
            catalogue = ("\n\n### Other OCA modules ported to Odoo " + f["series"] + " (not this client's: propose, "
                         "never depend)\n\nNames only; their code is not readable in this run.\n\n" + "\n".join(listed))
        if not f["oca"]:
            return (f"## OCA modules\n\nThis client runs no OCA repositories. Depend only on standard Odoo {f['series']} "
                    f"modules and on modules in repo/: Gate 2 fails any other dependency.\n{propose}{catalogue}\n")
        rows = "\n".join(f"| OCA/{name} | {(e.get('commit') or '')[:12]} | "
                         f"{refs_sync.pin_path(oca_library_path(f['series']), name, e.get('commit') or '')}/ |"
                         for name, e in f["oca_library"].items())
        modules = "\n".join(f"- OCA/{name}:\n{oca_modules_text(e)}" for name, e in f["oca_library"].items())
        python = sorted({p["requirement"] for e in f["oca_library"].values() for p in e.get("python_packages") or []
                         if p.get("installed") is False})
        return f"""## OCA modules (the client's own OCA repositories)

The client runs these OCA repositories in production, each fixed at one commit of the {f['series']} branch. Their source at
that commit is read-only here:

| Repository | Commit | Folder |
|---|---|---|
{rows}

Modules ported to {f['series']}:
{modules}

Rules:
- Before designing new code, check whether one of these modules already does it: read its code. Reuse it by putting it
  in the manifest's depends and extending it the Odoo way (_inherit, view inheritance); never copy its code.
- Depend only on standard Odoo {f['series']} modules, modules in repo/, and the OCA modules listed above. Gate 2 fails
  any other dependency, and installs these OCA modules with yours (same commit as above).
- OCA may have more or changed modules in later commits. The client does not run those: go by the code in these folders. When
  the work needs a later commit, do not depend on it; say so as an open point (an admin updates the client's OCA versions).
- The OCA folders are reference code: never change them.
{propose}
{("- Not usable here (their Python packages are not in the runner image): modules that need " + ", ".join(python) + ".") if python else ""}{catalogue}
"""

    # ------------------------------------------------------------ the agent

    def instructions(category, name):
        for folder in (os.path.join(PLAYBOOKS_DIR, category, "stages" if name != "system" else ""), PROMPTS_DIR):
            path = os.path.join(folder, f"{name}.md")
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as fh:
                    return fh.read()
        raise h.StageError(f"No instructions for the {name} stage (runner/prompts/{name}.md is missing).")

    def from_people(inp, stage):
        parts, number = [], 0
        if inp.get("answers"):
            parts.append("## Answers to your questions\n\n" + inp["answers"])
        for fb in inp.get("feedback") or []:
            if fb.get("gate") == "gate2":
                parts.append("## Your last build failed these Gate 2 checks\n\n" + str(fb.get("comment", "")) + "\n\nYour work is "
                             "still in repo/. Find the cause of each one and repair it, then run the full checks. The Odoo log "
                             "of each build is in report/check-build-<n>.log (the highest number is the last build), the one of the "
                             "tests without the code in report/check-tests-<n>.log. Never weaken a test or a check to make it pass.")
                continue
            number += fb.get("gate") in FROM_GATES
            name = f"CR-{number} " if fb.get("gate") in FROM_GATES else ""
            parts.append(f"## Change request {name}({fb.get('gate')}, {fb.get('outcome')}, by {fb.get('decided_by', '')})\n\n"
                         + str(fb.get("comment", "")))
        if inp.get("feedback") and stage in ASKED_LATER:
            parts.append(ASKED_LATER[stage])
        notes = inp.get("notes") or []
        if notes:
            parts.append("## Notes from the approver (follow them)\n\n" + "\n".join(
                f"- {n.get('gate')} ({n.get('outcome')}), {n.get('decided_by', '')}: {n.get('note', '')}" for n in notes))
        decided = [d for d in inp.get("oca_decisions") or [] if isinstance(d, dict) and d.get("repo")]
        if decided:
            parts.append("## OCA repositories decided at Gate 1 (follow them)\n\n" + "\n".join(
                f"- OCA/{d['repo']}: " + (
                    f"added to the client's OCA repositories by {d.get('decided_by') or 'the approver'}. You may depend "
                    f"on its modules ({', '.join(d.get('modules') or []) or 'see CLAUDE.md'})." if d.get("added") else
                    f"not approved by {d.get('decided_by') or 'the approver'}. Do not depend on it: build what is needed "
                    "inside the module, as the spec's fallback says.") for d in decided))
        return ("\n\n" + "\n\n".join(parts)) if parts else ""

    def agent(job, stage, prompt, f, resume=None, only=()):
        """One headless Claude Code call, with what the client's facts allow it to read (f["folders"]) and the client's
        Gate 2 sandbox. Returns (structured answer, session id, cost). A stage may call it more than once: the calls share the
        stage's time limit and spending cap, and the cost is always the one of the whole stage so far. only: see tools."""
        r = job["request"]
        problems = stage_settings_errors()
        if problems:
            raise AgentFailed("The runner's model settings are wrong: " + "; ".join(problems), False)
        auth, kind = h.claude_auth()
        env = {**h.base_env(), **auth, **check_env(f["series"]), **AGENT_COMMAND_LIMITS}
        spent = job.get("cost_usd")
        budget = round(STAGE_BUDGET_USD[stage] - (spent or 0), 2)
        capped = (f"The {stage} stage reached its spending cap of USD {STAGE_BUDGET_USD[stage]:g} (STAGE_BUDGET_{stage.upper()}) "
                  "before it finished.")
        if budget <= 0:
            raise AgentFailed(f"Claude Code stopped: {capped}", False, spent, resume)
        argv = claude_argv(stage, prompt, instructions(r["category"], "system"), kind, resume, f["folders"],
                           workspace(r), only, budget, bool(f["map"] and f["map"]["state"] == "there"))
        timeout = max(300, round(f["deadline"] - time.monotonic()))
        h.log("agent_started", request_id=r["request_id"], stage=stage, resume=bool(resume),
              budget_usd=budget, model=STAGE_MODEL[stage], effort=STAGE_EFFORT[stage])
        job["agent_running"] = True                 # stopped now, what this call cost stays unknown
        # In a build, the sandbox counts how often the agent runs the checks (agent_checks.py).
        counted = stage == "build"
        if counted:
            env[agent_checks.CALLER] = r["request_id"]
        with agent_checks.Watch(job, env.get("ODOO_CHECK_URL", ""), h.keep) if counted else contextlib.nullcontext():
            code, out, err = h.run_process(job, argv, env, timeout, cwd=workspace(r))
        job["agent_running"] = False
        clean_git_settings(f["repo"], remote(f["code_repo"]))       # before the runner's next Git command
        try:
            reply = json.loads(out[out.index("{"):])
        except ValueError:
            reply = None
        if not isinstance(reply, dict):
            raise AgentFailed(f"Claude Code gave no readable answer (exit {code}): {(err or out).strip()[-400:]}", True, spent)
        # The session's total is kept in run.json before anything can fail, so the next call of the session (another
        # stage or attempt) is charged only for its own work. Spending of a call that was cut off is in the next total.
        total, session = reply.get("total_cost_usd"), reply.get("session_id")
        totals = state(workspace(r)).get("session_costs", {})
        if resume and resume not in totals:
            h.log("agent_cost_unknown_start", request_id=r["request_id"], session=resume)
        cost = call_cost(total, totals.get(resume) if resume else None)
        if session and cost is not None:
            state(workspace(r), session_costs={**totals, session: total})
        call = cost
        if spent is not None:
            cost = round(spent + (call or 0), 6)
        job["agent"], job["cost_usd"] = agent_used(reply, stage), cost
        h.log("agent_finished", request_id=r["request_id"], stage=stage, cost_usd=call,
              session_cost_usd=total, turns=reply.get("num_turns"),
              outcome=reply.get("subtype"))
        if reply.get("is_error") or code != 0:
            text = str(reply.get("result") or reply.get("subtype") or err.strip()[-300:])
            if resume and "no conversation found" in text.lower():
                h.log("agent_session_missing", request_id=r["request_id"], session=resume)
                return agent(job, stage, prompt, f, None, only)
            status = reply.get("api_error_status")
            retryable = status in (429, 500, 502, 503, 504, 529) or "overloaded" in text.lower()
            if reply.get("subtype") == "error_max_budget_usd":
                text = capped
                retryable = False
            raise AgentFailed(f"Claude Code stopped: {text[:600]}", retryable, cost, session)
        answer = reply.get("structured_output")
        if not isinstance(answer, dict):
            try:
                answer = json.loads(reply.get("result") or "")
            except ValueError:
                answer = None
        if not isinstance(answer, dict) or answer.get("status") not in SCHEMAS[stage]["properties"]["status"]["enum"]:
            raise AgentFailed("Claude Code's answer does not match the stage's result format.", False, cost, session)
        return answer, session, cost

    def asked(answer, session, cost):
        return {"status": "needs_input", "summary": str(answer.get("summary") or "The agent has questions.")[:4000],
                "questions": [q[:2000] for q in (answer.get("questions") or [])][:30] or ["(no question given)"],
                "session_id": session, "cost_usd": cost}

    # ------------------------------------------------------------ Gate 2 and the pull request

    def check_env(series):
        """Where the Gate 2 checks of this series run: its sandbox (ODOO_CHECK_URL for 20.0, ODOO_CHECK_URL_16 for
        16.0), or here when this image's own series has none (development only)."""
        url = os.environ.get(ODOO_VERSIONS[series]["check_url_env"])
        if url:
            return {"ODOO_CHECK_URL": url, "ODOO_SERIES": series}
        env = {k: os.environ[k] for k in ("ODOO_TEST_DB_HOST", "ODOO_TEST_DB_USER") if os.environ.get(k)}
        if h.db_password():
            env["PGPASSWORD"] = h.db_password()
        return {**env, "ODOO_SERIES": series}

    def check_script(job, f, label, *more):
        """Runs adapters/odoo/check.py for the runner. Returns what it printed."""
        env = {**h.base_env(), **check_env(f["series"])}
        argv = ["python3", CHECK_SCRIPT, "--repo", "repo", "--module", f["module"], "--ts", "report/ts_approved.md",
                "--base", f"origin/{f['base']}", "--report", f"report/check-{label}.log", "--facts", *more]
        code, out, err = h.run_process(job, argv, env, CHECK_SECONDS, cwd=f["ws"])
        try:
            data = json.loads(out.strip().splitlines()[-1])
            data["checks"]
            return data
        except (ValueError, IndexError, KeyError, TypeError):
            raise h.StageError(f"The Gate 2 checks did not run: {(err or out).strip()[-400:]}")

    def run_checks(job, f, label, explained=None):
        """The Gate 2 checks on the work as it is now, "test_first" included. Returns (checks, files changed); the proof they
        belong to is in f["proof"], for keep_proof."""
        data = check_script(job, f, label)
        f["oca_used"] = (data.get("oca") or {}).get("dependencies") or []
        f["enterprise_used"] = (data.get("enterprise") or {}).get("dependencies") or []
        judged = data.get("licenses")
        f["licenses"] = None if not isinstance(judged, dict) else [
            *licences.changed(f["module"], state(f["ws"]).get("license", ""), str(judged.get("own", ""))[:60]), *licence_findings(judged.get("found"))]
        f["odoo_release"] = data.get("odoo") or ""
        if f["odoo_release"] and not f["odoo_release"].startswith(f["series"]):     # never a wrong sandbox, silently
            raise h.StageError(f"The Gate 2 checks for this Odoo {f['series']} client ran on Odoo "
                             f"{f['odoo_release']}: the runner's sandbox settings are wrong ({ODOO_VERSIONS[f['series']]['check_url_env']}).")
        data["checks"]["test_first"], f["proof"] = judge_proof(job, f, data, label, explained or {})
        return data["checks"], data.get("files_changed", [])

    # ------------------------------------------------------------ test-first (adapters/odoo/check.py --before)

    def test_files(f):
        """All that the tests step may change, as Git names it."""
        return [f"{f['module']}/tests/", f"{f['module']}/__manifest__.py", f"{f['module']}/__init__.py"]

    def first_command(f, before, ids):
        return (f"python3 {CHECK_SCRIPT} --repo repo --module {f['module']} --ts report/ts_approved.md --base origin/{f['base']} "
                f"--report report/check-first.log --before {before}" + (f" --criteria {','.join(ids)}" if ids else ""))

    def proof_state(f):
        return state(f["ws"]).get("test_first") or []

    def keep_proof(f, rounds):
        state(f["ws"], test_first=rounds)

    def built_before(job, f):
        """Whether a build of this run had passed Gate 2 before the test-first proof existed: None, or how many change requests
        were built then. Only the runner's own job files say so (a passed build without the check "test_first"); nothing in the
        repository or missing from run.json does."""
        kept = state(f["ws"]).get("built_before")
        if kept is not None:
            return kept
        built = None
        for path in glob.glob(os.path.join(glob.escape(h.JOBS_DIR), glob.escape(job["request"]["run_id"]) + "-build-*.json")):
            try:
                with open(path, encoding="utf-8") as fh:
                    old = json.load(fh)
                result, req = old.get("result") or {}, old["request"]
                if (req["run_id"] == job["request"]["run_id"] and req["stage"] == "build" and not req.get("simulate")
                        and result.get("status") == "done" and result.get("checks") and "test_first" not in result["checks"]):
                    built = max(built or 0, len(change_requests(req.get("input") or {})))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
        if built is not None:
            state(f["ws"], built_before=built)               # the job files are deleted after 30 days
        return built

    def due_round(job, f, inp):
        """What still needs its tests, or None: the criteria of the approved spec at the first build, later the change requests of
        Gates 3 and 4 that came since. {"ids": [] for the spec, or ["CR-1"], "before": the commit without the change}"""
        rounds, old = proof_state(f), built_before(job, f)
        head = git(job, f["repo"], "rev-parse", "HEAD")
        if not any(not r["ids"] for r in rounds) and old is None:
            return {"ids": [], "before": git(job, f["repo"], "merge-base", f"origin/{f['base']}", "HEAD")}
        known = {i for r in rounds for i in r["ids"]} | {f"CR-{n}" for n in range(1, (old or 0) + 1)}
        new = [f"CR-{n}" for n in range(1, len(change_requests(inp)) + 1) if f"CR-{n}" not in known]
        return {"ids": new, "before": head} if new else None

    def finish_tests_push(job, f):
        """The proof is kept just before its tests are pushed. When the runner was stopped in between, the tests are pushed now;
        when that is no longer possible, the proof is dropped and the tests step runs again."""
        rounds = proof_state(f)
        waiting = [r for r in rounds if r.get("pushed") is False]
        for r in waiting:
            head = git(job, f["repo"], "rev-parse", "HEAD")
            there = git(job, f["repo"], "rev-parse", "-q", "--verify", r["commit"] + "^{commit}", ok_codes=(0, 1, 128))
            if head != r["commit"]:
                parent = git(job, f["repo"], "rev-parse", r["commit"] + "~1", ok_codes=(0, 128)) if there else ""
                if not there or not (parent == head or (f.get("from_base") and is_ancestor(job, f, parent, f"origin/{f['base']}"))):
                    rounds.remove(r)
                    continue
                git(job, f["repo"], "reset", "-q", "--hard", r["commit"])
                push(job, f)
            r["pushed"] = True
        if waiting:
            keep_proof(f, rounds)

    def changed_since_head(job, f):
        """{path: fingerprint} of everything in the working copy that differs from the last commit, ignored files too (a client's
        .gitignore must not hide one), without compiled Python."""
        out = git(job, f["repo"], "diff", "-z", "--no-renames", "--name-only", "HEAD") + "\0" + git(
            job, f["repo"], "ls-files", "-z", "--others")
        found = {}
        for path in {p for p in out.split("\0") if p}:
            if "__pycache__/" in path or path.endswith((".pyc", ".pyo")):
                continue
            full = os.path.join(f["repo"], path)
            if os.path.islink(full):
                found[path] = "link " + os.readlink(full)
            elif os.path.isfile(full):
                with open(full, "rb") as fh:
                    found[path] = hashlib.sha256(fh.read()).hexdigest()
            else:
                found[path] = ""                    # deleted, or a folder that is a repository of its own
        return found

    def put_back(job, f, paths):
        """Undoes changes the tests step may not make: back to the last commit, and new files away."""
        root = os.path.realpath(f["repo"])
        for path in paths:
            full = os.path.join(root, path.rstrip("/"))
            if not (os.path.realpath(os.path.dirname(full)) + os.sep).startswith(root + os.sep):
                continue                            # behind a link that leads out of the repository: not ours to touch
            if os.path.isdir(full) and not os.path.islink(full):
                shutil.rmtree(full, ignore_errors=True)
            elif os.path.lexists(full):
                os.unlink(full)
            if git(job, f["repo"], "ls-tree", "--name-only", "HEAD", "--", path):
                git(job, f["repo"], "checkout", "-q", "HEAD", "--", path)

    def reasons_given(answer):
        """{criterion: reason} for what the agent says cannot have a test that fails first."""
        out = {}
        for item in answer.get("explained") or []:
            m = re.fullmatch(r"(AC|CR)[-_ ]?0*([1-9]\d*)", str((item or {}).get("id", "")).strip(), re.I)
            reason = re.sub(r"\s+", " ", str((item or {}).get("reason", ""))).strip()[:500]
            if m and len(reason) >= 10:
                out[f"{m[1].upper()}-{m[2]}"] = reason
        return out

    def round_result(data, explained):
        """What one run without the change proves: ({criterion: {"tests": {name: how it failed}} or {"explained": reason, "tests"}},
        what is missing). A criterion of the spec may only be explained when it has a new test that ran and passed already; a
        change request also when it has none (a label, a comment)."""
        if data.get("problem"):
            return {}, [f"the tests could not be judged: {data['problem']}"]
        proven, missing = {}, []
        for name, c in (data.get("criteria") or {}).items():
            of = lambda what: {t["test"]: str(t["how"])[:300] for t in c.get("tests") or [] if t["result"] == what}      # noqa: E731,B023
            if c["ok"]:
                proven[name] = {"tests": of("failed")}
            elif name in explained and (of("passed") or (name.startswith("CR-") and not c.get("tests"))):
                proven[name] = {"explained": explained[name], "tests": of("passed")}
            else:
                missing.append(f"{name}: {c['problem']}")
        return proven, missing if proven or missing else ["no criterion was judged"]

    def tests_step(job, f, inp, due, resume, attempt):
        """Step 1 of the build: the agent writes the tests, the runner proves that they fail without the change, then commits and
        pushes them. One round of corrections. Returns (result when the build ends here or None, session, reasons given)."""
        r = job["request"]
        ids, before = due["ids"], due["before"]
        what = ("Write tests for every acceptance criterion (AC-n) of report/ts_approved.md." if not ids else
                f"Write tests for {', '.join(ids)}: the change request{'s' if len(ids) > 1 else ''} with that number below. The tests of "
                "the acceptance criteria are there already; change one only when the request changes what it checks.")
        ask = (instructions(r["category"], "tests") + f"\n\n## What to test now\n\n{what}\n\nThe check without the change:\n    "
               + first_command(f, before, ids) + from_people(inp, "build")
               + (MERGED_BEFORE.format(base=f["base"]) if f.get("merged_tip") else ""))
        explained, missing, answer, session, cost = {}, [], {}, resume, None

        def stop_here(result):
            state(f["ws"], not_pushed=git(job, f["repo"], "rev-parse", "HEAD"))      # the next build goes on from these tests
            return result, session, explained
        for turn in (1, 2):
            were = changed_since_head(job, f)
            answer, session, cost = agent(job, "build", ask, f, session, only=[
                p + "**" if p.endswith("/") else p for p in test_files(f)])
            state(f["ws"], sessions={**state(f["ws"]).get("sessions", {}), "build": session})
            now = changed_since_head(job, f)
            stray = sorted(p for p in {**were, **now} if were.get(p) != now.get(p) and not (
                p.startswith(test_files(f)[0]) or p in test_files(f)[1:]))
            put_back(job, f, stray)
            if answer["status"] == "needs_input":
                return stop_here(asked(answer, session, cost))
            explained.update(reasons_given(answer))
            data = check_script(job, f, f"tests-{attempt}", "--before", before, *(["--criteria", ",".join(ids)] if ids else []))
            proven, missing = round_result(data, explained)
            if stray:
                missing.insert(0, f"this step changes only the module's tests/, __manifest__.py and __init__.py, but {len(stray)} other "
                                  f"file(s) changed and were put back: {', '.join(stray[:5])}")
            if not missing and not ids and all(c.get("explained") for c in proven.values()):
                if not state(f["ws"]).get("asked_nothing_new"):
                    state(f["ws"], asked_nothing_new=True)
                    return stop_here({"status": "needs_input", "session_id": session, "cost_usd": cost, "summary": (
                        "Every acceptance criterion is met already, before anything is built: no test fails on the client's system as it "
                        "is now."), "questions": [(
                            "Is there still something to build? All tests of the acceptance criteria pass without any change. "
                            + " ".join(f"{k}: {c['explained']}" for k, c in proven.items())
                            + " Say what is still missing, or confirm that the build should go on with these tests only.")[:2000]]})
            if not missing:
                done = {**due, "criteria": proven, "index": data.get("tests_index") or {}, "pushed": False}
                done["first"] = done["index"]
                message = f"{r['run_id']}: tests first ({', '.join(proven)}), before the code"[:200]
                try:
                    done["commit"] = commit(job, f, message, test_files(f)) or git(job, f["repo"], "rev-parse", "HEAD")
                except secret_scan.SecretFound as e:
                    missing = [f"{e}. Nothing was pushed to GitHub"]
                else:
                    keep_proof(f, [*proof_state(f), done])           # first: when the runner stops now, the next build pushes
                    push(job, f)
                    keep_proof(f, [*proof_state(f)[:-1], {**done, "pushed": True}])
                    h.log("tests_proven", run_id=r["run_id"], criteria=list(proven), commit=done["commit"],
                          explained=[k for k, c in proven.items() if c.get("explained")])
                    return None, session, explained
            h.log("tests_not_proven", run_id=r["run_id"], turn=turn, missing=missing[:10])
            ask = ("The runner has checked your tests. This is still missing:\n\n" + "\n".join(f"- {m}" for m in missing)
                   + "\n\nRepair the tests (still no code), and run the check without the change again. For a criterion whose test passes "
                   "already because the system does it today, give the reason in explained.")
        check = {"ok": False, "summary": ("No code was written yet: " + " / ".join(missing))[:1000]}
        return stop_here({
            "status": "failed", "summary": str(answer.get("summary", ""))[:4000], "checks": {"test_first": check}, "session_id": session,
            "cost_usd": cost, "report": (answer.get("report") or "")[:100000] or None,
            "details": {"module": f["module"], "attempt": attempt},
            "error": {"code": "stage_error", "retryable": False, "message": (
                f"Gate 2 checks failing: test_first. The tests do not show yet what is missing, so no code was written. {check['summary']}")[:4000]}})

    def judge_proof(job, f, data, label, explained):
        """The Gate 2 check "test_first" of the work as it is now: (check, the proof). Every criterion was proven before its code
        was written; a proven test that changed since, or shared code of the tests, is run without the change once more; and a
        proven test must have run now. Whether it passes now is the "tests" check."""
        rounds, notes, missing = proof_state(f), [], []
        if not any(not r["ids"] for r in rounds):
            if built_before(job, f) is None:
                return {"ok": False, "summary": "no proof that the tests of the acceptance criteria failed before the code was written"}, rounds
            notes.append("the acceptance criteria: not recorded (this run was built before the check existed)")
        index, ran, out = data.get("tests_index") or {}, data.get("tests_ran"), []
        for n, r in enumerate(rounds):
            mine = {t for c in r["criteria"].values() for t in c["tests"]}
            old, new = r["index"], index
            if old.get("shared") != new.get("shared") or any(old.get("tests", {}).get(t) != new.get("tests", {}).get(t) for t in mine):
                again = check_script(job, f, f"{label}-first-{n + 1}", "--before", r["before"],
                                     "--criteria", ",".join(r["criteria"]))
                reasons = {**{k: c["explained"] for k, c in r["criteria"].items() if c.get("explained")}, **explained}
                proven, gone = round_result(again, reasons)
                missing += gone
                r = {**r, "criteria": {k: proven.get(k, c) for k, c in r["criteria"].items()}, "index": r["index"] if gone else new}
            if ran is not None:
                missing += [f"{k}: its test {', '.join(sorted(c['tests']))} did not run" for k, c in r["criteria"].items()
                            if c["tests"] and not set(c["tests"]) & set(ran)]
            out.append(r)
        done = {k: c for r in out for k, c in r["criteria"].items()}
        if missing:
            return {"ok": False, "summary": ("not proven for the tests as they are now: " + " / ".join(missing))[:1000]}, rounds
        failed = [k for k, c in done.items() if not c.get("explained")]
        if failed:
            notes.insert(0, f"{', '.join(failed)}: a test failed before the code was written")
        notes += [f"{k} explained: {c['explained']}" for k, c in done.items() if c.get("explained")]
        return {"ok": True, "summary": "; ".join(notes)[:1000]}, out

    def proof_markdown(f):
        """The proof for the code reviewer: one row per criterion."""
        rounds = f.get("proof") or []
        rows = []
        for r in rounds:
            first, now = r["first"].get("tests", {}), r["index"].get("tests", {})
            for name, c in r["criteria"].items():
                later = [t for t in c["tests"] if first.get(t) != now.get(t)]
                changed = "no" if not later else "yes, and proved again: " + ", ".join(f"`{cell(t)}`" for t in later)
                how = f"**no failing test:** {cell(c['explained'], 500)}" if c.get("explained") else "; ".join(
                    dict.fromkeys(f"`{cell(x, 160).replace('`', chr(39))}`" for x in c["tests"].values()))
                rows.append(f"| {name} | {', '.join(f'`{cell(t)}`' for t in c['tests']) or '-'} | {how} | {changed} |")
        if not rows:
            return ""
        commits = ", ".join(f"`{r['commit'][:12]}`" for r in rounds)
        shared = any(r["first"].get("shared") != r["index"].get("shared") for r in rounds)
        return ("## Tests written first\n\nThe tests were committed before the code (" + commits + "), after the runner had seen them fail "
                "without it.\n\n| Criterion | Test | How it failed without the change | Test changed later |\n|---|---|---|---|\n"
                + "\n".join(rows) + "\n\n" + ("Code that the tests share (imports, preparation, helpers) also changed after that commit; the "
                                             "tests were proved again.\n\n" if shared else ""))

    def oca_details(f):
        """The OCA modules the change depends on (from the judged Gate 2 run), for the result and the pull request."""
        deps = [{k: str(d.get(k, "")) if k != "direct" else bool(d.get(k)) for k in ("module", "repo", "commit", "license", "direct")}
                for d in f.get("oca_used") or []]
        ent = [{"module": str(d.get("module", "")), "license": str(d.get("license", "")), "direct": bool(d.get("direct")),
                "commit": f.get("enterprise_commit", "")} for d in f.get("enterprise_used") or []]
        return {**({"oca_dependencies": deps[:200]} if deps else {}),
                **({"enterprise_dependencies": ent[:200]} if ent else {}),
                **({"license_warnings": f["licenses"]} if f.get("licenses") is not None else {}),
                **({"odoo": f["odoo_release"]} if f.get("odoo_release") else {})}

    def licence_findings(found):
        """The findings of licences.py as they came back from the sandbox, where code of the agent runs: only their own fields, as plain text."""
        return [{**{k: licences.plain(x.get(k, ""), n) for k, n in (("module", 100), ("license", 60), ("from", 120), ("own", 60), ("problem", 20), ("text", 700))},
                 "via": [str(v)[:100] for v in x.get("via") or []][:20], "before": x.get("before") is True}
                for x in (found if isinstance(found, list) else [])[:licences.MAX_FINDINGS] if isinstance(x, dict)]

    def planned_licences(f, answer, proposals):
        """What a draft means for licences, from the manifests of the modules it wants to depend on: (the module's licence, findings). The
        licence of a module that is there already comes from its manifest, a new one's from the draft. Each proposed OCA repository gets the
        findings that would come with it. ("", None) for an answer that names no dependencies."""
        module, there = str(answer.get("module", "")).strip(), None
        if MODULE_NAME.match(module) and os.path.isdir(os.path.join(f["repo"], module)):
            there = refs_sync.module_manifest(os.path.join(f["repo"], module))
        wanted = [str(d).strip() for d in answer.get("depends") or []]
        if not there and not wanted:
            return "", None
        own = licences.licence_of(there or answer)
        own = own if there or own in licences.KNOWN else ""
        already = (there or {}).get("depends")
        manifest = {"license": own, "depends": [*wanted, *(already if isinstance(already, list) else [])]}
        index = {name: {"source": "odoo", "data": {}} for name in os.listdir(os.path.join(f["source"], "addons"))}
        for source, folder in (("enterprise", f["enterprise"]), ("repo", f["repo"])):
            for name in os.listdir(folder) if folder else ():
                data = refs_sync.module_manifest(os.path.join(folder, name))
                if data is not None:
                    index.setdefault(name, {"source": source, "data": data})
        oca = lambda repo, modules: {name: {"source": "oca", "repo": repo, "data": data} for name, data in (modules or {}).items()}          # noqa: E731
        for repo, entry in f["oca_library"].items():
            index = {**oca(repo, entry.get("modules")), **index}
        found = licences.judge(module, manifest, index, there)
        named = {(x["module"], x["problem"]) for x in found}
        library = refs_sync.read_manifest(oca_library_path(f["series"]))["repos"] if proposals else {}
        for p in proposals:
            if p["verified"]:
                more = licences.judge(module, {"license": own, "depends": p["modules"]}, {**oca(p["repo"], (library.get(p["repo"]) or {}).get("modules")), **index})
                p["license_warnings"] = [x for x in more if (x["module"], x["problem"]) not in named]
        return own, found

    def oca_markdown(f):
        ent = f.get("enterprise_used") or []
        enterprise = ("## Odoo Enterprise dependencies\n\nThis module needs these Odoo Enterprise modules (Odoo "
                      f"{f['series']} Enterprise, checked at commit `{f.get('enterprise_commit', '')[:12]}`); the client's "
                      "Enterprise subscription covers them.\n\n| Module | How |\n|---|---|\n"
                      + "\n".join(f"| `{d['module']}` | {'direct' if d.get('direct') else 'needed by another dependency'} |"
                                  for d in ent) + "\n\n") if ent else ""
        deps = f.get("oca_used") or []
        if not deps:
            return enterprise
        rows = "\n".join(f"| `{d['module']}` | OCA/{d['repo']} | `{d.get('commit', '')[:12]}` | {d.get('license') or '?'}"
                         f"{' (check the licence terms)' if str(d.get('license', '')).startswith('AGPL') else ''} | "
                         f"{'direct' if d.get('direct') else 'needed by another dependency'} |" for d in deps)
        return ("## OCA dependencies\n\nProduction must have these OCA modules installed from the same commits before this "
                "module is installed.\n\n| Module | Repository | Commit | Licence | How |\n|---|---|---|---|---|\n"
                + rows + "\n\n") + enterprise

    def own_secrets(token):
        return [*token.used, *h.secret_values()]

    def without_secrets(token, *texts):
        """The texts as they may go to GitHub, followed by the number of secrets that were taken out."""
        try:
            cleaned, removed = secret_scan.clean_texts(texts, own_secrets(token))
        except secret_scan.ScanFailed as e:
            raise h.StageError(f"The secret scan could not run, so nothing was sent to GitHub: {e}")
        return (*cleaned, removed)

    def commit(job, f, message, paths=()):
        """Commits every change in the repo (or in these paths only). Returns the commit, or None. With a secret in it
        (SecretFound), or when the scan cannot run, nothing is committed."""
        there = [p for p in paths if git(job, f["repo"], "status", "--porcelain", "--", p)]
        if not (there if paths else git(job, f["repo"], "status", "--porcelain")):
            return None
        git(job, f["repo"], "add", "-A", *(["--", *there] if paths else []))
        try:            # what is staged is exactly what the commit, and so GitHub, gets
            found, _ = secret_scan.scan_change(f["repo"], f"origin/{f['base']}", staged=True, known=own_secrets(f["token"]))
        except secret_scan.ScanFailed as e:
            raise h.StageError(f"The secret scan could not run, so nothing was pushed to GitHub: {e}")
        if found["stop"]:
            h.log("secret_found", run_id=job["request"]["run_id"], where=secret_scan.places(found["stop"]))
            raise secret_scan.SecretFound(secret_scan.problem(found))
        git(job, f["repo"], "commit", "-q", "-m", without_secrets(f["token"], message)[0])
        return git(job, f["repo"], "rev-parse", "HEAD")

    def push(job, f):
        """Pushes the last commit to the run branch. A branch started again after its merge has a new history: its first push
        replaces the merged one, and only that one (the lease)."""
        lease = [f"--force-with-lease=refs/heads/{f['branch']}:{f['replaces']}"] if f.get("replaces") else []
        reached = {**(job.get("reached") or {}), "branch": f["branch"], "commit": git(job, f["repo"], "rev-parse", "HEAD")}
        f["token"]()                              # when GitHub gives none, or the run is stopped meanwhile, nothing was pushed for sure
        h.not_stopped(job)
        job["reached"] = {**reached, "push_unsure": True}       # what is on GitHub, should the run be stopped (app.stopped_result)
        git(job, f["repo"], "push", "-q", *lease, "origin", f"HEAD:refs/heads/{f['branch']}", token=f["token"])
        job["reached"] = {**reached, "push_unsure": False}
        f["replaces"] = None

    def commit_and_push(job, f, message):
        """Commits every change in the repo to the run branch and pushes it. Returns the commit, or None."""
        done = commit(job, f, message)
        if done:
            push(job, f)
        return done

    def is_ancestor(job, f, commit, ref):
        """Whether ref holds this commit already."""
        return git(job, f["repo"], "merge-base", commit, ref, ok_codes=(0, 1)) == commit

    def merged_already(job, f, tip):
        """Whether everything on the run branch is in the base branch: merged with its commits, or squashed or rebased
        into others (then only GitHub knows, from the pull request that ended at exactly this commit)."""
        if is_ancestor(job, f, tip, f"origin/{f['base']}"):
            return True
        owner = f["code_repo"].split("/")[0]
        status, prs = github(job, "GET", f"/repos/{f['code_repo']}/pulls?state=closed&head={owner}:{f['branch']}&per_page=100",
                             token=f["token"])
        if status != 200 or not isinstance(prs, list):
            raise h.GitHubError(f"GitHub did not list the pull requests of {f['branch']} (HTTP {status})")
        return any(pr.get("merged_at") and pr["head"]["sha"] == tip and pr["base"]["ref"] == f["base"] for pr in prs)

    def checkout_run_branch(job, f, create):
        """The run branch as GitHub has it. For a build (create) also a new one, and one started again from the base branch
        when its pull request was merged (a repair after a failed UAT): after a squash merge the old branch could never
        be merged again. When the secret scan stopped the last build, that build's files are kept: they are nowhere else,
        and the agent goes on from them."""
        exists = bool(git(job, f["repo"], "ls-remote", "--heads", "origin", f["branch"], token=f["token"]))
        if exists:
            git(job, f["repo"], "fetch", "-q", "origin", f"+{f['branch']}:refs/remotes/origin/{f['branch']}", token=f["token"])
        head = git(job, f["repo"], "rev-parse", "HEAD")
        f["from_base"] = not exists                    # nothing of the run on GitHub that is not in the base branch
        tip = git(job, f["repo"], "rev-parse", f"origin/{f['branch']}") if exists else None
        if create and exists and merged_already(job, f, tip):
            f["merged_tip"] = f["replaces"] = tip
            f["from_base"] = True
        if (create and state(f["ws"]).get("not_pushed") == head
                and (not exists or tip == head or (f.get("merged_tip") and is_ancestor(job, f, head, f"origin/{f['base']}")))):
            git(job, f["repo"], "reset", "-q")
            return
        # anything else an earlier stage left behind does not come along
        git(job, f["repo"], "reset", "-q", "--hard")
        git(job, f["repo"], "clean", "-q", "-fd")
        if exists and not f.get("merged_tip"):
            git(job, f["repo"], "checkout", "-q", "-B", f["branch"], f"origin/{f['branch']}")
        elif create:
            git(job, f["repo"], "checkout", "-q", "-B", f["branch"], f"origin/{f['base']}")
        else:
            raise h.StageError(f"Branch {f['branch']} is not in {f['code_repo']}: the build did not push it.")
        git(job, f["repo"], "clean", "-q", "-fd")

    def changed_files(job, f):
        fork = git(job, f["repo"], "merge-base", f"origin/{f['base']}", "HEAD")
        files = set(git(job, f["repo"], "diff", "--name-only", fork).split())
        files |= set(git(job, f["repo"], "ls-files", "--others", "--exclude-standard").split())
        return sorted(files)

    def checks_table(checks):
        rows = "\n".join(f"| {k.replace('_', ' ')} | {'passed' if c['ok'] else '**failed**'} | {c['summary']} |"
                         for k, c in checks.items())
        return "| Check | Result | Details |\n|---|---|---|\n" + rows

    def open_pull_request(job, f, summary, checks, review_report):
        r = job["request"]
        owner = f["code_repo"].split("/")[0]
        ts = ""
        path = os.path.join(f["ws"], "report", "ts_approved.md")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                ts = fh.read()
        # before the texts are shortened: half a secret is no longer recognised
        ts, summary, review_report, removed = without_secrets(f["token"], ts, summary, review_report)
        body = (f"**Run {r['run_id']}** · {r['project']} · client {r['client']} · category {r['category']}\n\n"
                f"{summary}\n\n## Gate 2: automated checks\n\n{checks_table(checks)}\n\n{traceability.markdown(f.get('traced') or [])}{proof_markdown(f)}"
                f"{oca_markdown(f)}{licences.markdown(f.get('licenses') or [])}"
                f"## AI review\n\n{review_report or 'No findings.'}\n\n{checklist.markdown(*f.get('reviewed') or ([], []))}"
                f"<details><summary>Technical specification (approved at Gate 1)</summary>\n\n{ts[:40000]}\n\n</details>\n\n"
                "---\nOpened by the code-automation runner. Review here, as a developer other than the requester: "
                "**Approve** in a review, then **Merge**; or **Request changes**. That decides Gate 3 of the run. A commit "
                "added to this branch after the checks, or a merge without an approval, is reported to the admins.")
        title, body, more = without_secrets(f["token"], f"[{r['run_id']}] {r['project']}", body)
        if removed + more:
            h.log("secret_removed", run_id=r["run_id"], where="pull request", count=removed + more)
        title, body = title[:250], body[:65000]

        def update_open_one():
            """Updates the branch's open pull request. None when there is none."""
            status, prs = github(job, "GET", f"/repos/{f['code_repo']}/pulls?state=open&head={owner}:{f['branch']}",
                                 token=f["token"])
            if status != 200 or not prs:
                return None
            return github(job, "PATCH", f"/repos/{f['code_repo']}/pulls/{prs[0]['number']}", token=f["token"],
                          body={"title": title, "body": body})

        status, pr = update_open_one() or github(
            job, "POST", f"/repos/{f['code_repo']}/pulls", token=f["token"],
            body={"title": title, "head": f["branch"], "base": f["base"], "body": body})
        if status == 422:               # it exists already: an earlier try opened it, and only GitHub's answer was lost
            status, pr = update_open_one() or (status, pr)
        if status not in (200, 201):
            raise h.StageError(f"GitHub did not open the pull request (HTTP {status}): {pr.get('message', '')} "
                               f"{json.dumps(pr.get('errors', ''))[:300]}")
        opened = {"url": pr["html_url"], "number": pr["number"]}
        job["reached"] = {**(job.get("reached") or {"branch": f["branch"]}), "pull_request": opened}
        return opened

    # ------------------------------------------------------------ the stages

    def guarded(stage_fn):
        """Turns the stage's own failures into contract results that keep what the agent cost."""
        def run(job):
            try:
                h.not_stopped(job)
                return stage_fn(job)
            except AgentFailed as e:
                result = h.failure("stage_error", str(e), e.retryable)
                result.update(cost_usd=e.cost, session_id=e.session)
                return result
            except OcaUnavailable as e:
                return h.failure("stage_error", str(e), e.retryable)
            except h.GitHubNotSetUp as e:
                raise h.StageError(f"The GitHub App is not set up on this runner: {e}")
            except h.GitHubError as e:
                return h.failure("stage_error", f"GitHub could not be used: {e}", True)
        return run

    def wrong_standard_tests(f, answer):
        """What is wrong with the standard tests a draft names (adapters/odoo/regression.py). Read from the source; nothing is run."""
        if answer["status"] != "done":
            return []
        named, problem = regression.named_standard_tests(str(answer.get("ts_draft") or ""))
        roots = [os.path.join(f["source"], "addons"), f["enterprise"]]
        return [problem] if problem else [w for w in (regression.not_there(roots, x) for x in named) if w]

    def requirements_of(r, answer):
        """(rows, problems) of the list of requirements that came with a draft (traceability.py). A problem that stays does not stop the run,
        as Gate 1 shows it to the person who decides."""
        if answer["status"] != "done":
            return [], []
        return traceability.read(answer.get("requirements"), str(answer.get("ts_draft") or ""), bool(r.get("documents")))

    def playbook_of(r, f, answer):
        """(rows, problems) of the playbook checklist (checklist.py), of a draft and of questions: a point that is forgotten is best asked together
        with the others. As with the requirements, a problem that stays does not stop the run. While the category is open, the agent's suggestion
        says which guide counts."""
        category = r["category"] if r["category"] in CATEGORIES else (answer.get("category") or {}).get("value")
        asks = answer["status"] == "needs_input" or bool(state(f["ws"]).get("asked"))
        return checklist.read(answer.get("playbook"), f["points"]["domain"] + f["points"].get(category, []), asks)

    def module_there(f, name):
        """Does the client's base branch have this module already?"""
        return os.path.isfile(os.path.join(f["repo"], name, "__manifest__.py"))

    def name_taken(f, name):
        """Why the run's module cannot have this name, or "". A module the client's own repository has is fine: the run changes it."""
        if keyword.iskeyword(name):
            return f"{name} is a word of the Python language, so Odoo could not load the module"
        for what, folder in ((f"a module of standard Odoo {f['series']}", os.path.join(f["source"], "addons")),
                             (f"a module of Odoo Enterprise {f['series']}", enterprise_addons(f["series"]))):
            if os.path.isdir(os.path.join(folder, name)):
                return f"{name} is {what}"
        if module_there(f, name):
            return ""
        if os.path.lexists(os.path.join(f["repo"], name)):
            return f"the client's repository has something else called {name}, which is not an Odoo module"
        repo = next((repo for repo, entry in f["oca_library"].items() if name in (entry.get("modules") or {})), "")
        if repo:
            return f"{name} is a module of OCA/{repo}, which the client runs"
        known = (f["map"] or {}).get("names") or {}
        return (f"{name} is a module of the client's system already (release {f['map']['release']}, from {known[name] or 'an unknown place'}), but it is not in "
                "the client's code repository, so this run cannot change it and a new module of that name would replace it") if name in known else ""

    def name_section(f, asked):
        """What the agent is told when the requester asked for a module name. Without one the prompt is as it always was."""
        return (f"\n\n## The module's name\n\nThe requester asked for the module name `{asked}`. Return exactly this name in the field `module`, and use it in "
                "the specification. It counts more than the rules for module names above and in the client's memory; every other name (models, "
                "fields, groups) follows the rules as usual.\n"
                + (f"- The client's repository has this module already (repo/{asked}/): the change is made in it. Say so in the summary.\n" if module_there(f, asked) else
                   "- The client's repository has no module of this name, so it is a new one.\n")
                + "- When the documents ask for a change in another module that the client has already, do not guess which one is meant: ask "
                  "(status \"needs_input\").\n"
                  "- When a person names another module in an answer, a change request or a note, that later decision counts: use that name, and say in "
                  "`module_reason`, in one sentence, who asked for it and where. Otherwise leave `module_reason` out.")

    def wrong_name(r, f, answer):
        """What is wrong with the module name of a draft when the requester asked for one, or "". Another name is right only when a person
        asked for it later: then the draft says so, and Gate 1 shows it."""
        asked = r.get("module_name")
        if not asked or answer["status"] != "done":
            return ""
        name, inp = str(answer.get("module", "")).strip(), r.get("input") or {}
        if name != asked:
            if not (inp.get("answers") or inp.get("feedback") or inp.get("notes")):
                return f"The requester asked for the module name `{asked}`, but your draft names the module `{name}`. Use `{asked}`, in the field `module` and in the specification."
            if not str(answer.get("module_reason") or "").strip() and name != (state(f["ws"]).get("module_change") or {}).get("name"):
                return (f"The requester asked for the module name `{asked}`, but your draft names the module `{name}`. Use `{asked}`, unless a person named another "
                        "module in an answer, a change request or a note: then say who and where in the field `module_reason`.")
            taken = name_taken(f, name) if MODULE_NAME.match(name) else f"{name} is not a valid module name"
            if taken:
                return f"The module cannot be named `{name}`: {taken}. Ask the person for another name (status \"needs_input\")."
        if not re.search(rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])", str(answer.get("ts_draft") or "")):
            return f"The specification does not name the module `{name}`. Name it there too: people approve the text."
        return ""

    def reviewed_of(r, f, answer):
        """(rows, problems) of the reviewer's answers to the playbook checklist (checklist.py)."""
        if answer["status"] != "done":
            return [], []
        return checklist.reviewed(answer.get("playbook"), f["points"]["domain"] + f["points"].get(r["category"], []),
                                  lambda named: traceability.existing(named, f["repo"], f["module"]))

    def person_checks(answer):
        """What the reviewer says only a person can check, for Gate 4: {"person_checks": [text]}. {} when it gave no list, which is not the same as
        an empty one (nothing to check)."""
        given = answer.get("person_checks")
        if not isinstance(given, list):
            return {}
        texts = [" ".join(x.split())[:500] for x in given if isinstance(x, str)]
        return {"person_checks": [x for x in dict.fromkeys(texts) if x][:MAX_PERSON_CHECKS]}

    def analyse(job):
        r = job["request"]
        inp = r.get("input") or {}
        f = prepare(job, {"contents": "read"})
        git(job, f["repo"], "checkout", "-q", "--detach", f"origin/{f['base']}")     # the base branch as it is now
        wanted = r.get("module_name") or ""
        taken = name_taken(f, wanted) if wanted else ""
        if taken:                      # before Claude is called: nothing is spent
            raise AgentFailed(f"The module name you asked for cannot be used: {taken}. Nothing was built and nothing was spent. Start a new run with "
                              "another name, or leave the field empty: then the agent chooses one.", False)
        st = state(f["ws"])
        resume = st.get("sessions", {}).get("analyse") if (inp.get("answers") or inp.get("feedback")) else None
        # the number Gate 1 and Google Drive show for this draft (rounds that only asked questions do not count)
        version = len(glob.glob(os.path.join(f["ws"], "report", "ts_draft_v*.md"))) + 1
        number = (f"\n\n## Draft number\n\nA draft you return now is draft v{version}. Where the specification or the "
                  f"summary names its version, write v{version}.")
        answer, session, cost = agent(job, "analyse", instructions(r["category"], "analyse") + from_people(inp, "analyse")
                                      + (name_section(f, wanted) if wanted else "") + number, f, resume)
        state(f["ws"], sessions={**st.get("sessions", {}), "analyse": session})
        wrong, (rows, untraced), misnamed = wrong_standard_tests(f, answer), requirements_of(r, answer), wrong_name(r, f, answer)
        points, unsettled = playbook_of(r, f, answer)
        if wrong or untraced or misnamed or unsettled:          # found now, and not by Gate 2 or a person after the spec was approved. One round of corrections
            h.log("draft_corrections", run_id=r["run_id"], standard_tests=wrong[:10], requirements=untraced[:10], playbook=unsettled[:10], **({"module": misnamed} if misnamed else {}))
            listed = lambda items: "\n".join(f"- {x}" for x in items)      # noqa: E731
            answer, session, cost = agent(job, "analyse", "\n\n".join([
                *([misnamed] if misnamed else []),
                *(["The line \"Standard tests:\" of your draft names tests that Gate 2 cannot run:\n\n" + listed(wrong)
                   + "\n\nLook in the Odoo source for ones that exist, or write none with the reason."] if wrong else []),
                *(["The list of requirements (the field requirements) and the acceptance criteria of your draft do not fit together:\n\n"
                   + listed(untraced) + "\n\nCorrect the list. When a criterion is missing, add it to the draft too."] if untraced else []),
                *(["The playbook checklist (the field playbook) is not complete:\n\n" + listed(unsettled)
                   + "\n\nSettle each of these points, and correct the list. What the documents, the code and earlier answers do not say, and what changes "
                   + ("the design, is one more question: add it to your questions." if answer["status"] == "needs_input" else
                      "the design, is a question for a person: then return status \"needs_input\" with it. Otherwise say in the draft what you decided.")]
                  if unsettled else []),
                "Return the whole answer again, the " + ("questions" if answer["status"] == "needs_input" else "draft") + " included, and change nothing else."]), f, session)
            state(f["ws"], sessions={**st.get("sessions", {}), "analyse": session})
            wrong, (rows, untraced), misnamed = wrong_standard_tests(f, answer), requirements_of(r, answer), wrong_name(r, f, answer)
            points, unsettled = playbook_of(r, f, answer)
            if misnamed:
                raise AgentFailed(f"The draft still does not have the right module name. {misnamed}"[:1500], True, cost, session)
            if wrong:
                raise AgentFailed("The draft still names standard Odoo tests that cannot be run: " + "; ".join(wrong)[:1500], True, cost, session)
        if answer["status"] == "needs_input":
            state(f["ws"], asked=True)
            return asked(answer, session, cost)
        module, draft = str(answer.get("module", "")).strip(), str(answer.get("ts_draft", "")).strip()
        if not MODULE_NAME.match(module) or not draft:
            raise AgentFailed(f"The draft is incomplete: module {module!r} is not a valid module name, or the "
                              "technical spec is empty.", True, cost, session)
        draft = checklist.with_section(traceability.with_section(draft, rows), points)
        with open(os.path.join(f["ws"], "report", f"ts_draft_v{version}.md"), "w", encoding="utf-8") as fh:
            fh.write(draft)
        category = answer.get("category") or {}
        proposals = verify_proposals(job, answer.get("oca_proposals") or [], f["oca"], f["series"])
        licence, licence_warnings = planned_licences(f, answer, proposals)
        # another name than the one asked for: who wanted it. Kept, so that a later draft does not have to say it again
        change = None if not wanted or module == wanted else {"name": module, "reason": str(answer.get("module_reason") or "").strip()[:500]
                                                           or (st.get("module_change") or {}).get("reason", "")}
        state(f["ws"], module=module, requirements=rows, license=licence, module_change=change)
        oca = ({"oca": {"repos": [{"repo": n, "commit": e.get("commit", "")} for n, e in f["oca_library"].items()],
                        "proposals": proposals}} if f["oca"] or proposals else {})
        return {"status": "done", "summary": answer["summary"], "session_id": session, "cost_usd": cost,
                "details": {**oca, "module": module, "ts_draft": draft[:400000],
                            **({"module_name": {"asked": wanted, "exists": module_there(f, module), "reason": (change or {}).get("reason", "")}} if wanted else {}),
                            "acceptance_criteria": [str(a) for a in answer.get("acceptance_criteria") or []][:100],
                            **({"license": licence, "license_warnings": licence_warnings} if licence_warnings is not None else {}),
                            **({"requirements": rows} if rows or untraced else {}),
                            **({"requirements_problems": untraced} if untraced else {}),
                            **({"playbook": points} if points or unsettled else {}),
                            **({"playbook_problems": unsettled} if unsettled else {}),
                            **({"glossary": f["glossary"]} if f["glossary"] else {}),
                            "documents": [{k: d.get(k) for k in ("kind", "name", "bytes", "sha256")}
                                          for d in r.get("documents") or []],
                            "category": {"value": category.get("value") if category.get("value") in CATEGORIES
                                         else r["category"] if r["category"] in CATEGORIES else "enhancement",
                                         "reason": str(category.get("reason", ""))[:1000]}}}

    def build(job):
        r = job["request"]
        inp = r.get("input") or {}
        f = prepare(job, {"contents": "write", "pull_requests": "read"})
        if not f["module"]:
            raise h.StageError("No module name from the analyse stage of this run (run.json): run analyse first.")
        approved = os.path.join(f["ws"], "report", "ts_approved.md")
        if not os.path.exists(approved):
            drafts = sorted(glob.glob(os.path.join(f["ws"], "report", "ts_draft_v*.md")),
                            key=lambda p: int(re.search(r"v(\d+)\.md$", p).group(1)))
            if not drafts:
                raise h.StageError("No technical spec draft in this run's workspace: run analyse first.")
            shutil.copyfile(drafts[-1], approved)
        checkout_run_branch(job, f, create=True)
        finish_tests_push(job, f)
        st = state(f["ws"])
        # the build goes on from its own earlier session (a retry, a change request), the first one from analyse's
        resume = st.get("sessions", {}).get("build") or inp.get("resume_session")
        attempt = st.get("builds", 0) + 1
        state(f["ws"], builds=attempt)
        explained, due = {}, due_round(job, f, inp)
        if due:
            ended, resume, explained = tests_step(job, f, inp, due, resume, attempt)
            if ended:
                return ended
        proofs = "\n".join(f"    {first_command(f, x['before'], [] if not x['ids'] else x['ids'])}" for x in proof_state(f))
        answer, session, cost = agent(job, "build", instructions(r["category"], "build") + (
            f"\n\n## The check of the tests without the change\n\nThe tests are committed. If you change one, run:\n{proofs}" if proofs else "")
            + from_people(inp, "build") + (MERGED_BEFORE.format(base=f["base"]) if f.get("merged_tip") and not due else ""), f, resume)
        state(f["ws"], sessions={**state(f["ws"]).get("sessions", {}), "build": session})
        if answer["status"] == "needs_input":
            return asked(answer, session, cost)
        checks, _ = run_checks(job, f, f"build-{attempt}", {**explained, **reasons_given(answer)})
        if checks["test_first"]["ok"]:
            keep_proof(f, f["proof"])
        files = changed_files(job, f)
        if not files:
            raise AgentFailed("The agent changed no file, so there is nothing to check or review.", False, cost, session)
        passed = all(c["ok"] for c in checks.values())
        message = f"{r['run_id']}: {r['project']} (build {attempt}{', Gate 2 passed' if passed else ', Gate 2 failing'})"
        where = {"branch": f["branch"]}
        try:
            where["commit"] = commit_and_push(job, f, message) or git(job, f["repo"], "rev-parse", "HEAD")
        except secret_scan.SecretFound as e:
            checks["secrets"] = {"ok": False, "summary": f"{e}. The code was not pushed to GitHub."[:1000]}
            passed, where = False, {}           # no branch or commit to look at: this build never left the runner
            state(f["ws"], not_pushed=git(job, f["repo"], "rev-parse", "HEAD"))         # the next build goes on from its files
        result = {"status": "done" if passed else "failed", "summary": answer["summary"][:4000], **where,
                  "files_changed": files[:500], "checks": checks, "session_id": session,
                  "cost_usd": cost, "report": (answer.get("report") or "")[:100000] or None,
                  "details": {"module": f["module"], "attempt": attempt, **oca_details(f)}}
        if not passed:
            failing = ", ".join(k for k, c in checks.items() if not c["ok"])
            result["error"] = {"code": "stage_error", "retryable": False,
                               "message": f"Gate 2 checks failing: {failing}. {answer['summary']}"[:4000]}
        return result

    def review(job):
        r = job["request"]
        inp = r.get("input") or {}
        f = prepare(job, {"contents": "write", "pull_requests": "write"})
        checkout_run_branch(job, f, create=False)
        reasons = [f"- {k}: {c['explained']}" for x in proof_state(f) for k, c in x["criteria"].items() if c.get("explained")]
        answer, session, cost = agent(job, "review", instructions(r["category"], "review") + from_people(inp, "review") + (
            "\n\n## No test that failed first\n\nThe build gave these reasons. Say in your report whether each one is right:\n\n"
            + "\n".join(reasons) if reasons else ""), f)
        points, unsettled = reviewed_of(r, f, answer)
        if unsettled:                                   # one round of corrections, before the checks run on what the reviewer leaves behind
            h.log("review_corrections", run_id=r["run_id"], playbook=unsettled[:10])
            answer, session, cost = agent(job, "review", "\n\n".join([
                "The playbook checklist (the field playbook) of your review is not complete:", "\n".join(f"- {x}" for x in unsettled),
                "Look at the code for each of these points, and correct the list. When the code does not follow a point, repair it as the review asks, or say "
                "\"open\" with the reason.", "Return the whole answer again, report and code included, and change nothing else in them."]), f, session)
            points, unsettled = reviewed_of(r, f, answer)
        if answer["status"] == "needs_input":
            return asked(answer, session, cost)
        report = (answer.get("report") or "").strip()
        attempt = state(f["ws"]).get("reviews", 0) + 1
        state(f["ws"], reviews=attempt)
        checks, _ = run_checks(job, f, f"review-{attempt}")
        kept = None                    # the reviewer's own changes: None (none), True (committed), False (dropped)
        if git(job, f["repo"], "status", "--porcelain"):
            kept = all(c["ok"] for c in checks.values())
            if kept:
                try:
                    commit_and_push(job, f, f"{r['run_id']}: review fixes")
                except secret_scan.SecretFound as e:
                    kept, checks["secrets"] = False, {"ok": False, "summary": str(e)[:1000]}
            if not kept:
                git(job, f["repo"], "reset", "-q", "--hard")
                git(job, f["repo"], "clean", "-q", "-fd")
                failing = ", ".join(k for k, c in checks.items() if not c["ok"])
                report += (f"\n\n**Note:** the reviewer's own fixes made Gate 2 fail ({failing}), so they were not kept. "
                           "The findings above that say fixed are therefore still open.")
                checks, _ = run_checks(job, f, f"review-{attempt}-kept")
        if checks["test_first"]["ok"]:
            keep_proof(f, f["proof"])
        proof = {k: c for x in f.get("proof") or [] for k, c in x["criteria"].items()}
        f["traced"] = traceability.complete(state(f["ws"]).get("requirements") or [], proof,
                                            traceability.places(answer.get("code"), f["repo"], f["module"]))
        if kept is False and points:                    # the reviewer's fixes are gone, so its answers are about code that is not there
            unsettled = ["the reviewer's own fixes were not kept, so answers that rest on them are no longer right", *unsettled]
            for x in points:
                x["code"] = traceability.existing(x["code"], f["repo"], f["module"])
        f["reviewed"] = points, unsettled
        pr = open_pull_request(job, f, answer["summary"], checks, report)
        used = oca_details(f)                      # the retro names them for the deployment
        state(f["ws"], needs={"oca": used.get("oca_dependencies", []), "enterprise": used.get("enterprise_dependencies", [])})
        details = {**used, **({"traceability": f["traced"]} if f["traced"] else {}), **({"playbook": points} if points or unsettled else {}),
                   **({"playbook_problems": unsettled} if unsettled else {}), **person_checks(answer)}
        done = {None: "", True: "The runner committed the reviewer's fixes. ",
                False: "The reviewer's fixes broke Gate 2, so the runner did not keep them. "}[kept]
        return {"status": "done", "summary": f"{answer['summary']} {done}Pull request #{pr['number']} is open."[:4000],
                "branch": f["branch"], "commit": git(job, f["repo"], "rev-parse", "HEAD"), "pull_request": pr,
                "files_changed": changed_files(job, f)[:500], "checks": checks, "report": report[:100000] or None,
                "session_id": session, "cost_usd": cost, **({"details": details} if details else {})}

    def module_at(job, f, commit):
        """The module as it is in this commit of the client's repository: (deployment.look, whether its folder is there)."""
        folder = f["module"] + "/"
        names = {n[len(folder):] for n in git(job, f["repo"], "ls-tree", "-r", "-z", "--name-only", commit, "--", folder).split("\0") if n}
        return deployment.look(f["module"], names, lambda name: git(job, f["repo"], "show", f"{commit}:{folder}{name}")), bool(names)

    def deployment_text(job, f):
        """What a person needs to bring the merged change to production (deployment.markdown). The state before the run is the one its first
        build started from, so that a repair after a failed UAT counts from there too. "" when the module is not in the base branch, or when
        this cannot be read: information only."""
        try:
            now = module_at(job, f, "HEAD")[0] if MODULE_NAME.match(f["module"] or "") else None
            if not now:
                return ""
            before = next((str(x.get("before") or "") for x in proof_state(f) if not x["ids"]), "")
            known = bool(re.fullmatch(r"[0-9a-f]{40,64}", before)
                         and git(job, f["repo"], "rev-parse", "-q", "--verify", before + "^{commit}", ok_codes=(0, 1, 128)))
            was, there = module_at(job, f, before) if known else (None, False)
            known = known and (was is not None or not there)               # a module that cannot be read is not a new one
            needs = state(f["ws"]).get("needs") or ({} if f["oca"] else {"oca": []})
            oca = needs.get("oca")
            packages = [{"requirement": p["requirement"], "module": d["module"]} for d in oca or []
                        for p in (f["oca_library"].get(d["repo"]) or {}).get("python_packages") or [] if d["module"] in p["modules"]]
            return deployment.markdown(f["module"], now, was, known, oca=oca, enterprise=needs.get("enterprise") or [], packages=packages)
        except (h.StageError, OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            h.log("deployment_not_known", run_id=job["request"]["run_id"], error=str(e)[-300:])
            return ""

    def retro(job):
        r = job["request"]
        inp = r.get("input") or {}
        f = prepare(job, {"contents": "read"})
        git(job, f["repo"], "checkout", "-q", "--detach", f"origin/{f['base']}")
        to_deploy = deployment_text(job, f)
        answer, session, cost = agent(job, "retro", instructions(r["category"], "retro") + from_people(inp, "retro"), f)
        if answer["status"] == "needs_input":
            return asked(answer, session, cost)
        seen, candidates = set(), []
        for c in answer.get("memory_candidates") or []:
            cid = re.sub(r"[^A-Za-z0-9-]", "", str(c.get("id", "")))[:20] or f"M{len(candidates) + 1}"
            if cid in seen or not str(c.get("statement", "")).strip():
                continue
            seen.add(cid)
            candidates.append({"id": cid, "statement": str(c["statement"]).strip()[:2000],
                               "evidence": str(c.get("evidence", ""))[:2000],
                               "level": lesson_level(c.get("level")), "sensitive": bool(c.get("sensitive"))})
        asbuilt = str(answer.get("ts_asbuilt", "")).strip()
        if asbuilt:
            with open(os.path.join(f["ws"], "report", "ts_asbuilt.md"), "w", encoding="utf-8") as fh:
                fh.write(asbuilt)
        manifest = refs_sync.module_manifest(os.path.join(f["repo"], f["module"])) if f["module"] else None
        return {"status": "done", "summary": answer["summary"][:4000], "memory_candidates": candidates[:20],
                "session_id": session, "cost_usd": cost,
                "details": {"ts_asbuilt": asbuilt[:400000], "release_notes": deployment.notes(str(answer.get("release_notes") or ""))[:100000],
                            **({"deployment": to_deploy} if to_deploy else {}),
                            "module": f["module"], "module_version": str((manifest or {}).get("version") or "")[:100]}}

    def remember(job):
        """Writes the lessons kept at Gate 5 and the run's as-built spec, with the release notes and what a deployment needs below it, to
        the client's memory repository, in one commit. No agent: the curator decided the lessons' wording, the retro wrote the spec; the
        runner only files them. Sent again, it files nothing twice. When somebody else pushed in between, it starts again from their state."""
        r = job["request"]
        inp = r.get("input") or {}
        entries, built = inp.get("entries") or [], inp.get("as_built") or {}
        p = r["client_profile"]
        if not p.get("memory_repo"):
            raise h.StageError(f"Client {r['client']} has no memory repository.")
        ws = workspace(r)
        repo, token = token_for(p["memory_repo"], {"contents": "write"})
        # the lessons and the spec quote people's own words: a secret in them stays out of the repository, the text itself is kept
        now = datetime.now()                              # the runner's own time zone (TZ), as in the run record and emails
        header = {"run": r["run_id"], "written": now.strftime("%Y-%m-%d %H:%M:%S"), "project": r["project"], "client": r["client"],
                  "module": built.get("module"), "module_version": built.get("module_version"), "odoo": f"{p.get('version') or ''} {p.get('edition') or ''}".strip(),
                  "category": r.get("category"), "pull_request": built.get("pull_request"), "commit": built.get("commit")} if built else {}
        header = {k: str(v or UNKNOWN)[:500] for k, v in header.items()}
        kept = [(str(e.get("statement", "")), str(e.get("evidence") or "")) for e in entries]
        *texts, removed = without_secrets(token, *[t for pair in kept for t in pair], *header.values(), str(built.get("text", "")),
                                          str(built.get("release_notes") or ""), str(built.get("deployment") or ""), r["project"])
        entries = [{**e, "statement": texts[2 * i], "evidence": texts[2 * i + 1]} for i, e in enumerate(entries)]
        *values, spec, notes, to_deploy, project = texts[2 * len(entries):]
        spec = deployment.below_spec(spec, notes, to_deploy)
        header = dict(zip(header, values))
        if removed:
            h.log("secret_removed", run_id=r["run_id"], where="memory", count=removed)
        slug = re.sub(r"[^a-z0-9]+", "-", project.lower()).strip("-")[:60] or "project"
        spec_path = f"projects/{slug}/specs/{r['run_id']}.md" if built else None
        what = " and ".join([f"{len(entries)} lesson(s) kept at Gate 5"] * bool(entries) + ["the as-built spec"] * bool(built))
        path = os.path.join(ws, "memory-write")
        for tried in range(1, MEMORY_PUSH_TRIES + 1):
            if os.path.exists(path):
                shutil.rmtree(path)
            git(job, ws, "clone", "-q", "--depth", "1", remote(repo), "memory-write", token=token)
            if not has_commits(job, path):
                git(job, path, "checkout", "-q", "-b", "main")
            written = file_lessons(path, r["run_id"], entries, r["client"], project, slug, now)
            if built:
                written |= file_spec(path, spec_path, header, spec)
            if not written:
                break                                     # an earlier attempt pushed it all, and only its answer was lost
            git(job, path, "add", "-A")
            if not git(job, path, "diff", "--cached", "--name-only"):
                written = set()                           # only line ends differ, and this repository normalizes them
                break
            git(job, path, "commit", "-q", "-m", f"{r['run_id']}: {what} ({project})")
            try:
                git(job, path, "push", "-q", "origin", "HEAD", token=token)
                break
            except h.StageError as e:
                if not PUSHED_BEFORE.search(str(e)):
                    raise
                h.log("memory_push_again", run_id=r["run_id"], tried=tried)
                h.pause(job, random.uniform(1, 4))
        else:
            return h.failure("stage_error", f"Nothing was written to {repo}: it kept changing while the runner pushed "
                                            f"(tried {MEMORY_PUSH_TRIES} times). A retry should work.", True)
        commit = git(job, path, "rev-parse", "HEAD")
        lessons = f"{len(entries)} lesson{'s' if len(entries) != 1 else ''}" if entries else ""
        said = (f"{lessons} and the as-built spec" if entries and built else lessons or "The as-built spec")
        verb = "" if entries else "was "
        return {"status": "done", "commit": commit, "files_changed": sorted(written), "cost_usd": None,
                "summary": (f"{said} {verb}committed to {repo} ({commit[:7]})." if written
                            else f"{said}: already in {repo}, from an earlier attempt ({commit[:7]}).")
                           + (f" The secret scan took {removed} secret{'s' if removed != 1 else ''} out of the text first."
                              if removed else ""),
                "details": {"entries": len(entries), **({"spec": spec_path} if built else {})}}

    def memory_file(memory, rel):
        """The full path of a file to write in this clone, with its folder made. A link in the repository never leads out of it."""
        full = os.path.join(memory, *rel.split("/"))
        if os.path.realpath(full) != os.path.join(os.path.realpath(memory), *rel.split("/")):
            raise h.StageError(f"{rel} in the client's memory repository is, or is in, a link that may lead outside it. Nothing was written: "
                               "replace the link with a normal file or folder.")
        os.makedirs(os.path.dirname(full), exist_ok=True)
        return full

    def file_lessons(memory, run_id, entries, client, project, slug, now):
        """Appends each lesson to the list of its level. One that this run filed before is left as it is. Returns the paths written."""
        titles = {"client": f"Lessons: client {client}", "project": f"Lessons: project {project}"}
        written, before = set(), {}
        for e in entries:
            level = lesson_level(e.get("level"))
            rel = "client/lessons.md" if level == "client" else f"projects/{slug}/lessons.md"
            full = memory_file(memory, rel)
            if rel not in before:
                before[rel] = ""
                if os.path.exists(full):
                    with open(full, encoding="utf-8", errors="replace") as fh:
                        before[rel] = fh.read()
            if e.get("id") and f"_{run_id} · {e['id']} · " in before[rel]:
                continue
            # a lesson of several lines stays one list item
            statement = "\n  ".join(x.strip() for x in str(e.get("statement", "")).splitlines() if x.strip())
            new = not os.path.exists(full)
            with open(full, "a", encoding="utf-8") as fh:
                if new:
                    fh.write(f"# {titles[level]}\n\nKept by the memory curator at Gate 5. Newest last.\n\n")
                fh.write(f"- {statement}\n  _{run_id} · {e.get('id', '')} · {now:%Y-%m-%d} · {'added' if e.get('added') else 'kept'} by "
                         f"{e.get('curator', 'the curator')}{' (edited)' if e.get('edited') else ''}"
                         f"{' · evidence: ' + str(e['evidence']).strip() if e.get('evidence') else ''}_\n")
            written.add(rel)
        return written

    def file_spec(memory, rel, header, text):
        """Writes the run's as-built spec, and the list of all specs. The same run's earlier one is replaced; when it says the same, it
        keeps its date. Returns the paths that changed."""
        contents = {}
        for name in (rel, SPEC_LIST):
            full = memory_file(memory, name)
            contents[name] = ""
            if os.path.exists(full):
                with open(full, encoding="utf-8", errors="replace") as fh:
                    contents[name] = fh.read()
        text = text.replace("\r\n", "\n")
        new = spec_text(header, text)
        if contents[rel] and contents[rel] == spec_text({**header, "written": spec_header_of(contents[rel]).get("written", "")}, text):
            new = contents[rel]
        with open(memory_file(memory, rel), "w", encoding="utf-8") as fh:
            fh.write(new)
        above = contents[SPEC_LIST].split(SPEC_LIST_MARK)[0].rstrip() or SPEC_LIST_INTRO.rstrip()
        listed = f"{above}\n\n{SPEC_LIST_MARK}\n\n{spec_list(memory)}"
        with open(memory_file(memory, SPEC_LIST), "w", encoding="utf-8") as fh:
            fh.write(listed)
        return {name for name, now in ((rel, new), (SPEC_LIST, listed)) if now != contents[name]}

    # ------------------------------------------------------------ input checks

    def no_checks(data):
        return []

    def remember_input(data):
        entries, built = data.get("entries", []), data.get("as_built")
        if not isinstance(entries, list) or not entries and built is None:
            return ["$.input.entries: the lessons kept at Gate 5 (a list; it may be empty only with as_built)"]
        if built is not None and not (isinstance(built, dict) and isinstance(built.get("text"), str) and built["text"].strip()):
            return ["$.input.as_built: the run's as-built spec ({text, release_notes, deployment, module, module_version, pull_request, commit}; text is required)"]
        return [f"$.input.entries[{i}].statement: required" for i, e in enumerate(entries)
                if not (isinstance(e, dict) and str(e.get("statement", "")).strip())]

    return {"analyse": (no_checks, guarded(analyse)), "build": (no_checks, guarded(build)),
            "review": (no_checks, guarded(review)), "retro": (no_checks, guarded(retro)),
            "remember": (remember_input, guarded(remember))}
