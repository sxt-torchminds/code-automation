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
  install         the module installs in a fresh, throwaway database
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
"""
import argparse
import ast
import csv
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import uuid
import xml.etree.ElementTree as ET

ODOO_SERIES = os.environ.get("ODOO_SERIES", "20.0")
ODOO_ADDONS = os.environ.get("ODOO_ADDONS", "/usr/lib/python3/dist-packages/odoo/addons")
DB_HOST = os.environ.get("ODOO_TEST_DB_HOST", "odoo-test-db")
DB_USER = os.environ.get("ODOO_TEST_DB_USER", "odoo")
COVERAGE_NEEDED = int(os.environ.get("COVERAGE_NEEDED", "80"))
INSTALL_TIMEOUT = int(os.environ.get("CHECK_INSTALL_TIMEOUT", "1500"))
LICENSES = {"LGPL-3", "AGPL-3", "GPL-2", "GPL-2 or later", "GPL-3", "GPL-3 or later", "OEEL-1", "OPL-1",
            "Other OSI approved licence", "Other proprietary"}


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


def install_and_test(repo, module, workdir, log_path):
    """Installs the module with its tests in a fresh database under coverage. Returns three checks."""
    db = f"ca_{re.sub(r'[^a-z0-9]', '_', module.lower())[:30]}_{uuid.uuid4().hex[:8]}"
    data_dir = os.path.join(workdir, f".odoo-data-{db}")
    cov_file = os.path.join(workdir, f".coverage-{db}")
    module_path = os.path.join(os.path.abspath(repo), module)
    cmd = ["coverage", "run", f"--data-file={cov_file}", f"--source={module_path}",
           f"--omit={module_path}/tests/*,{module_path}/__manifest__.py",
           "/usr/bin/odoo", "server", "-c", "/dev/null", "-d", db, f"--db_host={DB_HOST}", f"--db_user={DB_USER}",
           f"--addons-path={os.path.abspath(repo)},{ODOO_ADDONS}", f"--data-dir={data_dir}",
           "-i", module, "--test-enable", f"--test-tags=/{module}", "--stop-after-init", "--no-http",
           "--log-level=info", "--max-cron-threads=0"]
    started = time.monotonic()
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "PGPASSWORD") if k in os.environ}
    try:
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
    # test results of any module (other suites can run alongside) are not install problems
    errors = [l for l in lines if re.search(r"\s(ERROR|CRITICAL) ", l)]
    install_errors = [l for l in errors if not re.search(r" odoo\.(addons\.\w+\.tests\b|tests\b)", l)]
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


def outside_check(repo, module, base):
    # from where the run branch left the base branch, so later merges into the base do not count as changes
    fork = git(repo, "merge-base", base, "HEAD").strip() if base else ""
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
    if o.skip_install:
        pass
    elif checks["manifest"]["ok"] and checks["lint"]["ok"]:
        checks["install"], checks["tests"], checks["coverage"] = install_and_test(
            o.repo, o.module, os.path.dirname(os.path.abspath(o.report)) if o.report else os.getcwd(), o.report)
    else:
        for name in ("install", "tests", "coverage"):
            checks[name] = check(False, "not run: fix the manifest and lint problems first")
    checks["outside_module"], changed = outside_check(o.repo, o.module, o.base)
    checks["ac_tests"] = ac_check(path, o.ts)
    ok = all(c["ok"] for c in checks.values())
    print(json.dumps({"module": o.module, "ok": ok, "checks": checks, "files_changed": changed}, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
