"""
The shared reference library: read-only copies of OCA repositories (and, when configured, Odoo Enterprise), one folder
per Odoo series (16.0, 20.0).

    /refs/oca-<series>/<repo>/          a shallow clone (--depth 1) of github.com/OCA/<repo>, branch <series>
    /refs/oca-<series>/manifest.json    what the library holds: per repository the commit, when it was synced, its
                                        modules (version, licence, depends, installable, Python packages) and the
                                        Python packages it needs; per repository that could not be synced, why
    /refs/oca-<series>/pinned/<repo>/<commit>/   a copy of exactly that commit, without Git data, for the clients and runs
                                        fixed at it; <commit>.json next to it holds what manifest.json holds per repository
    /refs/oca-<series>/.lock            Gate 2 holds it shared while it installs; an update holds it exclusively

    /refs/enterprise-<series>/enterprise/   Odoo Enterprise on the series branch (only when configured: it is private
                                        and licensed; see "Enterprise" below), with its own manifest.json and .lock

OCA code is public, so one copy serves every client. Which OCA modules a client's code may DEPEND on is a separate,
per-client list (ca_clients.oca_repos in n8n): this library only makes the code available to read and to install.

Fixed commits: a client's list names each repository with the commit the client runs, "partner-contact@<40 characters>".
Its runs read, install and test the pinned copy of that commit and nothing else. The copy above it moves with every sync;
it is only for proposals and for the names of modules the client does not have. A pinned copy is made once, never changed,
and never replaced by another commit when it cannot be fetched.

Who runs it:
  - the service oca-sync (python3 refs_sync.py serve): the only container that may write /refs. It holds no secret
    and reaches GitHub through the egress proxy. The runner and the Gate 2 sandbox mount /refs read-only.
        GET  /health                {"ok": true, ...}
        GET  /status                the manifest
        POST /sync                  {"repos": [...], "pins": ["<repo>@<commit>"], "all": false, "wait": true}  -> the sync report
        POST /prune                 {"series": "20.0", "keep": ["<repo>@<commit>"]}  removes every other pinned copy
    "all" also updates every repository already in the library; the framework's reference list (OCA_REFERENCE_REPOS)
    is always included. One sync runs at a time; a second request waits for it.
  - the runner imports it to read the manifest and to check repositories on GitHub (remote_branch).
  - by hand:  python3 refs_sync.py sync partner-contact server-ux@<commit>     python3 refs_sync.py status

What is never done here: Python packages that OCA modules need (external_dependencies) are reported, not installed.
A repository without a branch for the series (not ported yet) is reported, and the others go on. Whether a package is
installed can only be told for the series this image runs (ODOO_VERSION); for another series it is left open (null) and
that series' Gate 2 sandbox checks it.

Enterprise: Odoo Enterprise is not public. It is synced only when a read-only credential is given: a GitHub token in
/run/odoo-enterprise/token (secrets/odoo-enterprise/token) for ODOO_ENTERPRISE_GIT_URL (default
https://github.com/odoo/enterprise.git, or the company's own mirror). The token goes to git in the environment
(an HTTP header), never in a URL, a file of the library or a log. Without it, Enterprise clients are checked with Odoo
Community only, and the runner says so.
"""
import base64
import ast
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SERIES = os.environ.get("ODOO_VERSION", "20.0")             # the series this image runs (its Python is that Odoo's)
# The Odoo series the framework supports: one OCA library (and Enterprise copy) per series.
SUPPORTED_SERIES = [x.strip() for x in os.environ.get("ODOO_SERIES_SUPPORTED", "20.0,16.0").split(",") if x.strip()]
ENTERPRISE_GIT_URL = os.environ.get("ODOO_ENTERPRISE_GIT_URL", "").strip()
ENTERPRISE_DEFAULT_URL = "https://github.com/odoo/enterprise.git"
ENTERPRISE_TOKEN_FILE = os.environ.get("ODOO_ENTERPRISE_TOKEN_FILE", "/run/odoo-enterprise/token")
REFS_DIR = os.environ.get("REFS_DIR", "/refs")
# Where OCA repositories come from. Tests point this at local git repositories (file://...).
OCA_GIT_URL = os.environ.get("OCA_GIT_URL", "https://github.com/OCA/{repo}.git")
REFERENCE_REPOS = os.environ.get("OCA_REFERENCE_REPOS", "")
PORT = int(os.environ.get("REFS_SYNC_PORT", "8090"))
GIT_TIMEOUT = int(os.environ.get("REFS_GIT_TIMEOUT", "600"))
LOCK_WAIT = int(os.environ.get("REFS_LOCK_WAIT", "1800"))      # seconds an update waits for running Gate 2 installs
REPO_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")
COMMIT = re.compile(r"^[0-9a-f]{40}$")
PINNED = "pinned"                                              # the folder of a library that holds the fixed commits
PRUNE_WAIT = int(os.environ.get("REFS_PRUNE_WAIT", "30"))      # seconds the clean-up waits; busy then: next week
NOT_MODULES = {"setup", ".git", ".github"}
SYNC_LOCK = threading.Lock()


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(event, **fields):
    print(json.dumps({"ts": now_iso(), "event": event, **fields}, ensure_ascii=False), flush=True)


