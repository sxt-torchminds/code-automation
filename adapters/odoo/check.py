"""
Gate 2 for Odoo: the automated checks a build must pass before anyone reviews it.

    python3 /runner/adapters/odoo/check.py --repo repo --module x_sale_credit_limit \
        --ts report/ts_approved.md --base origin/main [--report report/check-1.log]

Prints one JSON object: {"module": ..., "ok": true|false, "checks": {name: {"ok": bool, "summary": str}}}, the
shape of result.schema.json "checks". The agent runs it while it builds; the runner runs it once more after the
agent has finished, and that run is the one Gate 2 judges.

Checks (framework, "Gate 2 checks for Odoo"):
  manifest        the module folder has a valid __manifest__.py for this Odoo version (version, license, depends)
  lint            every Python file compiles; every XML and CSV data file parses
  conventions     the rules a script can judge (conventions.py: this version's syntax, access rights of new models, no
                  commit, no secrets, SQL with parameters ...), on what the change touched; minor notes never fail it
  dependencies    every module it depends on (and theirs, all the way down) is a standard Odoo module, a module of the
                  client's repository, or a module of one of the client's OCA repositories, installable on this
                  series, with the Python packages it needs installed
  install         the module installs in a fresh, throwaway database (with the client's OCA modules it depends on)
  tests           the module's own tests run and pass (at least one test)
  coverage        80% or more of the module's Python code runs during the tests (tests and manifest excluded)
  outside_module  no file outside the module folder changed
  ac_tests        every acceptance criterion ID (AC-n) in the technical spec appears in at least one test

This is the stand-in shipped with the runner until the Odoo adapter (pre-commit with pylint-odoo, etc.) replaces
it; the output shape stays the same. The database server is the odoo-test-db service; its password comes from
the environment (PGPASSWORD), never from the command line.

Where it runs: installing the module executes code the agent wrote, so with ODOO_CHECK_URL set (the runner), this
script only forwards its arguments to the Gate 2 sandbox (runner/check_server.py, a container with no secrets and no
internet) and prints its answer. Without it the checks run here, with a minimal environment for Odoo.

OCA: the client's OCA repositories come from oca.json in the run's workspace (the working directory), which the runner
writes before every stage and the agent cannot change: {"library": "/refs/oca-20.0", "repos": ["partner-contact"]}.
The repositories the module's dependencies come from are added to the addons path; coverage and outside_module still
judge only the module itself. Without oca.json (or with no repos) the checks are exactly those of a client without OCA.
The output then also has "oca": {"repos": {repo: commit}, "dependencies": [{module, repo, commit, license, direct}]}.

Versions and editions: the same script runs in each series' sandbox (ODOO_SERIES and ODOO_ADDONS say which Odoo).
oca.json also says the client's edition and where this series' Odoo Enterprise copy is ("enterprise", empty when it is
not configured). For an Enterprise client the Enterprise modules are on the addons path, ahead of Community, as in
production. A Community client may never depend on an Enterprise module: the dependencies check says so plainly.
The output also has "conventions": every finding of that check ({severity, rule, file, line, message}), minor notes too.
The output then has "enterprise": {"commit": ..., "dependencies": [{module, license, direct}]} when it is used.
Runs on the Python of each supported Odoo (3.9 for 16.0 and newer).
"""
import argparse
import ast
import csv
import fcntl
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))      # the sandbox runs python3 -I, which leaves it out
import conventions                                                  # noqa: E402  (next to this script)

