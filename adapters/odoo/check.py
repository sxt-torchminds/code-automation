"""
Gate 2 for Odoo: the automated checks a build must pass before anyone reviews it.

    python3 /runner/adapters/odoo/check.py --repo repo --module x_sale_credit_limit \
        --ts report/ts_approved.md --base origin/main [--report report/check-1.log]

Prints one JSON object: {"module": ..., "ok": true|false, "checks": {name: {"ok": bool, "summary": str}}}, the
shape of result.schema.json "checks". The agent runs it while it builds; the runner runs it once more after the
agent has finished, and that run is the one Gate 2 judges.

Checks (framework, "Gate 2 checks for Odoo"):
  manifest        the module folder has a valid __manifest__.py for this Odoo version (version, license, depends)
  lint            every Python file compiles, every XML and CSV data file parses, and the change breaks none of the rules
                  OCA makes mandatory for this Odoo version (pylint-odoo, odoo-pre-commit-hooks, ruff: lint/lint.py). A
                  problem the module already had on the base branch does not count; a rule switched off by a comment is shown
  conventions     the rules a script can judge that the lint does not know (conventions.py: this version's syntax, access
                  rights of new models, no commit, files Odoo never loads ...), on what the change touched; minor notes
                  never fail it
  dependencies    every module it depends on (and theirs, all the way down) is a standard Odoo module, a module of the
                  client's repository, or a module of one of the client's OCA repositories, installable on this
                  series, with the Python packages it needs installed
  install         the module installs in a fresh, throwaway database (with the client's OCA modules it depends on)
  tests           the module's own tests run and pass (at least one test)
  coverage        80% or more of the module's Python code runs during the tests (tests and manifest excluded)
  upgrade         when the base branch has the module already: that version, with test records in it, is upgraded to the new one, as
                  production does; the module's tests pass on the upgraded database and the old data is still there (regression.py)
  dependents      the tests of the client's modules that depend on this one pass after that upgrade
  standard_tests  the tests of standard Odoo that the approved spec names ("Standard tests:") pass with the change
  outside_module  no file outside the module folder changed
  secrets         no password, token or key in the change (runner/secret_scan.py says what counts)
  ac_tests        every acceptance criterion ID (AC-n) in the technical spec is named by at least one test function (in its
                  name or docstring) that really ran; a comment, or AC-10 for AC-1, does not count

Test-first proof (--before <commit>): do the tests fail without the change? The module as it was at that commit (or, when it was
not there, an empty module with the same dependencies) is installed with the tests/ folder as it is now. Every criterion needs a
new or changed test that fails there for the right reason: a check in the test that is not met, a model, field, method or
view that does not exist yet, or a message of Odoo to the user. A broken test (an import, an unknown name, a wrong call), a
skipped one, one that checks nothing and one that was there before prove nothing. Prints one check, "test_first", and
"criteria" with the result of each test. --criteria CR-1 asks for the tests of a change request instead of the spec's criteria.
The runner decides with it (stages.py); the agent runs it while it writes the tests.

The three regression checks run only when the module installed and its own tests pass. "regression" in the output has their problems in full.

The output also has "lint": every problem in full (the summary holds the first few), the rules switched off and the number of
style suggestions. The database server is the odoo-test-db service; its password comes from the environment (PGPASSWORD),
never from the command line.

Where it runs: installing the module executes code the agent wrote, so with ODOO_CHECK_URL set (the runner), this
script sends a copy of what the checks need (the repository's files without .git, the module as it is on the base branch,
the spec, oca.json) to the Gate 2 sandbox (runner/check_server.py: no secrets, no internet, no access to any run's workspace), which runs the checks on
that copy. The answer and the Odoo log come back over HTTP; this script writes the log and prints the answer. Nothing the
sandbox does can reach the workspace. outside_module and secrets need Git, so they are always judged here, never in the
sandbox.
Without ODOO_CHECK_URL (development only) the checks run here, with a minimal environment for Odoo.

OCA: the client's OCA repositories come from oca.json in the run's workspace (the working directory), which the runner
writes before every stage and the agent cannot change: {"library": "/refs/oca-20.0", "repos": ["partner-contact"],
"commits": {"partner-contact": "<commit>"}}. A repository with a commit is read from the library's copy of that very commit
(pinned/<repo>/<commit>/); one without (a run of before commits were fixed) from the library's moving copy.
The repositories the module's dependencies come from are added to the addons path; coverage and outside_module still
judge only the module itself. Without oca.json (or with no repos) the checks are exactly those of a client without OCA.
The output then also has "oca": {"repos": {repo: commit}, "dependencies": [{module, repo, commit, license, direct}]}.

Versions and editions: the same script runs in each series' sandbox (ODOO_SERIES and ODOO_ADDONS say which Odoo).
oca.json also says the client's edition and where this series' Odoo Enterprise copy is ("enterprise", empty when it is
not configured). For an Enterprise client the Enterprise modules are on the addons path, ahead of Community, as in
production. A Community client may never depend on an Enterprise module: the dependencies check says so plainly.
The output also has "conventions": every finding of that check ({severity, rule, file, line, message}), minor notes too.
The output then has "enterprise": {"commit": ..., "dependencies": [{module, license, direct}]} when it is used.
With --facts also "licenses": {"own", "found"}: the module's licence, and what a person should know about its dependencies' (licences.py).
Runs on the Python of each supported Odoo (3.9 for 16.0 and newer).
"""
import argparse
import ast
import contextlib
import copy
import csv
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))      # the sandbox runs python3 -I, which leaves it out
import conventions                                                  # noqa: E402  (next to this script)
import licences                                                     # noqa: E402
import regression                                                   # noqa: E402

ODOO_SERIES = os.environ.get("ODOO_SERIES", "20.0")
ODOO_ADDONS = os.environ.get("ODOO_ADDONS", "/usr/lib/python3/dist-packages/odoo/addons")
DB_HOST = os.environ.get("ODOO_TEST_DB_HOST", "odoo-test-db")
DB_USER = os.environ.get("ODOO_TEST_DB_USER", "odoo")
COVERAGE_NEEDED = int(os.environ.get("COVERAGE_NEEDED", "80"))
INSTALL_TIMEOUT = int(os.environ.get("CHECK_INSTALL_TIMEOUT", "1500"))
# Where an OCA or Enterprise library may be: the shared one (/refs, mounted read-only here and in the sandboxes). Only
# the automated tests set CHECK_LIBRARY_ROOT: a folder with their small, fake libraries, which the sandbox does not have
# and which is therefore sent along.
LIBRARY_ROOT = os.path.realpath(os.environ["CHECK_LIBRARY_ROOT"]) if os.environ.get("CHECK_LIBRARY_ROOT") else ""
OCA_ROOTS = ("/refs/", *([LIBRARY_ROOT + "/"] if LIBRARY_ROOT else []))
SENT_BASE = "base"                       # the folder of the bundle with the module as it is on the base branch
MAX_LINT_LINES = 60                      # problems in the output; the agent repairs them and runs the check again
SENT_LIBRARIES = "libraries"             # the folder of the bundle that holds them
MODULE_NAME = re.compile(r"[a-z][a-z0-9_]{1,62}")
BASE_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
MAX_BUNDLE_BYTES = int(os.environ.get("CHECK_MAX_BUNDLE_BYTES", "400000000"))     # unpacked; the sandbox refuses more too
MAX_BUNDLE_FILES = 50_000
MAX_LOG_BYTES = 20_000_000
# The order the checks are reported in. The sandbox reports all but those that need Git (GIT_CHECKS).
CHECKS = ("manifest", "lint", "conventions", "dependencies", "install", "tests", "coverage", *regression.CHECKS, "outside_module", "secrets",
          "ac_tests")
INSTALL_CHECKS = ("install", "tests", "coverage", *regression.CHECKS)
GIT_CHECKS = ("outside_module", "secrets")
REPO_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")
COMMIT = re.compile(r"^[0-9a-f]{40}$")
PINNED = "pinned"                        # the folder of an OCA library with the fixed commits (runner/refs_sync.py)
# How long the caller waits for the sandbox: all steps at their limits, and a little more than the sandbox itself allows
ANSWER_TIMEOUT = INSTALL_TIMEOUT + regression.UPGRADE_LIMIT + regression.STANDARD_LIMIT + 600
LOCK_WAIT = int(os.environ.get("CHECK_LOCK_WAIT", "600"))


def check(ok, summary):
    return {"ok": bool(ok), "summary": str(summary)[:1000]}


def inside(path, root):
    real, root = os.path.realpath(path), os.path.realpath(root)
    return real == root or real.startswith(root + os.sep)