def library(series=None, root=None):
    """The folder of one series' OCA library, e.g. /refs/oca-20.0."""
    return os.path.join(root or REFS_DIR, f"oca-{series or SERIES}")


def enterprise_library(series=None, root=None):
    """The folder of one series' Enterprise copy, e.g. /refs/enterprise-16.0 (the modules are in .../enterprise/)."""
    return os.path.join(root or REFS_DIR, f"enterprise-{series or SERIES}")


def enterprise_source():
    """(url, token) of Odoo Enterprise, or ("", "") when it is not configured. Never logs the token."""
    token = ""
    try:
        with open(ENTERPRISE_TOKEN_FILE, encoding="utf-8-sig") as f:
            token = f.read().strip()
    except OSError:
        pass
    url = ENTERPRISE_GIT_URL or (ENTERPRISE_DEFAULT_URL if token else "")
    return url, token


def auth_env(token):
    """git configuration in the environment: the token as an HTTP header (never in a URL or on the command line)."""
    if not token:
        return {}
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"}


def safe_url(url):
    """A URL without any user or password in it, to show."""
    return re.sub(r"//[^/@]*@", "//", str(url))


def entries(value):
    """'partner-contact@<commit>, OCA/server-ux' or a list -> [('partner-contact', '<commit>'), ('server-ux', '')]: each
    repository with its fixed commit ('' when none is given), lower case, no duplicates, in order. The same repository may
    stand there with several commits (two clients). Raises ValueError saying what is wrong with every bad entry."""
    items = value if isinstance(value, list) else re.split(r"[,\s;]+", str(value or ""))
    out, bad, short = [], [], []
    for item in items:
        name, at, commit = str(item).strip().lower().rstrip("/").partition("@")
        name = re.sub(r"\.git$", "", re.sub(r"^(https?://(www\.)?github\.com/)?(oca/)?", "", name.strip()))
        commit = commit.strip()
        if not name and not at:
            continue
        if not REPO_NAME.match(name) or ".." in name or name == PINNED:
            bad.append(str(item)[:100])
        elif at and not COMMIT.match(commit):
            short.append(f"{name}: {commit[:60] or 'nothing'} is not a full commit")
        elif (name, commit) not in out:
            out.append((name, commit))
    if bad or short:
        raise ValueError("; ".join(([f"not an OCA repository name: {', '.join(bad)}"] if bad else []) + (
            [", ".join(short) + " (give all 40 characters, as git rev-parse HEAD shows them)"] if short else [])))
    return out


def client_entries(value):
    """The list of ONE client or run as {repository: commit or ''}, in order: a repository has one commit there."""
    out = {}
    for name, commit in entries(value):
        if out.get(name) and commit and out[name] != commit:
            raise ValueError(f"{name} is named with two commits ({out[name][:12]} and {commit[:12]}): a client runs one")
        out[name] = out.get(name) or commit
    return out