ODOO_SERIES = os.environ.get("ODOO_SERIES", "20.0")
ODOO_ADDONS = os.environ.get("ODOO_ADDONS", "/usr/lib/python3/dist-packages/odoo/addons")
DB_HOST = os.environ.get("ODOO_TEST_DB_HOST", "odoo-test-db")
DB_USER = os.environ.get("ODOO_TEST_DB_USER", "odoo")
COVERAGE_NEEDED = int(os.environ.get("COVERAGE_NEEDED", "80"))
INSTALL_TIMEOUT = int(os.environ.get("CHECK_INSTALL_TIMEOUT", "1500"))
LICENSES = {"LGPL-3", "AGPL-3", "GPL-2", "GPL-2 or later", "GPL-3", "GPL-3 or later", "OEEL-1", "OPL-1",
            "Other OSI approved licence", "Other proprietary"}
# Where an OCA library may be: the shared one (/refs), or a test library inside a run folder (/work).
OCA_ROOTS = ("/refs/", "/work/")
REPO_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")
LOCK_WAIT = int(os.environ.get("CHECK_LOCK_WAIT", "600"))


def check(ok, summary):
    return {"ok": bool(ok), "summary": str(summary)[:1000]}


def git(repo, *args):
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else ""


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
    if data.get("license") not in LICENSES:
        problems.append(f"license {data.get('license')!r} is not a licence Odoo knows")
    if not isinstance(data.get("depends", []), list):
        problems.append("depends is not a list")
    if not os.path.isfile(os.path.join(path, "__init__.py")):
        problems.append("no __init__.py")
    return (check(not problems, "; ".join(problems) or f"{data['name']} {data['version']}, {data['license']}"), data)


def lint_check(path, manifest):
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
    for listed in [*manifest.get("data", []), *manifest.get("demo", [])]:
        if not os.path.isfile(os.path.join(path, listed)):
            problems.append(f"{listed}: listed in the manifest but missing")
    if problems:
        return check(False, f"{len(problems)} problem(s): " + "; ".join(problems[:8]))
    return check(True, f"{files} files: Python compiles, XML and CSV parse, every manifest data file exists")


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