def git(repo, *args):
    """Read-only git, or None when it fails. No setting of the machine or the user applies, and none that names a program
    to run on every status."""
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0"}
    p = subprocess.run(["git", "-C", repo, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
                       capture_output=True, text=True, env=env)
    return p.stdout if p.returncode == 0 else None


def manifest_check(path):
    mf = os.path.join(path, "__manifest__.py")
    if not os.path.isfile(mf):
        return check(False, "no __manifest__.py in the module folder"), {}
    try:
        data = ast.literal_eval(open(mf, encoding="utf-8").read())
        if not isinstance(data, dict):
            raise ValueError("not a dictionary")
    except (ValueError, SyntaxError) as e:
        return check(False, f"__manifest__.py is not a plain dictionary: {e}"), {}
    problems = []
    if not data.get("name"):
        problems.append("no name")
    if not str(data.get("version", "")).startswith(ODOO_SERIES + "."):
        problems.append(f"version {data.get('version')!r} does not start with {ODOO_SERIES}.")
    if licences.licence_of(data) not in licences.KNOWN:
        problems.append(f"license {data.get('license')!r} is not a licence Odoo knows")
    if not isinstance(data.get("depends", []), list):
        problems.append("depends is not a list")
    if not os.path.isfile(os.path.join(path, "__init__.py")):
        problems.append("no __init__.py")
    return (check(not problems, "; ".join(problems) or f"{data['name']} {data['version']}, {data['license']}"), data)


def lint_tools():
    """lint/lint.py, next to this script."""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lint"))
    try:
        import lint
    finally:
        del sys.path[0]
    return lint


def lint_check(path, manifest, base_root=""):
    """Returns (check, whether the module can be installed, facts). A broken rule fails the check, but the install and the
    tests still run, so that one run shows everything there is to repair."""
    problems, files = readable(path, manifest)
    if problems:
        return check(False, f"{len(problems)} problem(s): " + "; ".join(problems[:8])), False, {"problems": problems[:MAX_LINT_LINES]}
    lint = lint_tools()
    try:
        found = lint.judge(os.path.dirname(os.path.abspath(path)), os.path.basename(path), ODOO_SERIES, base_root)
    except lint.LintFailed as e:
        return check(False, f"the lint could not run: {e}"), True, {}
    problems, off = found["problems"], found["switched_off"]
    notes = [f"switched off by a comment: {', '.join(off[:8])}" + (f" and {len(off) - 8} more" if len(off) > 8 else "")] if off else []
    notes += [f"{found['older']} older problem(s) of the module left as they are"] if found["older"] else []
    notes += [f"{len(found['suggestions'])} style suggestion(s)"] if found["suggestions"] else []
    first = f"{len(problems)} problem(s): " + "; ".join(p[:200] for p in problems[:4]) + (
        f" and {len(problems) - 4} more" if len(problems) > 4 else "") if problems else f"{files} files, no rule of OCA for Odoo {ODOO_SERIES} broken"
    return check(not problems, "; ".join([first, *notes])), True, {
        "problems": problems[:MAX_LINT_LINES], "more_problems": max(0, len(problems) - MAX_LINT_LINES), "switched_off": off[:MAX_LINT_LINES],
        "style_suggestions": len(found["suggestions"])}


def unknown_names(path):
    """Names in tests/ that exist nowhere, as [(file, text)]: such a test fails for its typing error, not for the missing change."""
    lint = lint_tools()
    try:
        return lint.unknown_names(os.path.dirname(os.path.abspath(path)), os.path.basename(path), ODOO_SERIES)
    except lint.LintFailed as e:
        return [("", f"the names in the tests could not be checked: {e}")]


def readable(path, manifest):
    """What Odoo cannot even read: (problems, number of files looked at)."""
    problems, files = [], 0
    for root, _, names in os.walk(path):
        for name in names:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, path)
            try:
                if name.endswith(".py"):
                    files += 1
                    with open(full, "rb") as f:
                        compile(f.read(), rel, "exec", dont_inherit=True)   # in memory: nothing written
                elif name.endswith(".xml"):
                    files += 1
                    ET.parse(full)
                elif name.endswith(".csv"):
                    files += 1
                    with open(full, encoding="utf-8", newline="") as f:
                        rows = list(csv.reader(f))
                    if rows and any(len(r) != len(rows[0]) for r in rows if r):
                        raise ValueError("rows have different numbers of columns")
            except SyntaxError as e:
                problems.append(f"{rel} line {e.lineno}: {e.msg}")
            except (ET.ParseError, ValueError, UnicodeDecodeError) as e:
                problems.append(f"{rel}: {str(e).splitlines()[-1][:200]}")
            except OSError as e:
                problems.append(f"{rel}: cannot be read ({e.strerror})")
    for listed in [*manifest.get("data", []), *manifest.get("demo", [])]:
        if not os.path.isfile(os.path.join(path, listed)):
            problems.append(f"{listed}: listed in the manifest but missing")
    return problems, files


def read_manifest_dict(path):
    try:
        with open(os.path.join(path, "__manifest__.py"), encoding="utf-8") as f:
            data = ast.literal_eval(f.read())
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, SyntaxError):
        return None


def modules_in(folder):
    """{module: manifest} of the module folders directly inside an addons folder."""
    out = {}
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return out
    for name in names:
        full = os.path.join(folder, name)
        if name.startswith(".") or name == "setup" or not os.path.isdir(full):
            continue
        data = read_manifest_dict(full)
        if data is not None:
            out[name] = data
    return out


def library_path(cwd, value):
    return os.path.realpath(os.path.join(cwd, str(value))) if value else ""


def library_allowed(cwd, path):
    """A library is read only from the shared folder, or from the libraries sent with this very check."""
    return any((path + "/").startswith(root) for root in (*OCA_ROOTS, os.path.realpath(cwd) + f"/{SENT_LIBRARIES}/"))


def oca_setup(cwd):
    """The client's OCA repositories for this run (oca.json, written by the runner), as
    {"library", "repos": {name: path}, "commits": {name: commit}, "others": {module: repo}, "newer": {module: repo},
    "problems": [...]}. newer: modules the client's own repositories have today, but not at the client's commit."""
    setup = {"library": "", "repos": {}, "commits": {}, "others": {}, "newer": {}, "problems": [], "edition": "community",
             "enterprise": "", "enterprise_commit": "", "enterprise_modules": {}}
    path = os.path.join(cwd, "oca.json")
    if not os.path.isfile(path):
        return setup
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        names = [str(n) for n in data.get("repos") or []]
        fixed = {str(k): str(v) for k, v in (data.get("commits") or {}).items()}
        lib = library_path(cwd, data.get("library"))
        setup["edition"] = "enterprise" if str(data.get("edition", "")).lower() == "enterprise" else "community"
        ent = library_path(cwd, data.get("enterprise"))
    except (OSError, ValueError, AttributeError):
        setup["problems"].append("oca.json in the run's workspace cannot be read")
        return setup
    # this series' Odoo Enterprise copy: on the addons path for an Enterprise client; for a Community client only
    # to say plainly that a dependency is an Enterprise module
    if ent and library_allowed(cwd, ent) and os.path.isdir(ent):
        setup["enterprise"] = ent
        setup["enterprise_modules"] = modules_in(ent)
        try:
            with open(os.path.join(os.path.dirname(ent), "manifest.json"), encoding="utf-8") as f:
                setup["enterprise_commit"] = str(((json.load(f).get("repos") or {}).get("enterprise") or {}).get("commit") or "")
        except (OSError, ValueError, AttributeError):
            pass
    if not (lib and library_allowed(cwd, lib) and os.path.isdir(lib)):
        if names:
            setup["problems"].append(f"the OCA library {lib or '(none)'} is not available to the checks")
        return setup                     # no OCA client and no library: checks exactly as before
    setup["library"] = lib
    try:
        with open(os.path.join(lib, "manifest.json"), encoding="utf-8") as f:
            manifest = json.load(f).get("repos", {})
    except (OSError, ValueError, AttributeError):
        manifest = {}
    for name in names:
        commit = fixed.get(name, "")
        full = os.path.join(lib, PINNED, name, commit) if commit else os.path.join(lib, name)
        if not REPO_NAME.match(name) or ".." in name:
            setup["problems"].append(f"{name!r} is not an OCA repository name")
        elif commit and not COMMIT.match(commit):
            setup["problems"].append(f"the commit of OCA repository {name} is not a commit")
        elif commit and not os.path.isdir(full):             # never another commit instead
            setup["problems"].append(f"OCA repository {name} is not in the OCA library at the client's commit {commit[:12]}")
        elif not os.path.isdir(full):
            setup["problems"].append(f"OCA repository {name} is on the client's list but not in the OCA library yet")
        else:
            setup["repos"][name] = full
            setup["commits"][name] = commit or str((manifest.get(name) or {}).get("commit") or "")
    # modules of other OCA repositories in the library: only to say where a missing module could come from
    try:
        for other in sorted(os.listdir(lib)):
            if other != PINNED and not other.startswith(".") and os.path.isdir(os.path.join(lib, other)):
                for module in modules_in(os.path.join(lib, other)) if other not in setup["repos"] or fixed.get(other) else ():
                    setup["newer" if other in setup["repos"] else "others"].setdefault(module, other)
    except OSError:
        pass
    return setup