def entry_text(name, commit):
    return f"{name}@{commit}" if commit else name


def repo_list(value):
    """The names only: 'partner-contact@<commit>, OCA/server-ux' -> ['partner-contact', 'server-ux'], in order."""
    return list(dict.fromkeys(name for name, _ in entries(value)))


def reference_repos():
    try:
        return repo_list(REFERENCE_REPOS)
    except ValueError as e:
        log("reference_repos_ignored", error=str(e))
        return []


# ---------------------------------------------------------------- reading the library

def read_manifest(path=None):
    """The library's manifest, or an empty one when nothing was synced yet."""
    path = path or library()
    try:
        with open(os.path.join(path, "manifest.json"), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data.setdefault("repos", {})
            data.setdefault("problems", {})
            return data
    except (OSError, ValueError):
        pass
    return {"series": SERIES, "library": path, "synced_at": None, "repos": {}, "problems": {}}


def pin_path(lib, repo, commit):
    return os.path.join(lib, PINNED, repo, commit)


def read_pin(lib, repo, commit):
    """What the library knows about its copy of this very commit (as an entry of the manifest), or None without one."""
    path = pin_path(lib, repo, commit)
    try:
        with open(path + ".json", encoding="utf-8") as f:
            entry = json.load(f)
    except (OSError, ValueError):
        return None
    return entry if os.path.isdir(path) and isinstance(entry, dict) and entry.get("commit") == commit else None


def list_pins(lib):
    """[(repository, commit)] of the pinned copies the library holds."""
    out, top = [], os.path.join(lib, PINNED)
    for repo in sorted(os.listdir(top)) if os.path.isdir(top) else ():
        if REPO_NAME.match(repo) and os.path.isdir(os.path.join(top, repo)):
            out += [(repo, c) for c in sorted(os.listdir(os.path.join(top, repo))) if COMMIT.match(c) and read_pin(lib, repo, c)]
    return out


def module_manifest(path):
    """A module's __manifest__.py as a dictionary, or None when it is not a plain dictionary."""
    try:
        with open(os.path.join(path, "__manifest__.py"), encoding="utf-8") as f:
            data = ast.literal_eval(f.read())
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, SyntaxError):
        return None


def requirement_name(spec):
    """'paramiko<4.0.0' -> 'paramiko' (the distribution name of a pip requirement)."""
    m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", str(spec))
    return m.group(1) if m else str(spec).strip()


def python_installed(spec):
    """Is the Python package of this requirement installed here (the runner image Gate 2 runs on)?"""
    import importlib.metadata
    import importlib.util
    name = requirement_name(spec)
    try:
        importlib.metadata.distribution(name)
        return True
    except importlib.metadata.PackageNotFoundError:
        pass
    try:
        return importlib.util.find_spec(name.replace("-", "_")) is not None
    except (ImportError, ValueError):
        return False


def scan_repo(path, series=None):
    """The modules of one repository folder: {module: {name, summary, version, license, depends, installable,
    python}}, and the Python packages they need: [{requirement, modules, installed}] (installed: null for a series
    this image does not run: that series' Gate 2 sandbox decides)."""
    modules, packages = {}, {}
    for name in sorted(os.listdir(path)):
        full = os.path.join(path, name)
        if name in NOT_MODULES or name.startswith(".") or not os.path.isdir(full):
            continue
        data = module_manifest(full)
        if data is None:
            continue
        python = [str(p) for p in (data.get("external_dependencies") or {}).get("python", [])]
        modules[name] = {"name": str(data.get("name", name))[:200], "summary": str(data.get("summary", ""))[:300],
                         "version": str(data.get("version", "")), "license": str(data.get("license", "")),
                         "depends": [str(d) for d in data.get("depends", []) if isinstance(d, str)],
                         "installable": data.get("installable", True) is not False, "python": python}
        for p in python:
            packages.setdefault(p, []).append(name)
    here = (series or SERIES) == SERIES
    return modules, [{"requirement": p, "modules": m, "installed": python_installed(p) if here else None}
                     for p, m in sorted(packages.items())]