def oca_setup(cwd):
    """The client's OCA repositories for this run (oca.json, written by the runner), as
    {"library", "repos": {name: path}, "commits": {name: commit}, "others": {module: repo}, "problems": [...]}."""
    setup = {"library": "", "repos": {}, "commits": {}, "others": {}, "problems": [], "edition": "community",
             "enterprise": "", "enterprise_commit": "", "enterprise_modules": {}}
    path = os.path.join(cwd, "oca.json")
    if not os.path.isfile(path):
        return setup
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        names = [str(n) for n in data.get("repos") or []]
        lib = os.path.realpath(str(data["library"])) if data.get("library") else ""
        setup["edition"] = "enterprise" if str(data.get("edition", "")).lower() == "enterprise" else "community"
        ent = os.path.realpath(str(data["enterprise"])) if data.get("enterprise") else ""
    except (OSError, ValueError, AttributeError):
        setup["problems"].append("oca.json in the run's workspace cannot be read")
        return setup
    # this series' Odoo Enterprise copy: on the addons path for an Enterprise client; for a Community client only
    # to say plainly that a dependency is an Enterprise module
    if ent and any((ent + "/").startswith(root) for root in OCA_ROOTS) and os.path.isdir(ent):
        setup["enterprise"] = ent
        setup["enterprise_modules"] = modules_in(ent)
        try:
            with open(os.path.join(os.path.dirname(ent), "manifest.json"), encoding="utf-8") as f:
                setup["enterprise_commit"] = str(((json.load(f).get("repos") or {}).get("enterprise") or {}).get("commit") or "")
        except (OSError, ValueError, AttributeError):
            pass
    if not (os.path.isabs(lib) and any((lib + "/").startswith(root) for root in OCA_ROOTS) and os.path.isdir(lib)):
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
        full = os.path.join(lib, name)
        if not REPO_NAME.match(name) or ".." in name:
            setup["problems"].append(f"{name!r} is not an OCA repository name")
        elif not os.path.isdir(full):
            setup["problems"].append(f"OCA repository {name} is on the client's list but not in the OCA library yet")
        else:
            setup["repos"][name] = full
            setup["commits"][name] = str((manifest.get(name) or {}).get("commit") or "")
    # modules of other OCA repositories in the library: only to say where a missing module could come from
    try:
        for other in sorted(os.listdir(lib)):
            if other not in setup["repos"] and not other.startswith(".") and os.path.isdir(os.path.join(lib, other)):
                for module in modules_in(os.path.join(lib, other)):
                    setup["others"].setdefault(module, other)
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
    Returns (check, OCA facts, OCA paths); the Enterprise modules used are in oca["enterprise_used"]."""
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


def install_and_test(repo, module, workdir, log_path, oca_paths=(), library="", enterprise=""):
    """Installs the module with its tests in a fresh database under coverage. Returns three checks. oca_paths: the
    client's OCA repositories the module's dependencies come from (on the addons path; never measured). enterprise:
    Odoo Enterprise's addons folder for an Enterprise client (ahead of Community, as in production; never measured)."""
    db = f"ca_{re.sub(r'[^a-z0-9]', '_', module.lower())[:30]}_{uuid.uuid4().hex[:8]}"
    data_dir = os.path.join(workdir, f".odoo-data-{db}")
    cov_file = os.path.join(workdir, f".coverage-{db}")
    module_path = os.path.join(os.path.abspath(repo), module)
    http_port, gevent_port = free_ports(2)
    cmd = ["coverage", "run", f"--data-file={cov_file}", f"--source={module_path}",
           f"--omit={module_path}/tests/*,{module_path}/__manifest__.py",
           "/usr/bin/odoo", "server", "-c", "/dev/null", "-d", db, f"--db_host={DB_HOST}", f"--db_user={DB_USER}",
           f"--addons-path={','.join([os.path.abspath(repo), *oca_paths, *([enterprise] if enterprise else []), ODOO_ADDONS])}",
           f"--data-dir={data_dir}",
           "-i", module, "--test-enable", f"--test-tags=/{module}", "--stop-after-init", "--no-http",
           f"--http-port={http_port}", f"--gevent-port={gevent_port}",
           "--log-level=info", "--max-cron-threads=0"]
    started = time.monotonic()
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "PGPASSWORD") if k in os.environ}
    env["PYTHONDONTWRITEBYTECODE"] = "1"         # no __pycache__ left in the client's repository
    try:
        with LibraryLock(library, bool(oca_paths)), LibraryLock(os.path.dirname(enterprise), bool(enterprise)):
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=INSTALL_TIMEOUT, env=env)
        log, code = p.stdout + p.stderr, p.returncode
    except subprocess.TimeoutExpired as e:
        out = lambda v: v.decode(errors="replace") if isinstance(v, bytes) else (v or "")
        log, code = out(e.stdout) + out(e.stderr) + f"\nstopped after {INSTALL_TIMEOUT} seconds", -1
    finally:
        drop_database(db)
    seconds = round(time.monotonic() - started)
    if log_path:
        os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
        with open(log_path, "w", encoding="utf-8") as f:
            f.write(log)
    lines = log.splitlines()
    # Odoo log line: date time pid LEVEL db logger: message. The module's tests log as odoo.addons.<module>.tests...
    own = re.compile(rf"\s(INFO|WARNING|ERROR|CRITICAL) \S+ odoo\.addons\.{re.escape(module)}\.tests\b[\w.]*: (.*)$")
    started, failed = set(), set()
    for l in lines:
        m = own.search(l)
        if m and m.group(2).startswith("Starting "):
            started.add(m.group(2).split()[1])
        elif m and m.group(1) in ("ERROR", "CRITICAL") and re.match(r"(FAIL|ERROR): ", m.group(2)):
            failed.add(m.group(2).split(": ", 1)[1].strip())
    # test results of any module (other suites can run alongside) are not install problems; Odoo 16 also sums them up
    # from its module loader ("Module x: 1 failures, 0 errors of 2 tests", "At least one test failed when loading ...")
    errors = [l for l in lines if re.search(r"\s(ERROR|CRITICAL) ", l)]
    install_errors = [l for l in errors if not re.search(r" odoo\.(addons\.\w+\.tests\b|tests\b)", l)
                      and not re.search(r" odoo\.modules\.loading: (Module \w+: \d+ failures, \d+ errors of \d+ tests"
                                        r"|At least one test failed when loading the modules)", l)]
    test_errors = len(errors) > len(install_errors)
    if code == -1:
        install = check(False, f"stopped after {INSTALL_TIMEOUT} seconds")
    elif install_errors or (code != 0 and not test_errors):
        first = (install_errors or [l for l in lines if l.strip()][-1:] or ["no output"])[0]
        install = check(False, f"install failed (exit {code}): {first.strip()[-400:]}")
    else:
        install = check(True, f"installed in a fresh database in {seconds} s")
    ran = len(started | failed)
    if not install["ok"]:
        tests = check(False, "not run: the module did not install")
    elif ran == 0:
        tests = check(False, "no test of the module ran (tests must be in tests/ and imported in tests/__init__.py)")
    elif failed:
        tests = check(False, f"{len(failed)} of {ran} failed: " + "; ".join(sorted(failed)[:6]))
    else:
        tests = check(True, f"{ran} of {ran} passed")
    percent = None
    if os.path.exists(cov_file):
        p = subprocess.run(["coverage", "report", f"--data-file={cov_file}", "--format=total"], capture_output=True, text=True)
        if p.returncode == 0 and p.stdout.strip().isdigit():
            percent = int(p.stdout.strip())
        os.remove(cov_file)
    if percent is None:
        coverage = check(False, "no coverage data (the module's code did not run)")
    else:
        coverage = check(percent >= COVERAGE_NEEDED, f"{percent}% of the module's code ran in the tests "
                                                      f"({COVERAGE_NEEDED}% needed)")
    subprocess.run(["rm", "-rf", data_dir])
    return install, tests, coverage