def python_missing(requirements):
    """The pip requirements (external_dependencies python) whose package is not installed here."""
    import importlib.metadata
    import importlib.util
    missing = []
    for spec in requirements:
        name = (re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", str(spec)) or [None, str(spec)])[1]
        try:
            importlib.metadata.distribution(name)
            continue
        except importlib.metadata.PackageNotFoundError:
            pass
        try:
            if importlib.util.find_spec(name.replace("-", "_")) is not None:
                continue
        except (ImportError, ValueError):
            pass
        missing.append(str(spec))
    return missing


def dependency_check(repo, module, manifest, oca):
    """Every module the module depends on, all the way down, resolved the way the install's addons path finds it:
    standard Odoo, (for an Enterprise client) Odoo Enterprise, the client's repository, the client's OCA repositories.
    Returns (check, OCA facts, OCA paths); the Enterprise modules used are in oca["enterprise_used"], where every module was
    found in oca["index"]."""
    facts = {"repos": dict(oca["commits"]), "dependencies": []}
    enterprise_client = oca.get("edition") == "enterprise" and bool(oca.get("enterprise"))
    oca["enterprise_used"] = {}
    index = {}
    for name, data in modules_in(ODOO_ADDONS).items():
        index[name] = {"source": "odoo", "data": data}
    if enterprise_client:
        for name, data in oca["enterprise_modules"].items():
            index.setdefault(name, {"source": "enterprise", "data": data})
    for name, data in modules_in(repo).items():
        index.setdefault(name, {"source": "repo", "data": data})
    for repo_name, path in oca["repos"].items():
        for name, data in modules_in(path).items():
            index.setdefault(name, {"source": "oca", "repo": repo_name, "path": path, "data": data})
    oca["index"] = index
    if oca["problems"]:
        return check(False, "; ".join(oca["problems"])), facts, []
    client_oca = ", ".join(oca["repos"]) or "none"
    problems, used, seen = [], {}, set()
    todo = [(str(d), []) for d in manifest.get("depends", []) if isinstance(d, str)]
    python = list((manifest.get("external_dependencies") or {}).get("python", []))
    py_owner = {str(p): module for p in python}
    while todo:
        name, via = todo.pop(0)
        if name in seen or name == module:
            continue
        seen.add(name)
        where = index.get(name)
        chain = f" (needed by {' → '.join(via)})" if via else ""
        if where is None:
            other = oca["others"].get(name)
            if name in oca.get("enterprise_modules", {}) and not enterprise_client:
                problems.append(f"{name}{chain} is an Odoo Enterprise module, but this client runs Odoo Community. Do "
                                f"not depend on it: build what is needed inside {module} on Community modules, or "
                                f"correct the client's edition if it really runs Enterprise")
            elif other:
                problems.append(f"{name}{chain} is in OCA repository {other}, which is not one of this client's OCA "
                                f"repositories ({client_oca}). Do not depend on it: build what is needed inside "
                                f"{module}, or propose {other} at Gate 1")
            elif oca.get("newer", {}).get(name):
                newer = oca["newer"][name]
                problems.append(f"{name}{chain} is not in OCA repository {newer} at the commit this client runs "
                                f"({oca['commits'].get(newer, '')[:12]}); only a later commit has it. Do not depend on it: build "
                                f"what is needed inside {module}, or an admin updates the client's OCA versions first")
            elif oca.get("edition") == "enterprise" and not oca.get("enterprise"):
                problems.append(f"{name}{chain} is not in Odoo {ODOO_SERIES} Community, not in the client's repository "
                                f"and not in the client's OCA repositories ({client_oca}). If it is an Odoo Enterprise "
                                f"module: the checks have Odoo Community only, so it cannot be installed or tested "
                                f"here. Build the change without it, or raise it at Gate 1")
            else:
                problems.append(f"{name}{chain} is not a standard Odoo {ODOO_SERIES} module, not in the client's "
                                f"repository and not in the client's OCA repositories ({client_oca})")
            continue
        data = where["data"]
        if data.get("installable", True) is False:
            src = f"OCA {where['repo']}" if where["source"] == "oca" else where["source"]
            problems.append(f"{name}{chain} ({src}) is marked not installable on {ODOO_SERIES} (not ported yet)")
            continue
        if where["source"] == "odoo":
            continue
        if where["source"] == "enterprise":
            oca["enterprise_used"].setdefault(name, {"module": name, "license": str(data.get("license", "")),
                                                     "direct": not via})
            todo += [(str(d), via + [name]) for d in data.get("depends", []) if isinstance(d, str)]
            continue
        for p in (data.get("external_dependencies") or {}).get("python", []):
            python.append(p)
            py_owner.setdefault(str(p), name)
        if where["source"] == "oca":
            used[name] = {"module": name, "repo": where["repo"], "commit": oca["commits"].get(where["repo"], ""),
                          "license": str(data.get("license", "")), "direct": not via}
        todo += [(str(d), via + [name]) for d in data.get("depends", []) if isinstance(d, str)]
    for spec in python_missing(python):
        problems.append(f"{py_owner.get(spec, module)} needs the Python package {spec}, which the runner image does "
                        "not have (add it to the image and to production first, or choose another module)")
    facts["dependencies"] = sorted(used.values(), key=lambda d: (not d["direct"], d["repo"], d["module"]))
    paths = sorted({oca["repos"][d["repo"]] for d in used.values()}, key=list(oca["repos"].values()).index)
    if problems:
        return check(False, f"{len(problems)} problem(s): " + "; ".join(problems[:6])), facts, paths
    from_oca = sorted({d["repo"] for d in used.values()})
    if not seen:
        return check(True, "no dependencies"), facts, paths
    parts = ([f"{len(used)} from OCA ({', '.join(from_oca)})"] if from_oca else []) + (
        [f"{len(oca['enterprise_used'])} from Odoo Enterprise"] if oca.get("enterprise_used") else [])
    if parts:
        return check(True, f"{len(seen)} module(s) resolved; {'; '.join(parts)}, the rest standard Odoo or the "
                           "client's repository"), facts, paths
    return check(True, f"{len(seen)} module(s) resolved: standard Odoo or the client's repository"), facts, paths


def library_folder(addons):
    """The library an addons folder belongs to, if any: <library>/<repo>, or <library>/pinned/<repo>/<commit>."""
    above = os.path.dirname(addons)
    if os.path.basename(os.path.dirname(above)) == PINNED:
        return os.path.dirname(os.path.dirname(above))
    return above


class LibraryLock:
    """Holds the OCA library's lock shared while Odoo reads it, so an update never swaps files under an install."""

    def __init__(self, library, wanted):
        self.path = os.path.join(library, ".lock") if library and wanted else ""
        self.fd = None

    def __enter__(self):
        if self.path and os.path.exists(self.path):
            self.fd = os.open(self.path, os.O_RDONLY)
            end = time.monotonic() + LOCK_WAIT
            while True:
                try:
                    fcntl.flock(self.fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > end:
                        break                        # an update is stuck: install anyway rather than fail Gate 2
                    time.sleep(1)
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)


def drop_database(name):
    try:
        import psycopg2
        conn = psycopg2.connect(dbname="postgres", host=DB_HOST, user=DB_USER, connect_timeout=10)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        conn.close()
    except Exception as e:                       # a leftover test database is untidy, not a failed check
        print(f"note: could not drop database {name}: {e}", file=sys.stderr)


def free_ports(n):
    """Ports nobody uses now. Odoo opens its web server while it runs tests, --no-http or not, so two checks at once in
    one sandbox need ports of their own."""
    socks = [socket.socket() for _ in range(n)]
    try:
        for s in socks:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


def run_logged(cmd, timeout, env, stdin=os.devnull):
    """Runs a program and returns (its output, its exit code; -1 when it was stopped at the time limit). The output goes
    to a file, not a pipe: a process that the module's code left running would keep a pipe open, and the check waiting.
    stdin: the file the program reads."""
    with tempfile.TemporaryFile() as out, open(stdin, "rb") as given:
        p = subprocess.Popen(cmd, stdin=given, stdout=out, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        try:
            code = p.wait(timeout)
        except subprocess.TimeoutExpired:
            code = -1
        try:
            os.killpg(p.pid, signal.SIGKILL)          # Odoo at the time limit, and whatever else it started
        except (ProcessLookupError, PermissionError):
            pass
        p.wait()
        out.seek(0)
        return out.read().decode(errors="replace"), code


class Database:
    """One throwaway database, and the Odoo programs that work on it. close() drops it."""

    def __init__(self, workdir, module):
        # the sandbox gives the prefix, so that it can drop the databases of a check it had to end (runner/check_server.py)
        prefix = os.environ.get("CHECK_DB_PREFIX") or f"ca_{re.sub(r'[^a-z0-9]', '_', module.lower())[:30]}"
        self.name = f"{prefix}_{uuid.uuid4().hex[:8]}"
        self.data_dir = os.path.join(workdir, f".odoo-data-{self.name}")

    def run(self, program, addons, *args, timeout, before=(), stdin=os.devnull, env=None):
        """odoo server or odoo shell with these addons folders. Returns (log, exit code; -1 at the time limit). before: a program that starts
        it (coverage). While Odoo reads the OCA or the Enterprise library, nobody updates it."""
        http_port, gevent_port = free_ports(2)
        cmd = [*before, "/usr/bin/odoo", program, "-c", "/dev/null", "-d", self.name, f"--db_host={DB_HOST}", f"--db_user={DB_USER}",
               f"--addons-path={','.join(addons)}", f"--data-dir={self.data_dir}", *args, "--no-http",
               f"--http-port={http_port}", f"--gevent-port={gevent_port}", "--log-level=info", "--max-cron-threads=0"]
        keep = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "PGPASSWORD") if k in os.environ}
        keep["PYTHONDONTWRITEBYTECODE"] = "1"        # no __pycache__ left in the client's repository
        keep["PYTHONNOUSERSITE"] = "1"               # no Python package from a home folder
        with contextlib.ExitStack() as locks:
            for folder in sorted({library_folder(a) for a in addons}):
                locks.enter_context(LibraryLock(folder, True))           # only a shared library has a lock
            log, code = run_logged(cmd, timeout, {**keep, **(env or {})}, stdin)
        return (log + f"\nstopped after {timeout} seconds" if code == -1 else log), code

    def copy(self):
        """A second database with the same content, for work that must not see what the first one gets next."""
        import psycopg2
        other = copy.copy(self)
        other.name = f"{self.name[:-8]}{uuid.uuid4().hex[:8]}"
        other.data_dir = f"{self.data_dir}-{other.name[-8:]}"
        conn = psycopg2.connect(dbname="postgres", host=DB_HOST, user=DB_USER, connect_timeout=10)
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute(f'CREATE DATABASE "{other.name}" TEMPLATE "{self.name}"')
        finally:
            conn.close()
        files = os.path.join(self.data_dir, "filestore", self.name)
        if os.path.isdir(files):
            shutil.copytree(files, os.path.join(other.data_dir, "filestore", other.name))
        return other

    def close(self):
        drop_database(self.name)
        subprocess.run(["rm", "-rf", self.data_dir])