# ---------------------------------------------------------------- git

def git(args, cwd=None, timeout=GIT_TIMEOUT, token=""):
    """One git command with hooks off and no prompt. Returns (code, output)."""
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY",
                                      "http_proxy", "NO_PROXY", "no_proxy") if k in os.environ}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/bin/true", HOME=env.get("HOME", "/tmp"), **auth_env(token))
    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "advice.detachedHead=false",
           "-c", "credential.helper=", *args]
    try:
        p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return -1, f"git {args[0]} took longer than {timeout} seconds"


def plain_git_error(text, enterprise=False):
    """Why git could not reach the repository, in plain words."""
    t = text.lower()
    if enterprise and ("authentication" in t or "401" in t or "403" in t or "not found" in t
                       or "could not read" in t or "terminal prompts disabled" in t):
        return ("the Odoo Enterprise repository could not be read with the token in secrets/odoo-enterprise/token: "
                "check that it is valid and has read access to " + safe_url(ENTERPRISE_GIT_URL or ENTERPRISE_DEFAULT_URL))
    if "could not resolve" in t or "failed to connect" in t or "timed out" in t or "longer than" in t \
            or "proxy" in t or "403" in t or "unable to access" in t and "not found" not in t:
        return f"GitHub could not be reached ({text.splitlines()[-1][:200] if text else 'no answer'})"
    return "the Odoo Enterprise repository was not found" if enterprise else "the repository does not exist on GitHub under OCA"


def remote_branch(repo, series=None, url=None, token=""):
    """Is github.com/OCA/<repo> (or the given url) there, with a branch for this series? Returns {repo, exists, branch,
    commit, problem}."""
    series = series or SERIES
    enterprise = url is not None
    url = url or OCA_GIT_URL.format(repo=repo)
    code, out = git(["ls-remote", "--heads", url, series], timeout=60, token=token)
    if code != 0:
        return {"repo": repo, "exists": False, "branch": False, "commit": None,
                "problem": plain_git_error(out, enterprise)}
    line = next((x for x in out.splitlines() if x.endswith(f"refs/heads/{series}")), "")
    if not line:
        return {"repo": repo, "exists": True, "branch": False, "commit": None,
                "problem": (f"Odoo Enterprise has no {series} branch at {safe_url(url)}" if enterprise else
                            f"OCA/{repo} has no {series} branch yet: its modules are not ported to Odoo {series}")}
    return {"repo": repo, "exists": True, "branch": True, "commit": line.split()[0], "problem": ""}


def commit_problem(repo, commit, series=None):
    """'' when this commit is on OCA/<repo>'s branch for the series, today or earlier; otherwise why it cannot be used.
    The branch's history is read (commits only, about a megabyte): GitHub also hands out commits of other branches and of
    anyone's fork of the repository, and those are not what OCA published for this version."""
    series = series or SERIES
    with tempfile.TemporaryDirectory(prefix="oca-history-") as tmp:
        code, out = git(["init", "-q", "--bare", tmp], timeout=60)
        if code == 0:
            code, out = git(["fetch", "-q", "--no-tags", "--filter=tree:0", OCA_GIT_URL.format(repo=repo),
                             f"+refs/heads/{series}:refs/heads/branch"], cwd=tmp)
        if code != 0:
            return f"the history of OCA/{repo} could not be read: {plain_git_error(out)}"
        code, out = git(["rev-list", "refs/heads/branch"], cwd=tmp)
        if code != 0:
            return f"the history of OCA/{repo} could not be read ({out[-200:]})"
        if commit in out.split():
            return ""
    return (f"OCA/{repo} has no commit {commit} on its {series} branch: give the commit the client's production runs "
            "(git rev-parse HEAD in its folder there)")