def fork_point(repo, base):
    """Where the run branch left the base branch, so later merges into the base do not count as changes."""
    return git(repo, "merge-base", base, "HEAD").strip() if base else ""


def conventions_check(path, repo, module, manifest, base):
    """(check, findings). A module it cannot read fails the check: Gate 2 never passes something it did not look at."""
    try:
        findings = conventions.run(path, ODOO_SERIES, manifest, repo, module, fork_point(repo, base) or base)
    except Exception as e:
        return check(False, f"the module could not be checked: {type(e).__name__}: {e}"), []
    return check(*conventions.summary(findings)), findings[:200]


def outside_check(repo, module, base):
    fork = fork_point(repo, base)
    changed = set(git(repo, "diff", "--name-only", fork or base).split()) if base else set()
    changed |= set(git(repo, "ls-files", "--others", "--exclude-standard").split())
    outside = sorted(f for f in changed if not f.startswith(module + "/"))
    if outside:
        return check(False, f"{len(outside)} file(s) outside {module}/: " + ", ".join(outside[:8])), sorted(changed)
    return check(True, f"{len(changed)} file(s) changed, all inside {module}/"), sorted(changed)


def ac_check(path, ts_path):
    try:
        ts = open(ts_path, encoding="utf-8").read() if ts_path else ""
    except OSError:
        ts = ""
    ids = sorted(set(re.findall(r"\bAC-\d+\b", ts)), key=lambda x: int(x[3:]))
    if not ids:
        return check(False, "the technical spec lists no acceptance criteria (AC-1, AC-2 ...)")
    tests = ""
    for root, _, names in os.walk(os.path.join(path, "tests")):
        for name in names:
            if name.endswith(".py"):
                tests += open(os.path.join(root, name), encoding="utf-8", errors="replace").read()
    norm = tests.replace("_", "-").upper()
    missing = [i for i in ids if i not in tests and i.replace("-", "").upper() not in norm.replace("-", "") and i not in norm]
    if missing:
        return check(False, f"no test names or docstrings mention {', '.join(missing)} (of {len(ids)})")
    return check(True, f"{ids[0]} to {ids[-1]} each have a test" if len(ids) > 1 else f"{ids[0]} has a test")