def add_log(path, title, log):
    """Adds what a later step of the checks wrote to the check's log."""
    if path:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"\n\n========== {title} ==========\n\n{log}")


def run_odoo(repo, module, workdir, log_path, oca_paths, enterprise, measure=True, database=None):
    """Installs the module with its tests in a fresh database. Returns (log, exit code, seconds, percent of the module's code
    that ran, or None). measure: count that, with coverage. database: the Database to use; the caller then closes it."""
    db = database or Database(workdir, module)
    cov_file = os.path.join(workdir, f".coverage-{db.name}")
    module_path = os.path.join(os.path.abspath(repo), module)
    before = ["coverage", "run", f"--data-file={cov_file}", f"--source={module_path}",
              f"--omit={module_path}/tests/*,{module_path}/__manifest__.py"] if measure else []
    started = time.monotonic()
    try:
        log, code = db.run("server", [os.path.abspath(repo), *oca_paths, *([enterprise] if enterprise else []), ODOO_ADDONS],
                           "-i", module, "--test-enable", f"--test-tags=/{module}", "--stop-after-init", timeout=INSTALL_TIMEOUT,
                           before=before)
    finally:
        if not database:
            db.close()
    seconds = round(time.monotonic() - started)
    if log_path:
        os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
        with open(log_path, "w", encoding="utf-8") as f:
            f.write(log)
    percent = None
    if os.path.exists(cov_file):
        p = subprocess.run(["coverage", "report", f"--data-file={cov_file}", "--format=total"], capture_output=True, text=True)
        if p.returncode == 0 and p.stdout.strip().isdigit():
            percent = int(p.stdout.strip())
        os.remove(cov_file)
    return log, code, seconds, percent


LOG_LINE = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ ")


def final_error(lines):
    """The error a traceback ends with, for example "KeyError: 'x.bank'": the first line after the frames of the last one."""
    at = max((i for i, l in enumerate(lines) if l.startswith("Traceback (most recent call last)")), default=-1)
    return next((l.strip()[:300] for l in lines[at + 1:] if l.strip() and not l[0].isspace()), "")


def read_log(log, module):
    """What Odoo's log says about the module's tests: {"started", "skipped", "failed" (sets of names), "errors": {Class.function:
    [the error each failure ended with]}, "classes": {class: [the error of its shared preparation]}}."""
    lines = log.splitlines()
    # Odoo log line: date time pid LEVEL db logger: message. The module's tests log as odoo.addons.<module>.tests...
    own = re.compile(rf"\s(INFO|WARNING|ERROR|CRITICAL) \S+ odoo\.addons\.{re.escape(module)}\.tests\b[\w.]*: (.*)$")
    # a class whose setUpClass fails starts none of its tests, and is logged by the test framework itself
    whole = re.compile(rf"\s(?:ERROR|CRITICAL) \S+ \S+: (?:FAIL|ERROR): (?:setUpClass|tearDownClass|setUpModule|tearDownModule) "
                       rf"\((odoo\.addons\.{re.escape(module)}\.tests\b[\w.]*)\)")
    out = {"started": set(), "failed": set(), "skipped": set(), "errors": {}, "classes": {}}

    def error_after(i):
        end = i + 1
        while end < len(lines) and not LOG_LINE.match(lines[end]):
            end += 1
        return final_error(lines[i + 1:end])
    for i, l in enumerate(lines):
        m = own.search(l)
        w = whole.search(l)
        if w:
            name = w.group(1).rsplit(".", 1)[-1]
            out["classes"].setdefault(name, []).append(error_after(i))
        elif m and m.group(2).startswith("Starting "):
            out["started"].add(m.group(2).split()[1])
        elif m and m.group(2).startswith("skipped "):
            out["skipped"].add(m.group(2).split()[1])
        elif m and m.group(1) in ("ERROR", "CRITICAL") and re.match(r"(FAIL|ERROR): ", m.group(2)):
            name = m.group(2).split(": ", 1)[1].strip()
            out["failed"].add(name)
            test = re.match(r"(?:Subtest )?(\w+\.\w+)", name)            # a subtest counts for its test
            if test:
                out["errors"].setdefault(test.group(1), []).append(error_after(i))
    return out


def install_check(log, code, seconds):
    """Whether the module installed. Test results of any module (other suites can run alongside) are not install problems; Odoo
    16 also sums them up from its module loader ("Module x: 1 failures, 0 errors of 2 tests", "At least one test failed when
    loading ...")."""
    lines = log.splitlines()
    errors = [l for l in lines if re.search(r"\s(ERROR|CRITICAL) ", l)]
    install_errors = [l for l in errors if not re.search(r" odoo\.(addons\.\w+\.tests\b|tests\b)", l)
                      and not re.search(r" odoo\.modules\.loading: (Module \w+: \d+ failures, \d+ errors of \d+ tests"
                                        r"|At least one test failed when loading the modules)", l)]
    test_errors = len(errors) > len(install_errors)
    if code == -1:
        return check(False, f"stopped after {INSTALL_TIMEOUT} seconds")
    if install_errors or (code != 0 and not test_errors):
        first = (install_errors or [l for l in lines if l.strip()][-1:] or ["no output"])[0]
        return check(False, f"install failed (exit {code}): {first.strip()[-400:]}")
    return check(True, f"installed in a fresh database in {seconds} s")