@contextmanager
def file_lock(path, exclusive, wait=LOCK_WAIT):
    """flock on a file of the library (shared for readers, exclusive for an update). Works across containers that
    share the volume. Raises TimeoutError when it cannot be taken in time."""
    fd = os.open(path, os.O_RDONLY | (os.O_CREAT if exclusive else 0), 0o644)
    try:
        end = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > end:
                    raise TimeoutError(f"the OCA library stayed in use for {wait} seconds")
                time.sleep(2)
        yield
    finally:
        os.close(fd)


def sync_repo(repo, lib, series, url=None, token=""):
    """Clones or updates one repository (an OCA one, or with url the Enterprise one). Returns (manifest entry,
    changed)."""
    enterprise = url is not None
    check = remote_branch(repo, series, url, token)
    if not check["branch"]:
        raise RuntimeError(check["problem"])
    path = os.path.join(lib, repo)
    url = url or OCA_GIT_URL.format(repo=repo)
    if os.path.isdir(os.path.join(path, ".git")):
        before = git(["rev-parse", "HEAD"], cwd=path)[1]
        git(["remote", "set-url", "origin", url], cwd=path)
        code, out = git(["fetch", "-q", "--depth", "1", "origin", f"+refs/heads/{series}:refs/remotes/origin/{series}"],
                        cwd=path, token=token)
        if code != 0:
            raise RuntimeError(f"the update could not be fetched: {plain_git_error(out, enterprise)}")
        target = git(["rev-parse", f"origin/{series}"], cwd=path)[1]
        changed = target != before
        if changed:
            with file_lock(os.path.join(lib, ".lock"), exclusive=True):       # no Gate 2 install is reading it now
                for args in (["reset", "-q", "--hard", target], ["clean", "-q", "-ffdx"]):
                    code, out = git(args, cwd=path)
                    if code != 0:
                        raise RuntimeError(f"git {args[0]} failed: {out[-300:]}")
    else:
        tmp = os.path.join(lib, f".incoming-{repo}")
        shutil.rmtree(tmp, ignore_errors=True)
        code, out = git(["clone", "-q", "--depth", "1", "--single-branch", "--branch", series, "--no-tags", url, tmp],
                        token=token)
        if code != 0:
            shutil.rmtree(tmp, ignore_errors=True)
            raise RuntimeError(f"the clone failed: {plain_git_error(out, enterprise)}")
        if os.path.exists(path):                     # a leftover without .git: replace it whole
            shutil.rmtree(path)
        os.rename(tmp, path)                         # the folder appears complete, never half-cloned
        changed = True
    return library_entry(path, git(["rev-parse", "HEAD"], cwd=path)[1], series, url), changed


def library_entry(path, commit, series, url):
    """What the library records about one copy of a repository."""
    modules, packages = scan_repo(path, series)
    requirements = []
    try:
        with open(os.path.join(path, "requirements.txt"), encoding="utf-8") as f:
            requirements = [x.strip() for x in f if x.strip() and not x.lstrip().startswith("#")]
    except OSError:
        pass
    return {"status": "ok", "commit": commit, "branch": series, "url": safe_url(url).replace(".git", ""), "synced_at": now_iso(),
            "modules": modules, "python_packages": packages, "requirements_txt": requirements[:100],
            "problem": ""}