def forward(url):
    """Runs the checks in the Gate 2 sandbox and prints its answer as if they had run here."""
    body = json.dumps({"cwd": os.getcwd(), "argv": sys.argv[1:]}).encode()
    req = urllib.request.Request(url.rstrip("/") + "/check", data=body, headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # an internal address: no proxy
    try:
        with opener.open(req, timeout=INSTALL_TIMEOUT + 300) as resp:
            out = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        print(f"the Gate 2 sandbox refused the check: {e.read()[:300].decode(errors='replace')}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"the Gate 2 sandbox ({url}) could not be reached: {e}", file=sys.stderr)
        return 2
    sys.stdout.write(out.get("stdout", ""))
    sys.stderr.write(out.get("stderr", ""))
    return out.get("code", 2)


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


def main():
    if os.environ.get("ODOO_CHECK_URL"):
        return forward(os.environ["ODOO_CHECK_URL"])
    a = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    a.add_argument("--repo", required=True)
    a.add_argument("--module", required=True)
    a.add_argument("--ts", default="")
    a.add_argument("--base", default="")
    a.add_argument("--report", default="")
    a.add_argument("--skip-install", action="store_true", help="static checks only (quick feedback while building)")
    o = a.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,62}", o.module):
        print(json.dumps({"module": o.module, "ok": False, "checks": {
            "manifest": check(False, f"{o.module!r} is not a valid Odoo module name (lower case, digits, _)")}}))
        return 1
    path = os.path.join(o.repo, o.module)
    checks = {}
    checks["manifest"], manifest = manifest_check(path)
    checks["lint"] = lint_check(path, manifest) if os.path.isdir(path) else check(False, "no module folder")
    findings = []
    if os.path.isdir(path):
        checks["conventions"], findings = conventions_check(path, o.repo, o.module, manifest, o.base)
    oca = oca_setup(os.getcwd())
    oca_facts, oca_paths = {"repos": dict(oca["commits"]), "dependencies": []}, []
    enterprise = oca["enterprise"] if oca["edition"] == "enterprise" else ""
    if checks["manifest"]["ok"]:
        checks["dependencies"], oca_facts, oca_paths = dependency_check(o.repo, o.module, manifest, oca)
    else:
        checks["dependencies"] = check(False, "not run: fix the manifest first")
    if o.skip_install:
        pass
    elif checks["manifest"]["ok"] and checks["lint"]["ok"] and checks["dependencies"]["ok"]:
        checks["install"], checks["tests"], checks["coverage"] = install_and_test(
            o.repo, o.module, os.path.dirname(os.path.abspath(o.report)) if o.report else os.getcwd(), o.report,
            oca_paths, oca["library"], enterprise)
    else:
        first = "the dependencies" if checks["manifest"]["ok"] and checks["lint"]["ok"] else "the manifest and lint problems"
        for name in ("install", "tests", "coverage"):
            checks[name] = check(False, f"not run: fix {first} first")
    checks["outside_module"], changed = outside_check(o.repo, o.module, o.base)
    checks["ac_tests"] = ac_check(path, o.ts)
    ok = all(c["ok"] for c in checks.values())
    out = {"module": o.module, "ok": ok, "checks": checks, "files_changed": changed, "oca": oca_facts,
           "odoo": odoo_release(), "conventions": findings}
    if enterprise:
        out["enterprise"] = {"commit": oca["enterprise_commit"],
                             "dependencies": sorted(oca.get("enterprise_used", {}).values(),
                                                    key=lambda d: (not d["direct"], d["module"]))}
    print(json.dumps(out, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