def install_and_test(repo, module, workdir, log_path, oca_paths=(), enterprise="", database=None):
    """Installs the module with its tests in a fresh database under coverage. Returns three checks and the tests that ran
    (None when the module did not install), as a set of (class, function). oca_paths: the
    client's OCA repositories the module's dependencies come from (on the addons path; never measured). enterprise:
    Odoo Enterprise's addons folder for an Enterprise client (ahead of Community, as in production; never measured)."""
    log, code, seconds, percent = run_odoo(repo, module, workdir, log_path, oca_paths, enterprise, database=database)
    seen = read_log(log, module)
    started, skipped = seen["started"], seen["skipped"]
    failed = seen["failed"] | {f"{name} (its shared preparation)" for name in seen["classes"]}
    install = install_check(log, code, seconds)
    ran = len(started | failed)
    if not install["ok"]:
        tests = check(False, "not run: the module did not install")
    elif ran == 0:
        tests = check(False, "no test of the module ran (tests must be in tests/ and imported in tests/__init__.py)")
    elif not failed and started <= skipped:
        tests = check(False, f"every test was skipped ({len(started)}), so nothing was tested")
    elif failed:
        tests = check(False, f"{len(failed)} of {ran} failed: " + "; ".join(sorted(failed)[:6]))
    else:
        left_out = len(skipped & started)
        tests = check(True, f"{ran - left_out} of {ran - left_out} passed" + (f", {left_out} skipped" if left_out else ""))
    if percent is None:
        coverage = check(False, "no coverage data (the module's code did not run)")
    else:
        coverage = check(percent >= COVERAGE_NEEDED, f"{percent}% of the module's code ran in the tests "
                                                      f"({COVERAGE_NEEDED}% needed)")
    return install, tests, coverage, ({tuple(t.rsplit(".", 1)) for t in started - skipped if "." in t}
                                      if install["ok"] else None)


def conventions_check(path, manifest, base_root=""):
    """(check, findings). base_root: a folder with the module as it is on the base branch, if it is there. A module it cannot
    read fails the check: Gate 2 never passes something it did not look at."""
    try:
        findings = conventions.run(path, ODOO_SERIES, manifest, os.path.join(base_root, os.path.basename(path)) if base_root else "")
    except Exception as e:
        return check(False, f"the module could not be checked: {type(e).__name__}: {e}"), []
    return check(*conventions.summary(findings)), findings[:200]


def outside_check(repo, module, base):
    """No file outside the module folder changed. Needs Git, so it runs beside the repository, never in the sandbox. A
    base branch Git does not know fails the check: a change that cannot be compared is not a change that was checked."""
    names = lambda out: {f for f in (out or "").split("\0") if f}      # noqa: E731
    changed = names(git(repo, "ls-files", "-z", "--others", "--exclude-standard"))
    if base:
        # from where the run branch left the base branch, so later merges into the base do not count as changes
        fork = (git(repo, "merge-base", base, "HEAD") or "").strip()
        # --no-renames: a file moved into the module is also a file removed outside it
        diff = git(repo, "diff", "-z", "--no-renames", "--name-only", fork) if fork else None
        if diff is None:
            return check(False, f"the change cannot be compared with {base}: Git does not know it here"), sorted(changed)
        changed |= names(diff)
    outside = sorted(f for f in changed if not f.startswith(module + "/"))
    if outside:
        return check(False, f"{len(outside)} file(s) outside {module}/: " + ", ".join(outside[:8])), sorted(changed)
    return check(True, f"{len(changed)} file(s) changed, all inside {module}/"), sorted(changed)


def secrets_check(repo, base):
    """No password, token or key in the change. The runner scans once more before it pushes (runner/stages.py)."""
    here = os.path.dirname(os.path.abspath(__file__))
    folder = next((p for p in (os.path.join(here, "..", ".."), os.path.join(here, "..", "..", "runner"))
                   if os.path.isfile(os.path.join(p, "secret_scan.py"))), None)
    if folder is None:
        return check(False, "the secret scan is not installed here (runner/secret_scan.py)")
    sys.path.insert(0, os.path.realpath(folder))
    try:
        import secret_scan
    finally:
        del sys.path[0]
    try:
        result, count = secret_scan.scan_change(repo, base or "HEAD")
    except secret_scan.ScanFailed as e:
        return check(False, f"the secret scan could not run: {e}")
    return check(not result["stop"], secret_scan.summary(result, count))


# An acceptance criterion in a test function's name (test_ac1_..., test_ac_1_...) or its docstring (AC-1, AC 1, AC1).
# The whole number counts: AC-10 says nothing about AC-1.
AC_IN_SPEC = re.compile(r"\bAC-(\d+)\b")
AC_IN_TEST = re.compile(r"(?<![A-Za-z0-9])AC[-_ ]?(\d+)", re.I)


def test_functions(path):
    """The test functions of the module's tests/ folder: [(class, function, {criterion numbers it names})]. Only test_...
    functions of a class count, as only those are run; comments and other text do not."""
    found = []
    for root, _, names in sorted(os.walk(os.path.join(path, "tests"))):
        for name in sorted(n for n in names if n.endswith(".py")):
            try:
                with open(os.path.join(root, name), "rb") as f:
                    tree = ast.parse(f.read())
            except (SyntaxError, ValueError, OSError):
                continue                                             # the lint check reports it
            for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
                for fn in cls.body:
                    if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name.startswith("test"):
                        text = f"{fn.name}\n{ast.get_docstring(fn) or ''}"
                        found.append((cls.name, fn.name, {int(n) for n in AC_IN_TEST.findall(text)}))
    return found


def ac_check(path, ts_path, ran=None):
    """Every acceptance criterion of the technical spec has a test. ran: the tests that ran, as (class, function), or None
    when none could run (the quick checks, a failed install): then only the test files are read."""
    try:
        with open(ts_path, encoding="utf-8") as f:
            ids = sorted({int(n) for n in AC_IN_SPEC.findall(f.read())})
    except OSError:
        ids = []
    if not ids:
        return check(False, "the technical spec lists no acceptance criteria (AC-1, AC-2 ...)")
    functions = test_functions(path)
    named = {n for _, _, numbers in functions for n in numbers}
    covered = named
    if ran is not None:
        # a test may also run through a class that inherits it: then the log names the inheriting class
        own = {(cls, fn) for cls, fn, _ in functions}
        inherited = {fn for cls, fn in ran if (cls, fn) not in own}
        covered = {n for cls, fn, numbers in functions if (cls, fn) in ran or fn in inherited for n in numbers}
    listed = lambda numbers: ", ".join(f"AC-{n}" for n in numbers)       # noqa: E731
    missing, idle = [n for n in ids if n not in named], [n for n in ids if n in named and n not in covered]
    problems = ([f"no test function names {listed(missing)} in its name or docstring"] if missing else []) + (
        [f"the tests of {listed(idle)} did not run (skipped, or not imported in tests/__init__.py)"] if idle else [])
    if problems:
        return check(False, "; ".join(problems) + f" (of {len(ids)})")
    what = "a test" if ran is None else "a test that ran"
    return check(True, f"{listed(ids[:1])} to {listed(ids[-1:])} each have {what}" if len(ids) > 1 else f"{listed(ids)} has {what}")


# ---------------------------------------------------------------- the test-first proof

CR_IN_TEST = re.compile(r"(?<![A-Za-z0-9])CR[-_ ]?(\d+)", re.I)
# An error that says "this is not there yet", or that the test's own check was not met. Anything else is a broken test, or
# says too little: then the test must check for what is missing itself.
RIGHT_REASON = re.compile("|".join((
    r"AssertionError\b", r"odoo\.exceptions\.\w+",
    r"KeyError: '[A-Za-z_][\w.]*'$",                                                             # env['x.bank'], _fields['x']
    r"AttributeError: '[a-z0-9_]+(?:\.[a-z0-9_]+)+' object has no attribute",                    # a model's field or method
    r"ValueError: (?:Invalid field|External ID not found|No record found for unique ID|Invalid template id|Wrong value for)",
    r"TypeError: .*(?:got an unexpected keyword argument|positional arguments? but \d+ w(?:as|ere) given)",
    r"psycopg2\.errors\.Undefined(?:Column|Table)\b")))
CALLED = re.compile(r"TypeError: (?:\w+\.)*(\w+)\(\)")


def digest(text):
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