def pin_repo(repo, commit, lib, series):
    """The library's copy of one fixed commit, made when it is not there yet. Returns (its entry, made now). It is this
    commit or an error, never another one. The folder appears complete, and no later sync touches it."""
    have = read_pin(lib, repo, commit)
    if have:
        return have, False
    path, latest = pin_path(lib, repo, commit), os.path.join(lib, repo)
    url = OCA_GIT_URL.format(repo=repo)
    # the moving copy is often at this commit: then GitHub is not needed (it is the branch, so the commit is on it)
    here = os.path.isdir(os.path.join(latest, ".git")) and git(["rev-parse", "HEAD"], cwd=latest) == (0, commit)
    if not here:
        problem = commit_problem(repo, commit, series)
        if problem:
            raise RuntimeError(problem)
    tmp = os.path.join(lib, PINNED, f".incoming-{repo}-{commit}")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    try:
        for args in (["init", "-q", tmp], ["fetch", "-q", "--no-tags", "--depth", "1", latest if here else url, commit],
                     ["checkout", "-q", "--detach", commit]):
            code, out = git(args, cwd=tmp)
            if code != 0:
                raise RuntimeError(f"commit {commit} of OCA/{repo} could not be fetched: "
                                   + (f"GitHub does not serve it any more ({out[-200:]})" if "not our ref" in out else
                                      plain_git_error(out) if args[0] == "fetch" else out[-300:]))
        if git(["rev-parse", "HEAD"], cwd=tmp) != (0, commit):
            raise RuntimeError(f"commit {commit} of OCA/{repo} could not be fetched: another one arrived")
        shutil.rmtree(os.path.join(tmp, ".git"))
        entry = library_entry(tmp, commit, series, url)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp + ".json", "w", encoding="utf-8") as f:
            json.dump(entry, f, ensure_ascii=False, indent=1)
        shutil.rmtree(path, ignore_errors=True)            # a leftover without its .json
        os.replace(tmp + ".json", path + ".json")
        os.rename(tmp, path)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return entry, True


def prune_pins(keep, series=None, root=None, wait=None):
    """Removes the pinned copies nobody uses: all but those in keep ([(repository, commit)]). Never while a Gate 2 check
    reads the library: when it stays in use, nothing is removed and the next clean-up tries again. A copy that is needed
    later after all is fetched again. Returns {"removed": [...], "kept": number, "busy": bool}."""
    lib = library(series, root)
    wait = PRUNE_WAIT if wait is None else wait
    if not SYNC_LOCK.acquire(timeout=wait):
        return {"removed": [], "kept": len(list_pins(lib)), "busy": True}
    try:
        held, wanted = list_pins(lib), {tuple(x) for x in keep}
        drop = [x for x in held if x not in wanted]
        if not drop:
            return {"removed": [], "kept": len(held), "busy": False}
        gone = []
        try:
            with file_lock(os.path.join(lib, ".lock"), exclusive=True, wait=wait):
                for repo, commit in drop:                  # out of sight at once; the slow part follows without the lock
                    path = pin_path(lib, repo, commit)
                    gone.append(os.path.join(lib, PINNED, f".removed-{repo}-{commit}"))
                    shutil.rmtree(gone[-1], ignore_errors=True)
                    os.rename(path, gone[-1])
                    os.remove(path + ".json")
        except TimeoutError:
            return {"removed": [], "kept": len(held), "busy": True}
        for path in gone:
            shutil.rmtree(path, ignore_errors=True)
        removed = [entry_text(*x) for x in drop]
        log("oca_pins_removed", series=series or SERIES, removed=removed)
        return {"removed": removed, "kept": len(held) - len(drop), "busy": False}
    finally:
        SYNC_LOCK.release()


def write_manifest(lib, data):
    tmp = os.path.join(lib, "manifest.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, os.path.join(lib, "manifest.json"))


def sync(repos=(), all_present=False, series=None, root=None, probe=False, prune=False, enterprise=False, pins=()):
    """Brings the listed repositories (plus the reference list, plus with all_present every one already there) up to
    date. One repository failing never stops the others.
    pins: ["<repo>@<commit>"], the fixed commits the library must hold a copy of; one it holds is never touched.
    probe: only trying (an agent's proposal): a repository that cannot be fetched is reported, not remembered as a
           problem of the library. prune: repos is the complete list in use (the weekly sync): problems remembered for
           any other repository are forgotten. enterprise: also bring this series' Odoo Enterprise copy up to date
           (when configured). Returns the report:
        {series, synced_at, synced: {repo: {commit, changed, modules}}, problems: {repo: reason}, python_packages:
         [{repo, requirement, modules, installed}], enterprise: {configured, commit, changed, modules, problem},
         pinned: {"<repo>@<commit>": {commit, modules, new}}, pin_problems: {"<repo>@<commit>": reason}}"""
    series = series or SERIES
    if series not in SUPPORTED_SERIES:
        raise ValueError(f"Odoo {series} is not supported (supported: {', '.join(SUPPORTED_SERIES)})")
    lib = library(series, root)
    with SYNC_LOCK:
        os.makedirs(lib, exist_ok=True)
        open(os.path.join(lib, ".lock"), "a").close()      # readers (Gate 2) lock it shared, so it must exist
        data = read_manifest(lib)
        wanted = repo_list(list(repos)) + [r for r in reference_repos() if r not in repos]
        if all_present:
            wanted += [r for r in sorted(data["repos"]) if r not in wanted]
        report = {"series": series, "library": lib, "synced_at": now_iso(), "synced": {}, "problems": {},
                  "python_packages": [], "pinned": {}, "pin_problems": {}}
        for repo, commit in entries(list(pins)):
            key = entry_text(repo, commit)
            try:
                if not commit:
                    raise RuntimeError("no commit is given")
                entry, new = pin_repo(repo, commit, lib, series)
                report["pinned"][key] = {"commit": commit, "new": new,
                                         "modules": sum(1 for m in entry["modules"].values() if m["installable"])}
                if new:
                    log("oca_commit_pinned", repo=repo, commit=commit, series=series)
            except (RuntimeError, OSError) as e:
                report["pin_problems"][key] = str(e)[:500]
                log("oca_commit_not_pinned", repo=repo, commit=commit, series=series, reason=str(e)[:500])
        for repo in wanted:
            started = time.monotonic()
            try:
                entry, changed = sync_repo(repo, lib, series)
                data["repos"][repo] = entry
                data["problems"].pop(repo, None)
                report["synced"][repo] = {"commit": entry["commit"], "changed": changed,
                                          "modules": sum(1 for m in entry["modules"].values() if m["installable"])}
                report["python_packages"] += [{"repo": repo, **p} for p in entry["python_packages"]]
                log("oca_repo_synced", repo=repo, commit=entry["commit"][:12], changed=changed,
                    modules=report["synced"][repo]["modules"], seconds=round(time.monotonic() - started, 1))
            except (RuntimeError, TimeoutError, OSError) as e:
                reason = str(e)[:500]
                report["problems"][repo] = reason
                if probe and repo not in data["repos"]:
                    log("oca_repo_probe_failed", repo=repo, reason=reason)
                    continue
                data["problems"][repo] = {"reason": reason, "at": now_iso()}
                if repo in data["repos"]:            # keep the copy we have; say it is not the latest
                    data["repos"][repo]["problem"] = reason
                log("oca_repo_not_synced", repo=repo, reason=reason)
        if prune:
            for repo in [r for r in data["problems"] if r not in wanted]:
                data["problems"].pop(repo)
                log("oca_problem_forgotten", repo=repo, reason="no client uses it any more")
        data.update(series=series, library=lib, synced_at=report["synced_at"])
        write_manifest(lib, data)
        if enterprise:
            report["enterprise"] = sync_enterprise(series, root)
        return report


def sync_enterprise(series, root=None):
    """Brings one series' Odoo Enterprise copy up to date (call with SYNC_LOCK held). Returns {configured, commit,
    changed, modules, problem}; a failure keeps the copy already there."""
    url, token = enterprise_source()
    if not url:
        return {"configured": False, "problem": "not configured: no token in secrets/odoo-enterprise/token"}
    lib = enterprise_library(series, root)
    os.makedirs(lib, exist_ok=True)
    open(os.path.join(lib, ".lock"), "a").close()
    data = read_manifest(lib)
    started = time.monotonic()
    try:
        entry, changed = sync_repo("enterprise", lib, series, url=url, token=token)
        data["repos"]["enterprise"] = entry
        data["problems"].pop("enterprise", None)
        out = {"configured": True, "commit": entry["commit"], "changed": changed, "problem": "",
               "modules": sum(1 for m in entry["modules"].values() if m["installable"])}
        log("enterprise_synced", series=series, commit=entry["commit"][:12], changed=changed, modules=out["modules"],
            seconds=round(time.monotonic() - started, 1))
    except (RuntimeError, TimeoutError, OSError) as e:
        reason = str(e)[:500]
        data["problems"]["enterprise"] = {"reason": reason, "at": now_iso()}
        if "enterprise" in data["repos"]:
            data["repos"]["enterprise"]["problem"] = reason
        out = {"configured": True, "commit": (data["repos"].get("enterprise") or {}).get("commit"), "changed": False,
               "modules": 0, "problem": reason}
        log("enterprise_not_synced", series=series, reason=reason)
    data.update(series=series, library=lib, synced_at=now_iso())
    write_manifest(lib, data)
    return out


# ---------------------------------------------------------------- the service (oca-sync)

class Handler(BaseHTTPRequestHandler):
    def reply(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self.reply(200, {"ok": os.access(REFS_DIR, os.W_OK), "series": SUPPORTED_SERIES,
                                    "library": REFS_DIR, "enterprise_configured": bool(enterprise_source()[0]),
                                    "busy": SYNC_LOCK.locked()})
        if self.path.startswith("/status"):
            series = (re.search(r"[?&]series=([0-9.]+)", self.path) or [None, SERIES])[1]
            return self.reply(200, read_manifest(library(series)))
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        if self.path not in ("/sync", "/prune"):
            return self.reply(404, {"error": "not found"})
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1_000_000)) or b"{}")
            repos = repo_list(body.get("repos") or [])
            pins = [entry_text(*x) for x in entries(body.get("pins") or [])]
            keep = entries(body.get("keep") or [])
        except (ValueError, AttributeError) as e:
            return self.reply(400, {"error": str(e)[:300]})
        if not isinstance(body, dict):
            return self.reply(400, {"error": "body must be a JSON object"})
        all_present = body.get("all") is True
        series = str(body.get("series") or SERIES)
        if series not in SUPPORTED_SERIES:
            return self.reply(400, {"error": f"Odoo {series} is not supported (supported: {', '.join(SUPPORTED_SERIES)})"})
        if self.path == "/prune":
            if not isinstance(body.get("keep"), list):       # an empty list is an answer, a missing one a mistake
                return self.reply(400, {"error": "keep: the fixed commits in use (a list)"})
            return self.reply(200, prune_pins(keep, series))
        flags = {"probe": body.get("probe") is True, "prune": body.get("prune") is True,
                 "enterprise": body.get("enterprise") is True, "series": series, "pins": pins}
        log("oca_sync_requested", repos=repos, all=all_present, wait=body.get("wait", True) is not False, **flags)
        if body.get("wait", True) is False:
            threading.Thread(target=sync, args=(repos, all_present), kwargs=flags, daemon=True).start()
            return self.reply(202, {"accepted": True, "repos": repos, "all": all_present, "series": series})
        self.reply(200, sync(repos, all_present, **flags))

    def log_message(self, *args):
        pass


def serve():
    if not os.access(REFS_DIR, os.W_OK):
        log("refs_not_writable", path=REFS_DIR, hint="the refs volume must be mounted read-write in oca-sync only")
    log("started", port=PORT, library=REFS_DIR, series=SUPPORTED_SERIES, reference_repos=reference_repos(),
        enterprise_configured=bool(enterprise_source()[0]))
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    cmd = sys.argv[1:2]
    if cmd == ["serve"]:
        serve()
    elif cmd == ["sync"]:
        named = entries(sys.argv[2:])
        print(json.dumps(sync(list(dict.fromkeys(n for n, _ in named)), all_present=not named,
                              pins=[entry_text(n, c) for n, c in named if c]), indent=1))
    elif cmd == ["status"]:
        print(json.dumps(read_manifest(), indent=1))
    else:
        raise SystemExit("usage: refs_sync.py serve | sync [repo or repo@commit ...] | status")