class TestFiles:
    """The tests/ folder of a module, read as text and never started. files: [(path inside the module, content)]."""

    def __init__(self, files):
        self.own, self.bases, self.helpers, rest = {}, {}, {}, []           # own: {class: {test function: its syntax tree}}
        for path, data in sorted(files):
            try:
                tree = ast.parse(data) if path.endswith(".py") else None
            except (SyntaxError, ValueError):
                tree = None
            if tree is None:
                rest.append(f"{path} {hashlib.sha256(data).hexdigest()}")
                continue
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("test"):
                    self.helpers.setdefault(node.name, []).append(node)
                if isinstance(node, ast.ClassDef):
                    tests = {n.name: n for n in node.body
                             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")}
                    self.own.setdefault(node.name, {}).update(tests)
                    self.bases[node.name] = [b.id if isinstance(b, ast.Name) else getattr(b, "attr", "") for b in node.bases]
            for node in ast.walk(tree):                         # what is left without the tests: imports, setUp, helpers
                if isinstance(node, ast.ClassDef):
                    node.body = [n for n in node.body if getattr(n, "name", None) not in self.own[node.name]]
            rest.append(f"{path} {ast.dump(tree)}")
        self.shared = digest("\n".join(rest))

    def of(self, name, seen=()):
        """The tests a class runs: its own and the ones it inherits from classes of this folder."""
        found = {}
        for base in self.bases.get(name, []):
            if base in self.own and base not in (*seen, name):
                found.update(self.of(base, (*seen, name)))
        return {**found, **self.own.get(name, {})}

    def all(self):
        """{"Class.function": syntax tree} of every test, by the name Odoo's log gives it."""
        return {f"{c}.{n}": node for c in self.own for n, node in self.of(c).items()}

    def index(self):
        """{"tests": {name: fingerprint}, "shared": fingerprint of everything else}: comments and layout do not count."""
        return {"tests": {name: digest(ast.dump(node)) for name, node in self.all().items()}, "shared": self.shared}

    def checks_something(self, node, seen=()):
        """Whether a test can fail by itself: an assert, or a helper of this folder that has one."""
        for n in ast.walk(node):
            if isinstance(n, ast.Assert):
                return True
            if not isinstance(n, ast.Call):
                continue
            name = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
            if name in self.helpers:
                if name not in seen and any(self.checks_something(h, (*seen, name)) for h in self.helpers[name]):
                    return True
            elif "assert" in name.lower() or name in ("fail", "start_tour", "browser_js"):
                return True
        return False


def names_criteria(name, node):
    """The criteria a test names in its name or docstring: {"AC-1", "CR-2"}."""
    text = f"{name.rsplit('.', 1)[-1]}\n{ast.get_docstring(node) or ''}"
    return {f"AC-{int(n)}" for n in AC_IN_TEST.findall(text)} | {f"CR-{int(n)}" for n in CR_IN_TEST.findall(text)}


def folder_files(path):
    """The files of tests/, as [(path inside the module, content)]. No links."""
    out = []
    for root, dirs, names in os.walk(os.path.join(path, "tests")):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in names:
            full = os.path.join(root, name)
            if not name.endswith((".pyc", ".pyo")) and os.path.isfile(full) and not os.path.islink(full):
                with open(full, "rb") as f:
                    out.append((os.path.relpath(full, path), f.read()))
    return out


def wrong_reason(error, helpers=()):
    """Why this error does not show that the change is missing, or "" when it does."""
    if RIGHT_REASON.match(error):
        called = CALLED.match(error)
        return "" if not (called and called.group(1) in helpers) else "a helper of the tests is called wrongly"
    if re.match(r"(ImportError|ModuleNotFoundError)\b", error):
        return "an import that does not work"
    if re.match(r"(NameError|UnboundLocalError)\b", error):
        return "a name the test does not know"
    return "a mistake in the test, or an error that does not say what is missing: check for it with an assert"


def judge_tests(now, before, seen, wanted):
    """{criterion: {"ok", "tests": [{"test", "result", "how"}], "problem"}} for the criteria wanted. now, before: TestFiles; seen:
    read_log of the run without the change. Only a new or changed test counts, and only one that failed for the right reason."""
    old = {(name.rsplit(".", 1)[1], fingerprint) for name, fingerprint in before.index()["tests"].items()}
    fingerprints, out = now.index()["tests"], {}
    for want in wanted:
        naming = {name: node for name, node in now.all().items() if want in names_criteria(name, node)}
        rows = []
        for name, node in sorted(naming.items()):
            cls, function = name.rsplit(".", 1)
            if (function, fingerprints[name]) in old:
                continue
            errors = seen["errors"].get(name) or seen["classes"].get(cls) or []
            reasons = [wrong_reason(e, now.helpers) for e in errors]
            if name in seen["skipped"]:
                row = ("skipped", "it was skipped")
            elif errors and not now.checks_something(node):
                row = ("empty", "it checks nothing: it has no assert")
            elif errors and "" in reasons:
                row = ("failed", errors[reasons.index("")])
            elif errors:
                row = ("wrong", f"it fails for another reason ({errors[0] or 'no error text'}): {reasons[0]}")
            elif name in seen["started"]:
                row = ("passed", "it passes already, without the change")
            else:
                row = ("not run", "it did not run (is its file imported in tests/__init__.py?)")
            rows.append({"test": name, "result": row[0], "how": row[1]})
        ok = any(r["result"] == "failed" for r in rows)
        out[want] = {"ok": ok, "tests": rows[:20], "problem": "" if ok else (
            "; ".join(f"{r['test']}: {r['how']}" for r in rows[:4]) if rows else
            f"no new or changed test names {want} in its name or docstring" + (
                f" ({', '.join(sorted(naming)[:3])} was there before)" if naming else ""))}
    return out


def files_at(repo, module, commit):
    """The module's files at a commit: [(path, content)], empty when it was not there. Read from Git's own store, so no filter
    that a setting names is started."""
    listed = (git(repo, "ls-tree", "-r", "-z", commit, "--", module + "/") or "") if commit else ""
    files = [(name, meta.split()[2]) for meta, name in (x.split("\t", 1) for x in listed.split("\0") if x)
             if meta.startswith("100")]                                                     # no links, no submodules
    if not files:
        return []
    p = subprocess.run(["git", "-C", repo, "cat-file", "--batch"], input="".join(sha + "\n" for _, sha in files).encode(),
                       capture_output=True, env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"})
    out, at = [], 0
    for name, _ in files:
        head, _, _ = p.stdout[at:at + 200].partition(b"\n")
        try:
            size = int(head.split()[2])
        except (IndexError, ValueError):
            return []                                    # an incomplete old version would hide nothing: everything counts
        start = at + len(head) + 1
        out.append((name, p.stdout[start:start + size]))
        at = start + size + 1
    return out


def base_files(repo, module, base):
    """The module's files as they were where the run branch left the base branch."""
    return files_at(repo, module, (git(repo, "merge-base", base, "HEAD") or "").strip() if base else "")


def on_base(repo, module, base):
    """Whether the base branch has this module already. Asked of Git itself, and not of the files that could be read: a version
    that is there but cannot be read must fail the upgrade check, and never look like a new module."""
    fork = (git(repo, "merge-base", base, "HEAD") or "").strip() if base else ""
    return bool(fork and (git(repo, "ls-tree", "--name-only", fork, "--", f"{module}/__manifest__.py") or "").strip())


def without_change(repo, module, commit):
    """The module as the test-first proof installs it: [(path, content)]. Its files at that commit, or an empty module when it was
    not there, with the dependencies of today's manifest too (they are not the change) and today's tests."""
    old = {name: data for name, data in files_at(repo, module, commit) if not name.startswith(f"{module}/tests/")}
    now = read_manifest_dict(os.path.join(repo, module)) or {}
    try:
        was = ast.literal_eval(old.get(f"{module}/__manifest__.py", b"").decode("utf-8"))
    except (ValueError, SyntaxError):
        was = None
    if not isinstance(was, dict):
        old = {f"{module}/__init__.py": b""}
        was = {k: now[k] for k in ("name", "version", "license") if k in now}
    depends = [d for m in (was, now) for d in (m.get("depends") if isinstance(m.get("depends"), list) else [])]
    was["depends"] = list(dict.fromkeys(str(d) for d in depends)) or ["base"]
    old[f"{module}/__manifest__.py"] = (repr(was) + "\n").encode()
    return [*old.items(), *((f"{module}/{name}", data) for name, data in folder_files(os.path.join(repo, module)))]


class BundleProblem(Exception):
    """What the checks need cannot be sent to the sandbox."""


class Bundle:
    """The copy of one run's files that the sandbox gets: a compressed tar with plain files, folders and links that stay
    inside their own folder. Never .git (its settings can name programs to run), never a file a link points to outside."""

    def __init__(self, fileobj):
        self.tar = tarfile.open(fileobj=fileobj, mode="w:gz", compresslevel=1)
        self.bytes = self.files = 0

    def _add(self, info, data=None):
        self.files += 1
        self.bytes += info.size
        if self.files > MAX_BUNDLE_FILES or self.bytes > MAX_BUNDLE_BYTES:
            raise BundleProblem(f"the repository is too large to check (more than {MAX_BUNDLE_BYTES // 1_000_000} MB or "
                                f"{MAX_BUNDLE_FILES} files)")
        self.tar.addfile(info, data)

    def text(self, name, text):
        self.data(name, text.encode())

    def data(self, name, data):
        info = tarfile.TarInfo(name)
        info.size, info.mode = len(data), 0o644
        self._add(info, io.BytesIO(data))

    def tree(self, src, dest, leave_out=""):
        """leave_out: a folder directly in src that is not sent."""
        src = os.path.realpath(src)
        for root, dirs, names in os.walk(src):                       # links to folders are listed, never followed
            if root == src and leave_out:
                dirs[:], names = [d for d in dirs if d != leave_out], [n for n in names if n != leave_out]
            links = [d for d in dirs if os.path.islink(os.path.join(root, d))]
            dirs[:] = sorted(d for d in dirs if d not in (".git", "__pycache__") and d not in links)
            for name in sorted(names + links):
                full = os.path.join(root, name)
                if name == ".git" or name.endswith((".pyc", ".pyo")):
                    continue
                info = tarfile.TarInfo(os.path.join(dest, os.path.relpath(full, src)))
                if os.path.islink(full):
                    target = os.readlink(full)
                    if not os.path.isabs(target) and inside(full, src):
                        info.type, info.linkname = tarfile.SYMTYPE, target
                        self._add(info)
                    continue
                try:
                    fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                except OSError:
                    continue
                with os.fdopen(fd, "rb") as f:
                    st = os.fstat(f.fileno())
                    if stat.S_ISREG(st.st_mode):
                        info.size, info.mode = st.st_size, 0o755 if st.st_mode & 0o100 else 0o644
                        self._add(info, f)

    def close(self):
        self.tar.close()


def add_libraries(bundle, cwd):
    """oca.json as the sandbox reads it. A library in CHECK_LIBRARY_ROOT (automated tests only) is sent along."""
    try:
        with open(os.path.join(cwd, "oca.json"), encoding="utf-8") as f:
            data = json.load(f)
        assert isinstance(data, dict)
    except (OSError, ValueError, AssertionError):
        if os.path.exists(os.path.join(cwd, "oca.json")):
            bundle.text("oca.json", "unreadable")                   # the dependencies check says so
        return
    for key, name, folder in (("library", "oca", lambda p: p), ("enterprise", "enterprise", os.path.dirname)):
        path = library_path(cwd, data.get(key))
        if LIBRARY_ROOT and path and inside(path, LIBRARY_ROOT) and os.path.isdir(path):
            bundle.tree(folder(path), f"{SENT_LIBRARIES}/{name}")
            data[key] = os.path.normpath(f"{SENT_LIBRARIES}/{name}/{os.path.relpath(path, folder(path))}")
    bundle.text("oca.json", json.dumps(data))


class SandboxProblem(Exception):
    """The sandbox gave no usable answer."""


def ask_sandbox(url, o, request, fill):
    """Sends one request with a copy of the files to the Gate 2 sandbox. fill: adds the module's files to the bundle. Returns the
    JSON object the checks printed there, read as data: the sandbox runs code the agent wrote."""
    with tempfile.TemporaryFile() as body:
        try:
            bundle = Bundle(body)
            caller = {"caller": os.environ["CHECK_CALLER"]} if os.environ.get("CHECK_CALLER") else {}     # the agent's calls: counted there
            bundle.text("request.json", json.dumps({"module": o.module, **request, **caller}))
            if o.ts and os.path.isfile(o.ts):
                with open(o.ts, encoding="utf-8", errors="replace") as f:
                    bundle.text("ts.md", f.read())
            add_libraries(bundle, os.getcwd())
            fill(bundle)
            bundle.close()
        except BundleProblem as e:
            raise SandboxProblem(f"the Gate 2 checks cannot start: {e}")
        size = body.tell()
        body.seek(0)
        req = urllib.request.Request(url.rstrip("/") + "/check", data=body, method="POST",
                                     headers={"Content-Type": "application/gzip", "Content-Length": str(size)})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # an internal address: no proxy
        try:
            with opener.open(req, timeout=ANSWER_TIMEOUT) as resp:
                answer = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            raise SandboxProblem(f"the Gate 2 sandbox refused the check: {e.read()[:300].decode(errors='replace')}")
        except Exception as e:
            raise SandboxProblem(f"the Gate 2 sandbox ({url}) could not be reached: {e}")
    if o.report and answer.get("log") is not None:
        os.makedirs(os.path.dirname(os.path.abspath(o.report)), exist_ok=True)
        with open(o.report, "w", encoding="utf-8", errors="replace") as f:
            f.write(str(answer["log"])[:MAX_LOG_BYTES])
    try:
        data = json.loads(str(answer.get("stdout", "")).strip().splitlines()[-1])
        assert isinstance(data, dict)
    except (ValueError, IndexError, AssertionError):
        raise SandboxProblem(f"the Gate 2 sandbox gave no result: {str(answer.get('stderr', ''))[-400:]}")
    return data


def forward(url, o):
    """Runs the checks in the Gate 2 sandbox, on a copy of the files they need, and prints the result as if they had run
    here. Of its answer only the known checks count, as plain text."""
    def fill(bundle):
        bundle.tree(o.repo, "repo")
        for name, data in base_files(o.repo, o.module, o.base):
            bundle.data(f"{SENT_BASE}/{name}", data)
    data = ask_sandbox(url, o, {"skip_install": o.skip_install, "existed": on_base(o.repo, o.module, o.base)}, fill)
    reported = data.get("checks")
    if not isinstance(reported, dict):
        raise SandboxProblem("the Gate 2 sandbox gave no result")
    checks = {}
    for name in CHECKS:
        if name in GIT_CHECKS or (o.skip_install and name in INSTALL_CHECKS):
            continue
        c = reported.get(name)
        checks[name] = check(c.get("ok") is True, c.get("summary", "")) if isinstance(c, dict) else check(
            False, "the sandbox did not report this check")
    return finish(o, checks, {k: data[k] for k in ("oca", "odoo", "enterprise", "lint", "conventions", "regression", "licenses", "tests_ran") if k in data})


def texts(value, limit=2000):
    return [str(x)[:300] for x in value[:limit]] if isinstance(value, list) else []


def prove(url, o):
    """The test-first proof: do the tests fail without the change (--before)? Needs the sandbox, and Git here."""
    if git(o.repo, "cat-file", "-e", o.before + "^{commit}") is None:
        return first_result(o, f"Git does not know the commit {o.before}", {})
    path = os.path.join(o.repo, o.module)
    old = files_at(o.repo, o.module, o.before)
    before = TestFiles([(n[len(o.module) + 1:], d) for n, d in old if n.startswith(f"{o.module}/tests/")])
    tests = folder_files(path)
    now = TestFiles(tests)
    wanted = o.criteria
    if not wanted:
        try:
            with open(o.ts, encoding="utf-8") as f:
                wanted = [f"AC-{n}" for n in sorted({int(n) for n in AC_IN_SPEC.findall(f.read())})]
        except OSError:
            wanted = []
    if not wanted:
        return first_result(o, "the technical spec lists no acceptance criteria (AC-1, AC-2 ...)", {})
    if read_manifest_dict(path) is None:
        return first_result(o, "the module has no __manifest__.py that is a plain dictionary", {})

    def fill(bundle):
        bundle.tree(o.repo, "repo", leave_out=o.module)
        for name, data in without_change(o.repo, o.module, o.before):
            bundle.data(f"repo/{name}", data)
    seen = ask_sandbox(url, o, {"before_code": True}, fill).get("before_code")
    seen = seen if isinstance(seen, dict) else {"problem": "the sandbox did not report the tests"}
    was = {n[len(o.module) + 1:]: d for n, d in old}
    changed = {n for n, d in tests if was.get(n) != d}
    unknown = [str(x[1])[:300] for x in seen.get("unknown_names") or [] if isinstance(x, list) and len(x) == 2 and (not x[0] or x[0] in changed)]
    problem = str(seen.get("problem") or "")[:900] or "; ".join(unknown[:5])
    lists = lambda key: {str(k)[:300]: texts(v, 50) for k, v in seen[key].items()} if isinstance(seen.get(key), dict) else {}  # noqa: E731
    return first_result(o, problem, {} if problem else judge_tests(now, before, {
        "started": set(texts(seen.get("started"))), "skipped": set(texts(seen.get("skipped"))),
        "errors": lists("errors"), "classes": lists("classes")}, wanted))


def first_result(o, problem, criteria):
    """Prints the proof. problem: why no test could be judged."""
    missing = [f"{name}: {c['problem']}" for name, c in criteria.items() if not c["ok"]]
    if problem:
        first = check(False, f"the tests could not be judged: {problem}")
    elif missing:
        first = check(False, f"{len(missing)} of {len(criteria)} without a test that fails without the change: " + " / ".join(missing))
    else:
        first = check(True, f"{', '.join(criteria)}: a test of each fails without the change")
    return report({"module": o.module, "checks": {"test_first": first}, "criteria": criteria, "problem": problem, **index_facts(o)})


def index_facts(o):
    """Only for the runner (--facts): the fingerprints of the tests, to see later which ones changed."""
    return {"tests_index": TestFiles(folder_files(os.path.join(o.repo, o.module))).index()} if o.facts else {}


def finish(o, checks, facts):
    """Adds the checks that need Git and prints the result."""
    checks["outside_module"], changed = outside_check(o.repo, o.module, o.base)
    checks["secrets"] = secrets_check(o.repo, o.base)
    checks = {name: checks[name] for name in CHECKS if name in checks}
    ran = facts.pop("tests_ran", None)
    judged = facts.pop("licenses", None)                       # not in the agent's own run: a licence is a person's decision
    if o.facts:
        facts = {**facts, **index_facts(o), "tests_ran": texts(ran) if isinstance(ran, list) else None, **({"licenses": judged} if judged else {})}
    return report({"module": o.module, "checks": checks, "files_changed": changed, **facts})


def report(out):
    ok = all(c["ok"] for c in out["checks"].values())
    text = json.dumps({"module": out["module"], "ok": ok, **out}, ensure_ascii=False)
    print(text.encode("utf-8", "replace").decode())
    return 0 if ok else 1


def odoo_release():
    """The Odoo these checks ran on, from its own release.py (for example "16.0-20250909" or "20.0")."""
    try:
        with open(os.path.join(os.path.dirname(ODOO_ADDONS.rstrip("/")), "release.py"), encoding="utf-8") as f:
            text = f.read()
        m = re.search(r"version_info\s*=\s*\(([^)]*)\)", text)
        parts = [x.strip().strip("'\"") for x in m.group(1).split(",")] if m else []
        return ".".join(parts[:2]) + (f"-{parts[5]}" if len(parts) > 5 and parts[5] else "") if parts else ""
    except OSError:
        return ""


def arguments():
    a = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    a.add_argument("--repo", required=True)
    a.add_argument("--module", required=True)
    a.add_argument("--ts", default="")
    a.add_argument("--base", default="")
    a.add_argument("--report", default="")
    a.add_argument("--skip-install", action="store_true", help="static checks only (quick feedback while building)")
    a.add_argument("--before", default="", help="the test-first proof: the commit without the change")
    a.add_argument("--criteria", default="", help="with --before: CR-1,CR-2 instead of the spec's AC-n")
    a.add_argument("--facts", action="store_true", help="used by the runner: more facts about the tests")
    a.add_argument("--before-code", action="store_true", help="used by runner/check_server.py: the files are without the change")
    a.add_argument("--existed", action="store_true", help="used by runner/check_server.py: the base branch has the module already")
    a.add_argument("--in-sandbox", action="store_true", help="used by runner/check_server.py: on a copy without Git")
    o = a.parse_args()
    # The agent runs this script too, and it writes a file and reads others: only inside the run's workspace.
    cwd = os.getcwd()
    for name in ("repo", "ts", "report"):
        value = getattr(o, name)
        if value and not inside(value, cwd):
            a.error(f"--{name} must stay inside the run's workspace")
    if o.report and (not o.report.endswith(".log") or inside(o.report, o.repo) or os.path.islink(o.report)):
        a.error("--report must be a .log file outside the repository")
    if o.base and not BASE_REF.fullmatch(o.base):
        a.error("--base must be a branch, for example origin/main")
    if o.before and not re.fullmatch(r"[0-9a-f]{7,64}", o.before):
        a.error("--before must be a commit")
    o.criteria = [c for c in o.criteria.split(",") if c]
    if not all(re.fullmatch(r"(AC|CR)-[1-9]\d{0,5}", c) for c in o.criteria):
        a.error("--criteria must be a list such as CR-1,CR-2")
    return o


def run_before(o):
    """In the sandbox: runs the tests on the module without the change, and reports what each one did. Nothing is judged here."""
    path = os.path.join(o.repo, o.module)
    result, manifest = manifest_check(path)
    if not result["ok"]:
        return {"problem": f"the manifest: {result['summary']}"}
    problems, _ = readable(path, {})
    problems = [p for p in problems if p.startswith("tests" + os.sep)]
    if problems:
        return {"problem": "; ".join(problems[:5])}
    oca = oca_setup(os.getcwd())
    result, _, oca_paths = dependency_check(o.repo, o.module, manifest, oca)
    if not result["ok"]:
        return {"problem": f"the dependencies: {result['summary']}"}
    log, code, seconds, _ = run_odoo(o.repo, o.module, os.path.dirname(os.path.abspath(o.report)), o.report, oca_paths,
                                     oca["enterprise"] if oca["edition"] == "enterprise" else "", measure=False)
    result = install_check(log, code, seconds)
    if not result["ok"]:
        return {"problem": "the tests cannot be loaded, or the module does not install without the change: "
                           + (final_error(log.splitlines()) if "Traceback (most recent" in log else result["summary"])}
    seen = read_log(log, o.module)
    return {"started": sorted(seen["started"]), "skipped": sorted(seen["skipped"]), "errors": seen["errors"],
            "classes": seen["classes"], "unknown_names": unknown_names(path)}


def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def run_here(o, base_root):
    """The checks themselves, except those that need Git. base_root: a folder with the module as it is on the base
    branch, if it is there. Returns (checks, facts)."""
    path = os.path.join(o.repo, o.module)
    checks, ran, regressions = {}, None, None
    checks["manifest"], manifest = manifest_check(path)
    installable, lint_facts, findings = False, {}, []
    if os.path.isdir(path):
        checks["lint"], installable, lint_facts = lint_check(path, manifest, base_root)
        checks["conventions"], findings = conventions_check(path, manifest, base_root)
    else:
        checks["lint"] = check(False, "no module folder")
    oca = oca_setup(os.getcwd())
    oca_facts, oca_paths = {"repos": dict(oca["commits"]), "dependencies": []}, []
    enterprise = oca["enterprise"] if oca["edition"] == "enterprise" else ""
    if checks["manifest"]["ok"]:
        checks["dependencies"], oca_facts, oca_paths = dependency_check(o.repo, o.module, manifest, oca)
    else:
        checks["dependencies"] = check(False, "not run: fix the manifest first")
    if o.skip_install:
        pass
    elif checks["manifest"]["ok"] and installable and checks["dependencies"]["ok"]:
        workdir = os.path.dirname(os.path.abspath(o.report)) if o.report else os.getcwd()
        fresh = Database(workdir, o.module)
        try:
            checks["install"], checks["tests"], checks["coverage"], ran = install_and_test(
                o.repo, o.module, workdir, o.report, oca_paths, enterprise, fresh)
            first = "the module does not install" if not checks["install"]["ok"] else "" if checks["tests"]["ok"] else "the module's own tests have to pass first"
            if first:
                checks.update({name: check(False, f"not run: {first}") for name in regression.CHECKS})
            else:
                checks_more, regressions = regression.run(sys.modules[__name__], o.repo, o.module, manifest, base_root, o.existed, workdir, oca,
                                                          oca_paths, enterprise, o.report, read_text(o.ts), fresh)
                checks.update(checks_more)
        finally:
            fresh.close()
    else:
        first = "the dependencies" if checks["manifest"]["ok"] and installable else "the manifest and lint problems"
        for name in INSTALL_CHECKS:
            checks[name] = check(False, f"not run: fix {first} first")
    checks["ac_tests"] = ac_check(path, o.ts, ran)
    facts = {"oca": oca_facts, "odoo": odoo_release(), "lint": lint_facts, "conventions": findings,
             "tests_ran": None if ran is None else sorted(".".join(t) for t in ran)}
    # who has to look at a licence: said to people, never a reason to fail
    facts["licenses"] = {"own": licences.licence_of(manifest), "found": licences.judge(o.module, manifest, oca.get("index") or {},
                         read_manifest_dict(os.path.join(base_root, o.module)) if base_root else None)}
    if regressions:
        facts["regression"] = regressions
    if enterprise:
        facts["enterprise"] = {"commit": oca["enterprise_commit"],
                               "dependencies": sorted(oca.get("enterprise_used", {}).values(),
                                                      key=lambda d: (not d["direct"], d["module"]))}
    return checks, facts


def main():
    o = arguments()
    if not MODULE_NAME.fullmatch(o.module):
        return report({"module": o.module, "checks": {
            "manifest": check(False, f"{o.module!r} is not a valid Odoo module name (lower case, digits, _)")}})
    if o.in_sandbox and o.before_code:
        return report({"module": o.module, "checks": {}, "before_code": run_before(o)})
    if o.in_sandbox:
        checks, facts = run_here(o, SENT_BASE)
        return report({"module": o.module, "checks": checks, **facts})
    url = os.environ.get("ODOO_CHECK_URL")
    if o.before and not url:
        print("the test-first proof needs the Gate 2 sandbox (ODOO_CHECK_URL)", file=sys.stderr)
        return 2
    if url:
        try:
            return prove(url, o) if o.before else forward(url, o)
        except SandboxProblem as e:
            print(e, file=sys.stderr)
            return 2
    o.existed = on_base(o.repo, o.module, o.base)
    with tempfile.TemporaryDirectory(prefix="base-") as folder:
        for name, data in base_files(o.repo, o.module, o.base):
            path = os.path.join(folder, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
        return finish(o, *run_here(o, folder))


if __name__ == "__main__":
    sys.exit(main())
