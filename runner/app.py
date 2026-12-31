"""
runner: the service that runs Claude Code for the code-automation framework.

Health check, self-test, and stage jobs with call-back to n8n. The 'ping' stage is a connection test
that does not call Claude. analyse, build, review, retro and remember run for real (stages.py: Claude Code on the
client's repository, Gate 2 checks, pull request, memory repo); a request with "simulate" gets a sample result
instead (simulate.py: no Claude, no repository, no cost).
Spec documents arrive base64-encoded in analyse requests; they are saved to /work/<run_id>/spec/ and
the job file keeps only their metadata.

  GET  /health          {"ok": true, ...}                    no token; used by the Docker healthcheck
  POST /selftest        checks Claude, the GitHub App and the egress allowlist
  POST /stage           starts a stage job (contract/request.schema.json); answers 202 at once
  GET  /jobs/<id>       state and result of one job (for troubleshooting)
  POST /runs/<id>/stop  the run was stopped in n8n: end its work here, for good (CA – scheduler, closing a stopped run)
  POST /clients/check   can the GitHub App reach a new client's code and memory repos? (CA – clients)
  POST /github/verify   is a GitHub webhook delivery signed with the app's webhook secret? (CA – GitHub events)
  POST /github/review-comments, /github/pr-status   read a pull request's review comments / state (CA – GitHub events)
  POST /refs/sync       bring OCA repositories into the shared library now (asks the oca-sync service)
  POST /refs/status     what the OCA library holds: each repository's commit, modules, problems
  POST /refs/check      do these OCA repositories exist on GitHub with a branch for this Odoo series, and are the commits
                        named with them (partner-contact@<commit>) on it?
  Every path but /health needs the header  X-Runner-Token: <secrets/runner_token>

How a stage job runs:
  1. n8n sends POST /stage with its resume URL. The runner checks it against the contract, saves the
     job to /work/jobs/<request_id>.json and answers 202 (accepted). n8n then waits in a Wait node.
  2. A worker runs the stage (at most MAX_PARALLEL_JOBS at a time; others queue). A free worker takes the
     waiting job with the highest priority (high, normal, low), the oldest first among equals. A job that has
     waited PRIORITY_AGING_MINUTES moves up one level, so a low-priority job is never stuck behind a stream
     of high ones. A running job is never interrupted for a higher one.
  3. The result (contract/result.schema.json) is POSTed to the resume URL with X-Runner-Token, so n8n
     goes on. Failed calls are retried; a result is never lost silently.
Safety nets:
  - Watchdog: a stage that runs past its time limit is stopped and reported as failed/timeout.
  - Restart or crash: a stage that was running is reported as failed/interrupted (on shutdown, or at
    the next start after a crash); queued jobs are started again; undelivered results are sent again.
  - Sending the same request_id twice never starts a second job.
  - A stopped run stays stopped: the stop is a file of its own (/work/jobs/stopped/<run_id>.json), so it survives a restart.
    Its queued stage never starts, its running one is ended (its processes and its Gate 2 check too) and asks before every
    step, push and pull request call; later stages of the run are refused.

Self-test from the command line (inside the container, so no token is needed):
  docker compose exec runner python3 /runner/app.py selftest

Secrets are files. They are never taken from a request or from the container environment, and never
written to a log:
  /run/secrets/claude_credential   an Anthropic API key (sk-ant-api...) or a Claude subscription token (sk-ant-oat...)
  /run/secrets/runner_token        shared with the n8n credential "Code runner"
  /run/secrets/odoo_test_db_password   the Gate 2 test database (odoo-test-db)
  /run/github-app/                 the GitHub App (written by scripts/github_app_setup.py):
      app.json          app id, slug and owner (not secret)
      private-key.pem   signs the app's short-lived JSON Web Tokens
      webhook-secret    GitHub signs every webhook delivery with it

GitHub access (a GitHub App, not one token per client): for each piece of work the runner asks GitHub for an
installation token that is limited to the repositories it needs and expires after an hour. The app reaches only
the repositories someone installed it on. Without the app files the runner still serves simulations; the
GitHub checks then answer "not set up".
"""
import base64
import functools
import hashlib
import hmac
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import code_version
import glossary
import refs_sync
import secret_scan
import simulate
import stages

SECRETS_DIR = os.environ.get("SECRETS_DIR", "/run/secrets")
CONTRACT_DIR = os.environ.get("CONTRACT_DIR", "/runner/contract")
JOBS_DIR = os.environ.get("JOBS_DIR", "/work/jobs")
GITHUB_APP_DIR = os.environ.get("GITHUB_APP_DIR", "/run/github-app")
GITHUB_API_URL = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
PORT = int(os.environ.get("PORT", "8000"))
VERSION = os.environ.get("FRAMEWORK_VERSION", "dev")                         # also names the images
RUNNER_VERSION = code_version.full(VERSION)                                  # exactly which code this is
N8N_PUBLIC_URL = os.environ.get("N8N_PUBLIC_URL", "").rstrip("/")
N8N_INTERNAL_URL = os.environ.get("N8N_INTERNAL_URL", "").rstrip("/")
MAX_PARALLEL_JOBS = int(os.environ.get("MAX_PARALLEL_JOBS", "1"))
MAX_QUEUED_JOBS = int(os.environ.get("MAX_QUEUED_JOBS", "20"))
PRIORITY_AGING_MINUTES = int(os.environ.get("PRIORITY_AGING_MINUTES", "60"))
PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}
JOB_RETENTION_DAYS = int(os.environ.get("JOB_RETENTION_DAYS", "30"))   # job files, run workspaces, agent sessions
CLAUDE_SESSIONS = os.path.join(os.path.expanduser("~"), ".claude", "projects")
DELETED = ".deleted-"                                                       # a folder on its way out (see prune)
RUN_FOLDER = re.compile(r"^R-\d{8}-\d{1,6}$")
RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")                  # as in contract/request.schema.json

CONTRACT_VERSION = "1"
MAX_BODY_BYTES = 60_000_000                    # 4 spec documents of 10 MB, base64-encoded (a third more), with room to spare
MAX_DOCUMENT_BYTES = 10_000_000                 # one document, decoded
MAX_WEBHOOK_BYTES = 40_000_000                  # GitHub caps a webhook payload at 25 MB (base64 adds a third)
WORK_DIR = os.environ.get("WORK_DIR", "/work")
# n8n waits 10 minutes longer than these (STAGE_WAIT_MINUTES in n8n/build_workflows.py): change both together
STAGE_TIMEOUT_MINUTES = {"ping": 5, "analyse": 60, "build": 240, "review": 90, "retro": 30, "remember": 10}
CALLBACK_RETRY_DELAYS = (0, 5, 15, 60, 300)     # seconds before each try: about 6 minutes in total
GITHUB_RETRY_DELAYS = (2, 10, 30)               # a stage's GitHub calls and git: seconds before each further try
KILL_GRACE_SECONDS = 10                         # SIGTERM first; SIGKILL if still alive after this
SIMULATED_SECONDS = 2                           # a simulated stage answers after this pause
# simulate "slow" tests n8n's wait limit: longer than that limit (1 minute) plus the minute n8n may take to notice it
SIMULATED_SLOW_SECONDS = 135

# Only these variables reach child processes; secrets are added per call, and only the ones it needs.
PASS_THROUGH = ("PATH", "LANG", "TZ", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                "NO_PROXY", "no_proxy")
# Git reads the token from the environment, so it is never written into a URL or .git/config.
GIT_CREDENTIAL_HELPER = '!f() { echo username=x-access-token; echo "password=$GH_TOKEN"; }; f'
# What the app needs on each kind of repository (the app's own permissions must include these).
CODE_REPO_PERMISSIONS = {"contents": "write", "pull_requests": "write"}
MEMORY_REPO_PERMISSIONS = {"contents": "write"}
REPO_URL = re.compile(r"^https://github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9._-]{1,100})\.git$")
BRANCH_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
NOT_ALLOWED_URL = "https://example.com"
REFS_SYNC_URL = os.environ.get("REFS_SYNC_URL", "").rstrip("/")     # the oca-sync service (the only library writer)
REFS_SYNC_TIMEOUT = int(os.environ.get("REFS_SYNC_TIMEOUT", "900"))  # a first clone of a big repository is slow


def log(event, **fields):
    """One JSON line per event on stdout (read with docker logs). Never pass a secret here."""
    print(json.dumps({"ts": now_iso(), "event": event, **fields}, ensure_ascii=False), flush=True)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_secret(name):
    with open(os.path.join(SECRETS_DIR, name), encoding="utf-8-sig") as f:
        return f.read().strip()


def secret_values():
    """Everything in the secrets folder, for the secret scan's exact comparison. Never log or return the values."""
    values = []
    for name in sorted(os.listdir(SECRETS_DIR)):
        try:
            values.append(read_secret(name))
        except (OSError, UnicodeDecodeError):
            continue                       # not a secret this service may read, so none it could give away
    return values


def claude_auth():
    """The one secret file may hold either kind of Claude credential; switching needs no code change."""
    value = read_secret("claude_credential")
    if value.startswith(("sk-ant-api", "sk-ant-svc", "sk-ant-usr")):
        return {"ANTHROPIC_API_KEY": value}, "api_key"
    if value.startswith("sk-ant-oat"):
        return {"CLAUDE_CODE_OAUTH_TOKEN": value}, "subscription_token"
    raise ValueError("claude_credential holds neither an API key (sk-ant-api...) "
                     "nor a subscription token (sk-ant-oat...)")


def base_env():
    """Minimal environment for a child process: no secrets unless the caller adds them."""
    env = {k: os.environ[k] for k in PASS_THROUGH if k in os.environ}
    env.update(HOME=os.environ.get("HOME", "/home/runner"),
               CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
               DISABLE_AUTOUPDATER="1",
               GIT_TERMINAL_PROMPT="0")
    return env


# ---------------------------------------------------------------- contract (JSON Schema)

def load_schema(name):
    with open(os.path.join(CONTRACT_DIR, name), encoding="utf-8") as f:
        return json.load(f)


_TYPES = {"string": lambda v: isinstance(v, str),
          "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
          "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
          "boolean": lambda v: isinstance(v, bool),
          "object": lambda v: isinstance(v, dict),
          "array": lambda v: isinstance(v, list),
          "null": lambda v: v is None}


def schema_errors(value, schema, path="$"):
    """Checks a value against the subset of JSON Schema the contract files use (standard library only).
    The schema files stay the one source of truth: the runner reads them, it does not copy them."""
    errors = []
    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: must be {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: must be one of: {', '.join(map(str, schema['enum']))}")
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_TYPES[t](value) for t in types):
            return errors + [f"{path}: must be {' or '.join(types)}"]
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            errors.append(f"{path}: shorter than {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: longer than {schema['maxLength']} characters")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{path}: does not match {schema['pattern']}")
    if _TYPES["number"](value):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: less than {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: more than {schema['maximum']}")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        errors += [f"{path}: '{k}' is required" for k in schema.get("required", []) if k not in value]
        if schema.get("additionalProperties") is False:
            errors += [f"{path}: '{k}' is not allowed" for k in value if k not in props]
        for k, sub in props.items():
            if k in value:
                errors += schema_errors(value[k], sub, f"{path}.{k}")
    if isinstance(value, list):
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: more than {schema['maxItems']} items")
        if schema.get("uniqueItems") and len({json.dumps(v, sort_keys=True) for v in value}) < len(value):
            errors.append(f"{path}: has the same item twice")
        if "items" in schema:
            for i, item in enumerate(value):
                errors += schema_errors(item, schema["items"], f"{path}[{i}]")
    return errors


# ---------------------------------------------------------------- GitHub App
#
# JSON Web Token (signed with the app's private key, valid 9 minutes) -> which installation covers a repo ->
# an installation token limited to the repos and permissions asked for (valid 1 hour, cached until 5 minutes
# before it expires). Tokens are kept in memory only.

class GitHubError(Exception):
    """GitHub is not set up, unreachable, or refused; the message is safe to show (no secret in it)."""


class GitHubNotSetUp(GitHubError):
    pass


TOKENS = {}                     # (installation id, repos, permissions) -> (token, expires datetime)
TOKENS_LOCK = threading.Lock()


def app_file(name):
    try:
        with open(os.path.join(GITHUB_APP_DIR, name), encoding="utf-8-sig") as f:
            return f.read().strip()
    except OSError:
        return ""


def app_config():
    raw = app_file("app.json")
    try:
        cfg = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        raise GitHubNotSetUp("the GitHub App file app.json is not valid JSON")
    if not cfg.get("app_id") or not app_file("private-key.pem"):
        raise GitHubNotSetUp("the GitHub App is not set up on this runner yet: run scripts/github_app_setup.py "
                             "(README, 'GitHub App')")
    return cfg


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def app_jwt():
    """A JSON Web Token for the app itself (RS256), as GitHub specifies: issued a minute in the past to allow
    for clock drift, valid for 9 minutes (GitHub's limit is 10)."""
    from cryptography.hazmat.primitives import hashes, serialization      # in the image (python3-cryptography)
    from cryptography.hazmat.primitives.asymmetric import padding
    cfg = app_config()
    try:
        key = serialization.load_pem_private_key(app_file("private-key.pem").encode(), password=None)
    except ValueError:
        raise GitHubNotSetUp("the GitHub App private key cannot be read: download a new one from the app's settings")
    now = int(time.time())
    head = b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64url(json.dumps({"iat": now - 60, "exp": now + 540, "iss": str(cfg["app_id"])},
                             separators=(",", ":")).encode())
    signature = key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{b64url(signature)}"


def github(method, path, auth, body=None, timeout=30, delays=(), before=None):
    """One GitHub REST call. Returns (status, parsed JSON). Network trouble raises GitHubError.

    delays: seconds to wait before each further try after a lost connection or a GitHub server error (HTTP 5xx); when
    the last try fails too, GitHubError. GitHub's refusals (4xx) are answers, never tried again. The stages pass
    GITHUB_RETRY_DELAYS; the endpoints n8n waits for ask once, to answer within its time limit (30 seconds).
    before: called before every try (the stages: raises StageStopped once the run was stopped)."""
    for tried, delay in enumerate((*delays, None), start=1):
        if before:
            before()
        try:
            status, data = github_once(method, path, auth, body, timeout)
            if status < 500 or not delays:
                return status, data
            problem = f"GitHub answered HTTP {status}: {str(data.get('message', ''))[:200]}"
        except GitHubError as e:
            problem = str(e)
        if delay is None:
            raise GitHubError(problem + (f" (tried {tried} times)" if tried > 1 else ""))
        log("github_retry", call=f"{method} {path.split('?')[0]}", tried=tried, wait_seconds=delay, error=problem)
        time.sleep(delay)


def github_once(method, path, auth, body, timeout):
    req = urllib.request.Request(GITHUB_API_URL + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None, headers={
        "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": f"code-automation-runner/{VERSION}", "Authorization": f"Bearer {auth}",
        **({"Content-Type": "application/json"} if body is not None else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        with e:
            status, raw = e.code, e.read()
    except Exception as e:
        raise GitHubError(f"GitHub could not be reached: {str(e)[:200]}")
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        data = {"message": raw[:200].decode(errors="replace")}
    return status, data


def repo_name(url):
    """'https://github.com/owner/repo.git' -> 'owner/repo'; anything else is refused."""
    m = REPO_URL.match(url or "")
    if not m:
        raise ValueError(f"not a GitHub repository address (https://github.com/<owner>/<repo>.git): {url!r}")
    return f"{m.group(1)}/{m.group(2)}"


def installation_for(repo, delays=()):
    """The id of the app installation that covers this repo, or None when the app is not installed on it."""
    status, data = github("GET", f"/repos/{repo}/installation", auth=app_jwt(), delays=delays)
    if status == 404:
        return None
    if status != 200:
        raise GitHubError(f"GitHub answered HTTP {status} for the installation of {repo}: {data.get('message', '')}")
    return data["id"]


def installation_token(installation_id, repos, permissions, delays=()):
    """A token limited to these repos (names without owner) and permissions. Raises GitHubError with GitHub's
    reason when the installation cannot grant them (a permission the app lacks, a repo it is not installed on)."""
    key = (installation_id, tuple(sorted(repos)), tuple(sorted(permissions.items())))
    with TOKENS_LOCK:
        cached = TOKENS.get(key)
        if cached and cached[1] - datetime.now(timezone.utc) > timedelta(minutes=5):
            return cached[0]
    status, data = github("POST", f"/app/installations/{installation_id}/access_tokens", auth=app_jwt(),
                          body={"repositories": sorted(repos), "permissions": permissions}, delays=delays)
    if status != 201:
        raise GitHubError(f"GitHub did not grant a token (HTTP {status}): {data.get('message', '')}")
    expires = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
    with TOKENS_LOCK:
        TOKENS[key] = (data["token"], expires)
    return data["token"]


def check_repo_access(url, permissions, branch=None, with_glossary=False):
    """What a run needs from one repository: the app is installed on it with these permissions, the repo is
    not archived, and (for the code repo) the branch runs start from exists. Returns (facts, problems).
    with_glossary (the memory repo): facts also say whether the client has a glossary; that is never a problem."""
    repo = repo_name(url)
    installation = installation_for(repo)
    if installation is None:
        return {"repo": repo, "installed": False}, [
            f"The GitHub App is not installed on {repo} (or the repository does not exist). Install the app on it: "
            "GitHub, the app's page, Install, choose the repository."]
    try:
        token = installation_token(installation, [repo.split("/")[1]], permissions)
    except GitHubError as e:
        wanted = ", ".join(f"{k}: {v}" for k, v in permissions.items())
        return {"repo": repo, "installed": True}, [f"The app cannot get {wanted} on {repo}: {e}"]
    status, info = github("GET", f"/repos/{repo}", auth=token)
    if status != 200:
        return {"repo": repo, "installed": True}, [f"{repo} could not be read (HTTP {status})."]
    facts = {"repo": repo, "installed": True, "private": info.get("private"),
             "default_branch": info.get("default_branch"), "permissions": permissions}
    problems = []
    if info.get("archived"):
        problems.append(f"{repo} is archived (read-only): unarchive it or choose another repository.")
    if branch:
        status, _ = github("GET", f"/repos/{repo}/branches/{urllib.parse.quote(branch, safe='')}", auth=token)
        facts["branch_exists"] = status == 200
        if status != 200:
            problems.append(f"Branch {branch} does not exist in {repo} (its default branch is "
                            f"{info.get('default_branch')}).")
    if with_glossary:
        facts["glossary"] = client_glossary(repo, info.get("default_branch") or "main", token)
    return facts, problems


def client_glossary(repo, branch, token):
    """Is there a glossary in this memory repository (glossary.facts)? Only read; when GitHub does not say, that is said."""
    try:
        status, data = github("GET", f"/repos/{repo}/contents/{glossary.PATH}", auth=token)
    except GitHubError as e:
        return glossary.facts(repo, branch, problem=e)
    if status == 404:
        return glossary.facts(repo, branch, None)
    if status != 200:
        return glossary.facts(repo, branch, problem=f"GitHub answered HTTP {status}")
    if not isinstance(data, dict) or data.get("encoding") != "base64":
        return glossary.facts(repo, branch, problem=f"{glossary.PATH} is not a file GitHub shows as text")
    return glossary.facts(repo, branch, base64.b64decode(data.get("content") or "").decode("utf-8", "replace"))


def glossary_answer(facts):
    """The answer's "glossary": with the starter when somebody has to fill it in."""
    return {"glossary": {**facts, "path": glossary.PATH, **({"starter": glossary.STARTER} if facts["state"] in ("missing", "empty") else {})}} if facts else {}


def check_client(body):
    """POST /clients/check: can the app reach a new client's two repositories, and are its OCA repositories
    (oca_repos, optional) on GitHub with a branch for this Odoo series, and any commit named with one on that branch?
    'simulate' (tests) answers without GitHub:
    ok, or not_installed (the memory repo lacks the app); OCA names as in simulated_oca_check; a memory repo whose name ends in
    -no-glossary, -starter-glossary or -unread-glossary has none, the untouched starter, or one that cannot be read."""
    errors = []
    for k in ("code_repo", "memory_repo"):
        try:
            repo_name(body.get(k))
        except ValueError as e:
            errors.append(f"$.{k}: {e}")
    branch = body.get("default_branch") or "main"
    if not (isinstance(branch, str) and BRANCH_NAME.match(branch)) or ".." in branch:
        errors.append("$.default_branch: not a valid branch name")
    if body.get("code_repo") and body.get("code_repo") == body.get("memory_repo"):
        errors.append("$.memory_repo: must be a different repository from the code repo")
    if body.get("simulate") not in (None, "ok", "not_installed"):
        errors.append("$.simulate: must be ok or not_installed")
    try:
        oca = refs_sync.client_entries(body.get("oca_repos") or [])
    except ValueError as e:
        errors.append(f"$.oca_repos: {e}")
    series, bad = series_of(body)
    if bad:
        errors += bad[1]["details"]
    if body.get("edition") not in (None, "community", "enterprise"):
        errors.append("$.edition: must be community or enterprise")
    if errors:
        return 400, {"error": "request breaks the contract", "details": errors}
    oca_facts, oca_problems = oca_check(oca, bool(body.get("simulate")), series)
    # Enterprise clients: is this version's Odoo Enterprise available to the checks? Information, never a refusal
    # (without it the client's builds are checked with Community only, and the runner says so).
    enterprise = {}
    if body.get("edition") == "enterprise":
        enterprise = ({"present": False, "commit": "", "problem": "not configured: no token in "
                       "secrets/odoo-enterprise/token (simulated)"} if body.get("simulate") else enterprise_state(series))
        if not enterprise["present"] and not body.get("simulate"):
            report = oca_sync([], series=series, enterprise=True)          # configured since? fetch it now
            enterprise = enterprise_state(series) if "error" not in report else {**enterprise, "problem": report["error"]}
            enterprise["problem"] = enterprise["problem"] or (report.get("enterprise") or {}).get("problem", "")
    if body.get("simulate"):
        code, memory = repo_name(body["code_repo"]), repo_name(body["memory_repo"])
        facts = {"code_repo": {"repo": code, "installed": True, "private": True, "default_branch": branch,
                               "branch_exists": True, "permissions": CODE_REPO_PERMISSIONS},
                 "memory_repo": {"repo": memory, "installed": body["simulate"] == "ok", "private": True,
                                 "default_branch": "main", "permissions": MEMORY_REPO_PERMISSIONS}}
        problems = [] if body["simulate"] == "ok" else [
            f"The GitHub App is not installed on {memory} (or the repository does not exist). Install the app on "
            "it: GitHub, the app's page, Install, choose the repository. (simulated)"]
        problems += oca_problems
        return 200, {"ok": not problems, "simulated": True, "problems": problems, **facts, "oca_repos": oca_facts,
                     "series": series, **({"enterprise": enterprise} if enterprise else {}),
                     **glossary_answer(simulate.glossary_facts(memory) if body["simulate"] == "ok" else None)}
    try:
        code_facts, code_problems = check_repo_access(body["code_repo"], CODE_REPO_PERMISSIONS, branch)
        memory_facts, memory_problems = check_repo_access(body["memory_repo"], MEMORY_REPO_PERMISSIONS, with_glossary=True)
    except GitHubNotSetUp as e:
        return 503, {"error": str(e)}
    except GitHubError as e:
        return 502, {"error": str(e)}
    problems = code_problems + memory_problems + oca_problems
    glossary_facts = memory_facts.pop("glossary", None)
    log("client_checked", code_repo=code_facts["repo"], memory_repo=memory_facts["repo"], oca_repos=list(oca), series=series,
        ok=not problems)
    return 200, {"ok": not problems, "simulated": False, "problems": problems,
                 "code_repo": code_facts, "memory_repo": memory_facts, "oca_repos": oca_facts, "series": series,
                 **({"enterprise": enterprise} if enterprise else {}), **glossary_answer(glossary_facts)}


# ---------------------------------------------------------------- the OCA library (/refs, see refs_sync.py)
#
# The runner reads the library (read-only volume) and asks the oca-sync service to change it. 'simulate' (tests)
# answers without GitHub: a repository whose name ends in -unported has no branch for the series, one whose name
# contains "nonexistent" does not exist, and a commit of 40 zeros is on no branch.

def simulated_oca_check(repo, series=None, commit=""):
    series = series or stages.ODOO_SERIES
    if "nonexistent" in repo:
        return {"repo": repo, "exists": False, "branch": False, "commit": None,
                "problem": "the repository does not exist on GitHub under OCA (simulated)"}
    if repo.endswith("-unported"):
        return {"repo": repo, "exists": True, "branch": False, "commit": None,
                "problem": f"OCA/{repo} has no {series} branch yet: its modules are not ported to Odoo {series} (simulated)"}
    latest = hashlib.sha1(f"{repo}@{series}".encode()).hexdigest()
    return {"repo": repo, "exists": True, "branch": True, "commit": commit or latest, "latest": latest,
            "problem": f"OCA/{repo} has no commit {commit} on its {series} branch (simulated)" if commit == "0" * 40 else ""}


def one_oca_check(repo, commit, simulated, series):
    """One repository: its facts, with "latest" (the branch's current commit) and "commit": the one named with it, checked
    to be on that branch, or the current one when none is named."""
    if simulated:
        return simulated_oca_check(repo, series, commit)
    fact = refs_sync.remote_branch(repo, series)
    latest = fact["commit"]
    if commit and not fact["problem"] and commit != latest:
        fact.update(commit=commit, problem=refs_sync.commit_problem(repo, commit, series))
    return {**fact, "latest": latest}


def oca_check(repos, simulated=False, series=None):
    """Each repository ({name: commit or ''}): there on GitHub under OCA, with a branch for this Odoo series, and its commit
    on that branch? Returns (facts, problems)."""
    series = series or stages.ODOO_SERIES
    with ThreadPoolExecutor(8) as pool:
        facts = list(pool.map(lambda x: one_oca_check(x[0], x[1], simulated, series), dict(repos).items()))
    return facts, [f"OCA/{f['repo']}: {f['problem']}." for f in facts if f["problem"]]


def series_of(body, key="version"):
    """The Odoo series a request is about ("version", as in the client profile; default 20.0): (series, None), or
    (None, 400 answer) when the framework does not support it."""
    series = str(body.get(key) or stages.ODOO_SERIES)
    if series not in stages.ODOO_VERSIONS:
        return None, (400, {"error": "request breaks the contract", "details": [
            f"$.{key}: Odoo {series} is not supported (supported: {', '.join(stages.ODOO_VERSIONS)})"]})
    return series, None


def enterprise_state(series):
    """This series' Odoo Enterprise copy, from the library: {present, commit, problem}."""
    path = stages.enterprise_addons(series)
    data = refs_sync.read_manifest(os.path.dirname(path))
    entry = data["repos"].get("enterprise") or {}
    problem = (data["problems"].get("enterprise") or {}).get("reason", "")
    return {"present": os.path.isdir(path), "commit": entry.get("commit", ""), "problem": problem}


def oca_service(path, body=None, timeout=30):
    """A call to the oca-sync service. Returns (HTTP status, answer); (0, {error}) when it cannot be reached."""
    if not REFS_SYNC_URL:
        return 0, {"error": "REFS_SYNC_URL is not set: the runner has no OCA library service"}
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(REFS_SYNC_URL + path, data=data, method="GET" if body is None else "POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"error": f"HTTP {e.code}"}
    except Exception as e:
        return 0, {"error": f"The OCA library service could not be reached ({str(e)[:200]})"}


def oca_sync(repos, all_present=False, wait=True, probe=False, prune=False, series=None, enterprise=False, pins=()):
    """Asks oca-sync to fetch or update these repositories of one Odoo series (and with enterprise that series' Odoo
    Enterprise). Returns its report, or {error} (never raises). probe: only trying (an agent's proposal); prune: repos
    is the complete list in use (see refs_sync.sync). pins: fixed commits the library must hold ("<repo>@<commit>")."""
    status, answer = oca_service("/sync", {"repos": list(repos), "pins": list(pins), "all": all_present, "wait": wait, "probe": probe,
                                           "prune": prune, "series": series or stages.ODOO_SERIES,
                                           "enterprise": enterprise},
                                 timeout=REFS_SYNC_TIMEOUT if wait else 30)
    if status not in (200, 202):
        answer = {"error": answer.get("error") or f"the OCA library service answered HTTP {status}"}
    log("oca_sync", repos=list(repos), pins=list(pins), series=series or stages.ODOO_SERIES, enterprise=enterprise, all=all_present,
        wait=wait, ok="error" not in answer,
        problems=sorted([*(answer.get("problems") or {}), *(answer.get("pin_problems") or {})]), error=answer.get("error"))
    return answer


def run_pins():
    """The commits the runs on this runner are fixed at: [(repository, commit)], from every workspace that is still here."""
    out = set()
    for name in os.listdir(WORK_DIR) if os.path.isdir(WORK_DIR) else ():
        try:
            with open(os.path.join(WORK_DIR, name, "run.json"), encoding="utf-8") as f:
                out |= {(str(k), str(v)) for k, v in (json.load(f).get("oca_pins") or {}).items()}
        except (OSError, ValueError, AttributeError):
            continue
    return out


def prune_oca_pins(pins, series):
    """Has the library remove the fixed copies nobody uses: all but those of the clients and open runs (pins, from n8n) and of
    the runs with a workspace here. Decided while no run is choosing its commits (OCA_PINS_LOCK)."""
    with stages.OCA_PINS_LOCK:
        keep = sorted({*refs_sync.entries(list(pins)), *run_pins()})
        status, answer = oca_service("/prune", {"series": series, "keep": [refs_sync.entry_text(*x) for x in keep if x[1]]},
                                     timeout=refs_sync.PRUNE_WAIT * 2 + 30)
    if status != 200:
        answer = {"removed": [], "error": answer.get("error") or f"the OCA library service answered HTTP {status}"}
    log("oca_pins_pruned", series=series, **answer)
    return answer


def parse_oca(body, key="repos"):
    """The repository list of a request: ([(name, commit or '')], None), or (None, 400 answer)."""
    try:
        return refs_sync.entries(body.get(key) or []), None
    except ValueError as e:
        return None, (400, {"error": "request breaks the contract", "details": [f"$.{key}: {e}"]})


def refs_sync_request(body):
    """POST /refs/sync {repos, version, all, wait, prune, enterprise, simulate}: repos are names or names with a fixed
    commit (partner-contact@<commit>, one repository may have several): of those the library makes sure to hold a copy, and
    with prune=true removes the copies nobody uses. The library of that Odoo version
    (default 20.0) fetches or updates these repositories (and with all=true every one it already holds; with
    enterprise=true also that version's Odoo Enterprise). wait=false answers at once (202) and syncs in the
    background. prune=true: repos is the complete list the clients use (the weekly sync), so problems of other
    repositories are forgotten."""
    repos, bad = parse_oca(body)
    if bad:
        return bad
    series, bad = series_of(body)
    if bad:
        return bad
    if body.get("simulate") not in (None, False, True):
        return 400, {"error": "request breaks the contract", "details": ["$.simulate: must be true or false"]}
    names, pins = list(dict.fromkeys(n for n, _ in repos)), [refs_sync.entry_text(n, c) for n, c in repos if c]
    if body.get("simulate"):
        facts = [simulated_oca_check(r, series) for r in names]
        fixed = [(refs_sync.entry_text(n, c), simulated_oca_check(n, series, c)) for n, c in repos if c]
        return 200, {"simulated": True, "series": series, "library": stages.oca_library_path(series),
                     "pinned": {k: {"commit": f["commit"], "new": False, "modules": 3} for k, f in fixed if not f["problem"]},
                     "pin_problems": {k: f["problem"] for k, f in fixed if f["problem"]},
                     "synced_at": now_iso(),
                     "synced": {f["repo"]: {"commit": f["commit"], "changed": False, "modules": 3} for f in facts
                                if not f["problem"]},
                     "problems": {f["repo"]: f["problem"] for f in facts if f["problem"]}, "python_packages": [],
                     **({"enterprise": {"configured": False, "problem": "not configured: no token in "
                                        "secrets/odoo-enterprise/token (simulated)"}} if body.get("enterprise") else {})}
    answer = oca_sync(names, body.get("all") is True, body.get("wait", True) is not False, prune=body.get("prune") is True,
                      series=series, enterprise=body.get("enterprise") is True, pins=pins)
    if "error" in answer:
        return 503, answer
    if body.get("prune") is True and not answer.get("accepted"):
        answer["pruned"] = prune_oca_pins(pins, series)
    return (202 if answer.get("accepted") else 200), answer


def library_summary(series=None):
    series = series or stages.ODOO_SERIES
    lib = stages.oca_library_path(series)
    data = refs_sync.read_manifest(lib)
    repos = {name: {"commit": e.get("commit", ""), "synced_at": e.get("synced_at"),
                    "modules": sum(1 for m in (e.get("modules") or {}).values() if m.get("installable")),
                    "present": os.path.isdir(os.path.join(lib, name)),
                    **({"problem": e["problem"]} if e.get("problem") else {})}
             for name, e in sorted(data["repos"].items())}
    pinned = {}
    for name, commit in refs_sync.list_pins(lib):
        pinned.setdefault(name, []).append(commit)
    missing = {name: p.get("reason", "") for name, p in sorted(data["problems"].items())
               if name not in repos or not repos[name]["present"]}
    python = sorted({p["requirement"] for e in data["repos"].values() for p in e.get("python_packages") or []
                     if p.get("installed") is False})
    return {"series": series, "library": lib, "synced_at": data.get("synced_at"),
            "repos": repos, "pinned": pinned, "missing": missing, "python_packages_not_installed": python,
            "enterprise": enterprise_state(series)}


def refs_status(body):
    """POST /refs/status {repos?, version?}: what that version's library holds. With repos, also which of them it does
    not hold (one with a commit: no copy of that commit)."""
    repos, bad = parse_oca(body)
    if bad:
        return bad
    series, bad = series_of(body)
    if bad:
        return bad
    summary = library_summary(series)
    if repos:
        summary["requested_missing"] = [refs_sync.entry_text(r, c) for r, c in repos if (
            c not in summary["pinned"].get(r, []) if c else r not in summary["repos"] or not summary["repos"][r]["present"])]
    return 200, summary


def refs_check(body):
    """POST /refs/check {repos, version, simulate}: does each exist on GitHub under OCA, with a branch for that Odoo
    version (default 20.0), and is the commit named with it (partner-contact@<commit>) on that branch?"""
    try:
        repos = refs_sync.client_entries(body.get("repos") or [])
    except ValueError as e:
        return 400, {"error": "request breaks the contract", "details": [f"$.repos: {e}"]}
    series, bad = series_of(body)
    if bad:
        return bad
    if not repos:
        return 400, {"error": "request breaks the contract", "details": ["$.repos: name at least one repository"]}
    if body.get("simulate") not in (None, False, True):
        return 400, {"error": "request breaks the contract", "details": ["$.simulate: must be true or false"]}
    facts, problems = oca_check(repos, bool(body.get("simulate")), series)
    log("oca_checked", repos=[refs_sync.entry_text(*x) for x in repos.items()], series=series, ok=not problems)
    return 200, {"ok": not problems, "simulated": bool(body.get("simulate")), "series": series,
                 "problems": problems, "repos": facts}


def startup_oca_sync():
    """At start-up: once oca-sync answers, it updates every repository the library holds (in the background)."""
    for _ in range(24):
        if STOPPING.is_set():
            return
        status, _ = oca_service("/health", timeout=5)
        if status == 200:
            for series in stages.ODOO_VERSIONS:      # every library already started, and Enterprise where it is held
                if os.path.isdir(stages.oca_library_path(series)) or series == stages.ODOO_SERIES:
                    oca_sync([], all_present=True, wait=False, series=series,
                             enterprise=os.path.isdir(stages.enterprise_addons(series)))
            return
        time.sleep(5)
    log("oca_sync_skipped", reason="the OCA library service did not answer within 2 minutes of start-up")


def verify_webhook(body):
    """POST /github/verify: GitHub signs each delivery with HMAC-SHA256 over the exact bytes it sent
    (X-Hub-Signature-256: sha256=<hex>). n8n hands over the raw body; the secret never leaves the runner."""
    secret = app_file("webhook-secret")
    if not secret:
        return 503, {"error": "the GitHub App webhook secret is not set up on this runner (scripts/github_app_setup.py)"}
    try:
        raw = base64.b64decode(body.get("body_base64") or "", validate=True)
    except (ValueError, TypeError):
        return 400, {"error": "body_base64 is not valid base64"}
    given = str(body.get("signature") or "")
    expected = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    valid = bool(given) and hmac.compare_digest(given.encode(), expected.encode())
    return 200, {"valid": valid, "reason": "" if valid else ("no signature" if not given else "signature does not match")}


MAX_REVIEW_COMMENTS = 50


def review_comments(body):
    """POST /github/review-comments: the line comments of one pull request review. GitHub's review event carries
    only the review's summary text; reviewers write most of what must change on the lines themselves, so CA – GitHub
    events fetches them here and passes them to the build with the summary. 'simulate' (tests) answers without
    GitHub, with sample comments."""
    repo, number, review = body.get("repo"), body.get("pull_number"), body.get("review_id")
    errors = []
    if not (isinstance(repo, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}", repo)):
        errors.append("$.repo: must be owner/repository")
    for name, value in (("pull_number", number), ("review_id", review)):
        if not (isinstance(value, int) and not isinstance(value, bool) and value > 0):
            errors.append(f"$.{name}: must be a positive whole number")
    if body.get("simulate") not in (None, False, True):
        errors.append("$.simulate: must be true or false")
    if errors:
        return 400, {"error": "request breaks the contract", "details": errors}
    if body.get("simulate"):
        return 200, {"simulated": True, "comments": [
            {"path": "x_module/models/sale_order.py", "line": 42, "user": "dev-c",
             "body": f"Use the company currency here, not the order currency (simulated, review {review})."},
            {"path": "x_module/tests/test_credit_limit.py", "line": 7, "user": "dev-c",
             "body": "Add a test for a customer without a credit limit (simulated)."}]}
    try:
        installation = installation_for(repo)
        if installation is None:
            return 422, {"error": f"The GitHub App is not installed on {repo}."}
        token = installation_token(installation, [repo.split("/")[1]], {"pull_requests": "read"})
        comments = read_review_comments(repo, number, review, token)
    except GitHubNotSetUp as e:
        return 503, {"error": str(e)}
    except GitHubError as e:
        return 502, {"error": str(e)}
    log("review_comments_read", repo=repo, pull_number=number, review_id=review, comments=len(comments))
    return 200, {"simulated": False, "comments": comments}


def read_review_comments(repo, number, review, token):
    status, data = github("GET", f"/repos/{repo}/pulls/{number}/reviews/{review}/comments?per_page=100", auth=token)
    if status != 200 or not isinstance(data, list):
        raise GitHubError(f"GitHub answered HTTP {status} for the review comments: "
                          f"{(data.get('message', '') if isinstance(data, dict) else '')[:200]}")
    return [{"path": str(c.get("path") or ""), "line": c.get("line") or c.get("original_line"),
             "user": str((c.get("user") or {}).get("login") or ""), "body": str(c.get("body") or "")[:2000]}
            for c in data[:MAX_REVIEW_COMMENTS]]


PR_STATES = ("open", "merged", "closed", "changes_requested", "merged_unverified")
COMMIT_ID = re.compile(r"^[0-9a-f]{7,64}$")


def merge_check(pr, reviews, expected, base):
    """Whether a merged pull request is what the framework approved: the commit Gate 2 checked, merged into the run's base
    branch, with an approving review of that very commit by a person. GitHub Free cannot enforce this on a private
    repository, so it is checked afterwards. Returns {"ok", "problems": [...], "approved_by", "commit", "expected"}.

    A person's latest approval or change request counts. The pull request is the app's own, so whoever approves it is
    not its author; that the reviewer is not the requester cannot be seen (GitHub knows logins, the run knows emails)."""
    head = str((pr.get("head") or {}).get("sha") or "")
    into = str((pr.get("base") or {}).get("ref") or "")
    latest = {}
    for r in reviews:
        user, state = r.get("user") or {}, str(r.get("state")).upper()
        if state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED") and user.get("login") and user.get("type") != "Bot":
            latest[user["login"]] = (state, str(r.get("commit_id") or ""))        # GitHub lists them oldest first
    approved = sorted(u for u, (state, commit) in latest.items() if state == "APPROVED" and commit == head)
    earlier = sorted(u for u, (state, commit) in latest.items() if state == "APPROVED" and commit != head)
    against = sorted(u for u, (state, _) in latest.items() if state == "CHANGES_REQUESTED")
    problems = []
    if not expected:
        problems.append("the run has no record of the commit that Gate 2 checked, so the merged commit could not be compared")
    elif not head.startswith(expected):
        problems.append(f"the merged commit {head[:12] or '(unknown)'} is not the commit Gate 2 checked ({expected[:12]}): "
                        "the branch was changed after the checks")
    if base and into != base:
        problems.append(f"it was merged into {into or '(unknown)'}, not into the run's base branch {base}")
    if against:
        problems.append(f"it was merged although {', '.join(against)} had requested changes")
    if not approved:
        problems.append(f"{', '.join(earlier)} approved an earlier commit, not the one that was merged" if earlier
                        else "nobody approved it in a GitHub review")
    return {"ok": not problems, "problems": problems, "approved_by": approved, "commit": head, "expected": expected}


def read_reviews(repo, number, token):
    """Every review of a pull request, oldest first (GitHub gives them in pages of 100)."""
    found = []
    for page in range(1, 11):
        status, data = github("GET", f"/repos/{repo}/pulls/{number}/reviews?per_page=100&page={page}", auth=token)
        if status != 200 or not isinstance(data, list):
            raise GitHubError(f"GitHub answered HTTP {status} for the reviews of pull request {number}")
        found += data
        if len(data) < 100:
            break
    return found


def pr_status(body):
    """POST /github/pr-status: where a run's pull request stands on GitHub now. CA – GitHub events asks this for
    every run waiting at Gate 3, so a webhook delivery that never arrived (n8n or the tunnel down, a GitHub outage)
    does not leave the run waiting until its gate expires. 'since' is when the gate opened: only a review submitted
    after it counts. The pull request must be on the run's branch. A merged one also gets "merge_check" (see
    merge_check): was it approved, and is it the commit Gate 2 checked ('commit') on the run's 'base' branch.
    'simulate' (tests) names the answer."""
    repo, number, branch, since = body.get("repo"), body.get("pull_number"), body.get("branch"), body.get("since")
    errors = []
    if not (isinstance(repo, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}", repo)):
        errors.append("$.repo: must be owner/repository")
    if not (isinstance(number, int) and not isinstance(number, bool) and number > 0):
        errors.append("$.pull_number: must be a positive whole number")
    if not (isinstance(branch, str) and re.fullmatch(r"run/R-[0-9]{8}-[0-9]+", branch)):
        errors.append("$.branch: must be a run branch (run/R-...)")
    try:
        since_at = datetime.fromisoformat(str(since).replace("Z", "+00:00"))
        if since_at.tzinfo is None:
            raise ValueError
    except ValueError:
        errors.append("$.since: must be an ISO 8601 time with a time zone")
    commit, base = body.get("commit") or "", body.get("base") or ""
    if not (isinstance(commit, str) and (not commit or COMMIT_ID.match(commit))):
        errors.append("$.commit: must be the commit Gate 2 checked")
    if not (isinstance(base, str) and (not base or BRANCH_NAME.match(base))):
        errors.append("$.base: must be the run's base branch")
    simulate = body.get("simulate")
    if simulate not in (None, False) and simulate not in PR_STATES:
        errors.append(f"$.simulate: must be one of {', '.join(PR_STATES)}")
    if errors:
        return 400, {"error": "request breaks the contract", "details": errors}
    if simulate:
        merged = simulate in ("merged", "merged_unverified")
        answer = {"simulated": True, "state": "merged" if merged else "closed" if simulate == "closed" else "open",
                  "by": "dev-c" if merged or simulate in ("closed", "changes_requested") else "", "review": None}
        if merged:
            commit, other = commit or "0" * 40, "f" * 40
            head = commit if simulate == "merged" else other
            answer["merge_check"] = merge_check(
                {"head": {"sha": head}, "base": {"ref": base}},
                [{"state": "APPROVED", "commit_id": head, "user": {"login": "dev-d"}}] if simulate == "merged" else [], commit, base)
        if simulate == "changes_requested":
            answer["review"] = {"id": 9002, "user": "dev-c", "submitted_at": now_iso(),
                                "body": "Please handle a customer without a credit limit (simulated, found by the check).",
                                "comments": [{"path": "x_module/models/sale_order.py", "line": 18, "user": "dev-c",
                                              "body": "A missing limit means no limit, not zero (simulated)."}]}
        return 200, answer
    try:
        installation = installation_for(repo)
        if installation is None:
            return 422, {"error": f"The GitHub App is not installed on {repo}."}
        token = installation_token(installation, [repo.split("/")[1]], {"pull_requests": "read"})
        status, pr = github("GET", f"/repos/{repo}/pulls/{number}", auth=token)
        if status != 200 or not isinstance(pr, dict):
            return 502, {"error": f"GitHub answered HTTP {status} for pull request {number}"}
        if (pr.get("head") or {}).get("ref") != branch:
            return 409, {"error": f"Pull request {number} is on branch {(pr.get('head') or {}).get('ref')}, not {branch}."}
        answer = {"simulated": False, "state": "open", "by": "", "review": None}
        if pr.get("merged"):
            answer.update(state="merged", by=str((pr.get("merged_by") or {}).get("login") or ""), at=pr.get("merged_at"),
                          merge_check=merge_check(pr, read_reviews(repo, number, token), commit, base))
        elif pr.get("state") == "closed":
            answer.update(state="closed", at=pr.get("closed_at"))
        else:
            reviews = read_reviews(repo, number, token)

            def submitted(r):
                try:
                    return datetime.fromisoformat(str(r.get("submitted_at")).replace("Z", "+00:00"))
                except ValueError:
                    return None
            later = [r for r in reviews if submitted(r) and submitted(r) > since_at
                     and str(r.get("state")).upper() in ("CHANGES_REQUESTED", "APPROVED")]
            last = max(later, key=submitted) if later else None
            if last and str(last.get("state")).upper() == "CHANGES_REQUESTED":
                answer["review"] = {"id": last.get("id"), "user": str((last.get("user") or {}).get("login") or ""),
                                    "submitted_at": last.get("submitted_at"), "body": str(last.get("body") or "")[:4000],
                                    "comments": read_review_comments(repo, number, last.get("id"), token)}
    except GitHubNotSetUp as e:
        return 503, {"error": str(e)}
    except GitHubError as e:
        return 502, {"error": str(e)}
    log("pr_status_read", repo=repo, pull_number=number, state=answer["state"],
        changes_requested=bool(answer["review"]),
        **({"merge_ok": answer["merge_check"]["ok"], "merge_problems": answer["merge_check"]["problems"]}
           if answer.get("merge_check") else {}))
    return 200, answer


# ---------------------------------------------------------------- self-test

def check_claude():
    started = time.monotonic()
    try:
        auth, kind = claude_auth()
        proc = subprocess.run(
            ["claude", "-p", "Reply with exactly one word: pong", "--output-format", "json", "--max-turns", "1"],
            env={**base_env(), **auth}, capture_output=True, text=True, timeout=180)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        data = {}
    ok = proc.returncode == 0 and not data.get("is_error") and "pong" in str(data.get("result", "")).lower()
    result = {"ok": ok, "auth": kind, "seconds": round(time.monotonic() - started, 1),
              "cost_usd": data.get("total_cost_usd")}
    if not ok:
        result["error"] = (proc.stderr or proc.stdout).strip()[-800:]
    return result


def check_github():
    """The GitHub App: its files are present, GitHub accepts its token, and where it is installed."""
    try:
        status, app = github("GET", "/app", auth=app_jwt())
        if status != 200:
            return {"ok": False, "error": f"GitHub refused the app's token (HTTP {status}): {app.get('message', '')}"}
        status, installs = github("GET", "/app/installations?per_page=100", auth=app_jwt())
        accounts = sorted(i["account"]["login"] for i in installs) if status == 200 else []
        return {"ok": True, "app": app.get("slug"), "owner": (app.get("owner") or {}).get("login"),
                "installed_on": accounts}
    except GitHubError as e:
        return {"ok": False, "error": str(e)}


def db_password():
    try:
        return read_secret("odoo_test_db_password")
    except OSError:
        return ""


def check_database():
    """The Gate 2 test database answers (every build is installed into a fresh database there)."""
    try:
        import psycopg2
        conn = psycopg2.connect(dbname="postgres", host=os.environ.get("ODOO_TEST_DB_HOST", "odoo-test-db"),
                                user=os.environ.get("ODOO_TEST_DB_USER", "odoo"), password=db_password() or None,
                                connect_timeout=10)
        with conn.cursor() as cur:
            cur.execute("SHOW server_version")
            version = cur.fetchone()[0]
        conn.close()
        return {"ok": True, "server": f"PostgreSQL {version}"}
    except Exception as e:
        return {"ok": False, "error": f"the Gate 2 test database cannot be reached: {str(e).strip()[:200]}"}


def check_sandbox():
    """Each Odoo version's Gate 2 sandbox answers and is isolated: builds are installed and tested there, never in the
    runner, on a copy of their files, with no run's workspace in reach and a clean slate after each check."""
    result, problems = {}, []
    for series, odoo in stages.ODOO_VERSIONS.items():
        url = os.environ.get(odoo["check_url_env"])
        if not url:
            result[series] = "not set"
            problems.append(f"{odoo['check_url_env']} is not set: Odoo {series} builds cannot be checked")
            continue
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url.rstrip("/") + "/health", timeout=10) as resp:
                health = json.loads(resp.read())
            ok, isolated = health.get("ok") is True, health.get("isolated") is True
            lint = str(health.get("lint") or "")
            result[series] = f"{url} ({lint or 'no lint tools'})" if ok and isolated else f"{url} ({'not isolated' if ok else 'not healthy'})"
            if not ok:
                problems.append(f"the Odoo {series} sandbox ({url}) is not healthy")
            elif not isolated:
                problems.append(f"the Odoo {series} sandbox ({url}) is not isolated: it must run as docker-compose.yml "
                                "defines it (CHECK_DEDICATED_CONTAINER set, the work volume not mounted). Update the "
                                "stack: docker compose up -d --build")
            elif not lint:
                problems.append(f"the Odoo {series} sandbox ({url}) has no lint tools, so no build can pass Gate 2. Update the "
                                "stack: docker compose up -d --build")
        except Exception as e:
            result[series] = f"{url} (unreachable)"
            problems.append(f"the Odoo {series} sandbox ({url}) cannot be reached: {str(e)[:150]}")
    return {"ok": not problems, **result, **({"error": "; ".join(problems)} if problems else {})}


def check_odoo_versions():
    """Each supported Odoo version: its source is in this image (what the agent reads), and which Odoo it is."""
    result, problems = {}, []
    for series, odoo in stages.ODOO_VERSIONS.items():
        release = os.path.join(odoo["source"], "release.py")
        found = ""
        try:
            with open(release, encoding="utf-8") as f:
                m = re.search(r"version_info\s*=\s*\(([^)]*)\)", f.read())
            found = ".".join(x.strip().strip("'\"") for x in m.group(1).split(",")[:2]) if m else ""
        except OSError:
            pass
        result[series] = f"{odoo['source']} (Odoo {found})" if found else f"{odoo['source']} (missing)"
        if found != series:
            problems.append(f"the Odoo {series} source is not at {odoo['source']}" + (f" (found {found})" if found else ""))
    return {"ok": not problems, **result, **({"error": "; ".join(problems)} if problems else {})}


def check_egress():
    """A site that is not on the allowlist must be refused (HTTP 403) by the egress proxy."""
    try:
        urllib.request.urlopen(NOT_ALLOWED_URL, timeout=15)
    except Exception as e:
        if "403" in str(e):
            return {"ok": True, "refused": NOT_ALLOWED_URL}
        return {"ok": False, "error": f"unexpected error (is the egress proxy running?): {str(e)[:200]}"}
    return {"ok": False, "error": f"{NOT_ALLOWED_URL} was reachable: the runner is not limited to the allowlist"}


def check_agent_settings():
    """The model, effort and spending cap of each stage, and whether Claude Code accepts the settings."""
    problems = stages.stage_settings_errors()
    result = {"ok": not problems, **{s: f"{stages.STAGE_MODEL[s]}, {stages.STAGE_EFFORT[s]} effort, "
                                        f"cap USD {stages.STAGE_BUDGET_USD[s]:g}" for s in stages.STAGE_DEFAULTS}}
    return {**result, "error": "; ".join(problems)} if problems else result


def check_secret_scan():
    """The secret scanner runs and finds a made-up token. Without it nothing is pushed to GitHub."""
    try:
        return {"ok": True, "scanner": secret_scan.selftest()}
    except (secret_scan.ScanFailed, OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "error": f"{e}: no stage can push to GitHub until this works"[:300]}


def check_oca_refs():
    """The library: the sync service answers; per Odoo version, which OCA repositories are synced (commit), what is
    missing, and whether Odoo Enterprise is held (optional: only when a token is configured)."""
    status, health = oca_service("/health", timeout=10)
    result, problems = {}, []
    for series in stages.ODOO_VERSIONS:
        summary = library_summary(series)
        ent = summary["enterprise"]
        result[series] = {
            "repos": {name: f"{r['commit'][:12]}, {r['modules']} modules"
                      + (f" (not updated: {r['problem']})" if r.get("problem") else "")
                      for name, r in summary["repos"].items()} or "none yet",
            "fixed_commits": {name: ", ".join(c[:12] for c in cs) for name, cs in summary["pinned"].items()} or "none yet",
            "missing": summary["missing"] or "none",
            "enterprise": (f"{ent['commit'][:12]}" + (f" (not updated: {ent['problem']})" if ent["problem"] else "")
                           if ent["present"] else ("not configured" if not health.get("enterprise_configured")
                                                   else f"configured, not synced yet{': ' + ent['problem'] if ent['problem'] else ''}")),
            **({"python_packages_not_installed": summary["python_packages_not_installed"]}
               if summary["python_packages_not_installed"] else {})}
        problems += [f"{series} {k}: {v}" for k, v in summary["missing"].items()]
        if health.get("enterprise_configured") and ent["problem"]:
            problems.append(f"{series} Odoo Enterprise: {ent['problem']}")
    result["enterprise_configured"] = bool(health.get("enterprise_configured"))
    if status != 200:
        problems.insert(0, health.get("error") or f"the OCA library service answered HTTP {status}")
    elif health.get("ok") is not True:
        problems.insert(0, "the OCA library service cannot write the refs volume")
    return {"ok": not problems, **result,
            **({"error": "some repositories could not be synced or reached: " + "; ".join(problems)} if problems else {})}


def check_system_maps():
    """The maps of clients' systems (system-maps/README.md). None is fine; one that cannot be used is a problem."""
    found = {c: stages.system_map.find(stages.SYSTEM_MAPS_DIR, c) for c in stages.system_map.clients(stages.SYSTEM_MAPS_DIR)}
    problems = [f"{c}: {m['problem']}" for c, m in found.items() if m["state"] != "there"]
    return {"ok": not problems, "clients": {c: f"{m['release']}, {m['modules']} modules, " + (
        f"{m['installed']} installed on {m['installed_on']}" if m["installed_on"] else "no installed list") for c, m in found.items() if m["state"] == "there"} or "none",
            **({"error": "not used: " + "; ".join(problems)} if problems else {})}


def selftest():
    checks = {"claude": check_claude(), "github": check_github(), "egress": check_egress(), "test_db": check_database(),
              "gate2_sandbox": check_sandbox(), "odoo_versions": check_odoo_versions(),
              "agent_settings": check_agent_settings(), "secret_scan": check_secret_scan(), "oca_refs": check_oca_refs(),
              "system_maps": check_system_maps()}
    result = {"ok": all(c["ok"] for c in checks.values()), "version": VERSION, "runner_version": RUNNER_VERSION, **checks}
    log("selftest", ok=result["ok"], **{name: c["ok"] for name, c in checks.items()})
    return result


# ---------------------------------------------------------------- jobs: store, queue, workers
#
# Job file /work/jobs/<request_id>.json:  {"request": {...}, "state": ..., "result": {...} or null, ...}
# state:  queued -> running -> finished -> delivered
#                                       -> undeliverable   (n8n refused it, or stayed unreachable)
#         stopped: the run was stopped in n8n; the result (if any) is kept, and nobody is called back

LOCK = threading.RLock()        # guards JOBS, RUNNING and every job file write
JOBS = {}                       # request_id -> job (all jobs not yet delivered, plus recent ones)
RUNNING = {}                    # request_id -> subprocess.Popen of the stage's current process
WAITING = []                    # request_ids of queued jobs; a worker takes the best one (see next_job)
WAITING_CHANGED = threading.Condition()
STOPPING = threading.Event()
STOPPED = {}                    # run_id -> {"run_id", "stopped_at"}: runs stopped in n8n (files in stops_dir(), kept for good)
ENDED = ("delivered", "undeliverable", "stopped")               # job states nothing follows
STOP_WAIT_SECONDS = 30          # how long POST /runs/<id>/stop waits for a running stage to end
PROCESS_MARK = "CA_STAGE_REQUEST"                               # in the environment of everything a stage starts

class StageError(Exception):
    """The stage itself failed; the message goes to the human at the gate."""


class StageTimeout(Exception):
    """The watchdog stopped the stage at its time limit."""


class StageStopped(Exception):
    """The run was stopped in n8n: the stage ends here."""


def job_path(request_id):
    return os.path.join(JOBS_DIR, f"{request_id}.json")


def save_job(job):
    """Atomic write: a crash leaves either the old file or the new one, never half a file."""
    path = job_path(job["request"]["request_id"])
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(job, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def set_state(job, state, **fields):
    with LOCK:
        job.update(state=state, updated_at=now_iso(), **fields)
        save_job(job)


def keep(job, **fields):
    """Saves something a stage found out while it works, so that it outlives an interruption."""
    with LOCK:                                               # the state as it is now: a stop or a shutdown may just have ended the job
        set_state(job, job.get("state", "running"), **fields)


def stops_dir():
    return os.path.join(JOBS_DIR, "stopped")


def is_stopped(run_id):
    with LOCK:
        return run_id in STOPPED


def not_stopped(job):
    """Raises StageStopped when the job's run was stopped. Every step of a stage starts with it."""
    if is_stopped(job["request"]["run_id"]):
        raise StageStopped()


def pause(job, seconds):
    """time.sleep for a stage: ends at once when the run is stopped."""
    end = time.monotonic() + seconds
    while True:
        not_stopped(job)
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, 0.5))


def load_stops():
    """At start-up, before any job is queued. The file's name says which run, so a damaged file still counts."""
    os.makedirs(stops_dir(), exist_ok=True)
    for name in os.listdir(stops_dir()):
        if not name.endswith(".json"):
            continue
        stop = {}
        try:
            with open(os.path.join(stops_dir(), name), encoding="utf-8") as f:
                stop = json.load(f)
        except (OSError, ValueError) as e:
            log("stop_file_unreadable", file=name, error=str(e)[:200])
        STOPPED[name[:-5]] = {"run_id": name[:-5], "stopped_at": stop.get("stopped_at") if isinstance(stop, dict) else None}


def save_stop(run_id):
    """Remembers the stop, on disk first: what is not saved would be forgotten at the next restart."""
    if run_id in STOPPED:
        return
    stop = {"run_id": run_id, "stopped_at": now_iso()}
    os.makedirs(stops_dir(), exist_ok=True)
    path = os.path.join(stops_dir(), f"{run_id}.json")
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(stop, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(path + ".tmp", path)
    STOPPED[run_id] = stop


def stopped_result(job):
    """The result of a stage that was stopped: what it had already put on GitHub, and whether its cost is complete (Claude
    Code reports what a call cost only when the call ends)."""
    reached = job.get("reached") or {}
    details = {"stopped": True, "cost_complete": not job.get("agent_running"), "push_unsure": bool(reached.get("push_unsure"))}
    return {**failure("stopped", "The run was stopped in n8n, so this stage was ended.", False), "details": details,
            **{k: reached[k] for k in ("branch", "commit", "pull_request") if reached.get(k)}}


def stop_run(run_id):
    """Ends the run's work for good. Returns (HTTP status, what each of its stages came to). Safe to repeat."""
    with WAITING_CHANGED:
        with LOCK:
            known = run_id in STOPPED
            save_stop(run_id)
            jobs = [j for j in JOBS.values() if j["request"]["run_id"] == run_id]
            for job in jobs:
                request_id = job["request"]["request_id"]
                if job["state"] == "queued":
                    if request_id in WAITING:
                        WAITING.remove(request_id)
                    set_state(job, "stopped", result=make_result(job, stopped_result(job)))
                    log("job_stopped", request_id=request_id, found="in the queue")
            running = [j for j in jobs if j["state"] == "running"]
            procs = [(k, RUNNING[k]) for k in (j["request"]["request_id"] for j in running) if k in RUNNING]
    if not known:
        log("run_stopped", run_id=run_id, running=[j["request"]["request_id"] for j in running])
    for request_id, proc in procs:
        stop_process_group(proc)
        end_leftovers(request_id)
    end = time.monotonic() + STOP_WAIT_SECONDS
    while any(j["state"] == "running" for j in running) and time.monotonic() < end:
        time.sleep(0.2)
    with LOCK:
        jobs = sorted((j for j in JOBS.values() if j["request"]["run_id"] == run_id), key=lambda j: j["accepted_at"])
        return 200, {"run_id": run_id, "stopped_at": STOPPED[run_id]["stopped_at"],
                     "working": [j["request"]["request_id"] for j in jobs if j["state"] == "running"],
                     "jobs": [job_summary(j) for j in jobs]}


def job_summary(job):
    """One stage for the run's record in n8n (which knows from its own events which results it has already)."""
    result = job.get("result") or {}
    details = result.get("details") or {}
    return {"request_id": job["request"]["request_id"], "stage": job["request"]["stage"], "state": job["state"],
            "started_at": job.get("started_at"), "status": result.get("status"),
            "stopped": details.get("stopped") is True, "summary": str(result.get("summary") or "")[:1000],
            "cost_usd": result.get("cost_usd"), "cost_complete": details.get("cost_complete") is not False,
            "duration_seconds": result.get("duration_seconds"), "branch": result.get("branch"), "commit": result.get("commit"),
            "push_unsure": details.get("push_unsure") is True, "pull_request": (result.get("pull_request") or {}).get("url"),
            "session_id": result.get("session_id"),
            "runner_version": (job.get("runner_version") or "not recorded") if job.get("started_at") else None,
            "agent_checks": details.get("agent_checks", job.get("agent_checks")) if job["request"]["stage"] == "build" and job.get("started_at") else None}


def active_count():
    with LOCK:
        return sum(1 for j in JOBS.values() if j["state"] in ("queued", "running"))


def callback_url(resume_url):
    """n8n hands out resume URLs on its public address; inside Docker it is reached by service name.
    Only n8n's own URLs are accepted, so a request can never make the runner call another host."""
    if not (N8N_PUBLIC_URL and N8N_INTERNAL_URL):
        return None
    if resume_url == N8N_PUBLIC_URL or resume_url.startswith(N8N_PUBLIC_URL + "/"):
        return N8N_INTERNAL_URL + resume_url[len(N8N_PUBLIC_URL):]
    return None


def stage_timeout_seconds(request):
    return 60 * int(request.get("timeout_minutes") or STAGE_TIMEOUT_MINUTES[request["stage"]])


def run_process(job, argv, env, timeout_seconds, cwd=None):
    """Runs one process of a stage under the watchdog. The process gets its own process group, so a
    stop also reaches everything it started (Claude Code starts git, python, pre-commit...)."""
    request_id = job["request"]["request_id"]
    with LOCK:                                               # a stop comes either before the start or finds the process
        not_stopped(job)
        proc = subprocess.Popen(argv, env={**env, PROCESS_MARK: request_id}, cwd=cwd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
        RUNNING[request_id] = proc
    try:
        out, err = proc.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        stop_process_group(proc)
        end_leftovers(request_id)
        proc.communicate()
        raise StageTimeout(f"stopped by the watchdog after {timeout_seconds // 60} minute(s)")
    finally:
        with LOCK:
            RUNNING.pop(request_id, None)
    if is_stopped(job["request"]["run_id"]):
        end_leftovers(request_id)
        if proc.returncode != 0:
            raise StageStopped()                             # ended by the stop; what finished by itself still counts
    return proc.returncode, out, err


def stop_process_group(proc):
    """SIGTERM, then SIGKILL. Looks whether the process has ended without collecting it: another thread may be waiting for it, and
    a child that left the group can keep its output open long after it is gone (end_leftovers)."""
    def ended():
        try:
            return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        except ChildProcessError:
            return True                                      # collected already
    for sig, wait in ((signal.SIGTERM, KILL_GRACE_SECONDS), (signal.SIGKILL, 5)):
        if ended():
            break
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        end = time.monotonic() + wait
        while not ended() and time.monotonic() < end:
            time.sleep(0.05)


def end_leftovers(request_id):
    """Kills what a stopped stage started outside its process group (Claude Code gives its commands a group of their own, for
    example a Gate 2 check): everything that carries the stage's mark in its environment."""
    mark = f"{PROCESS_MARK}={request_id}".encode()
    for _ in range(20):
        left = []
        for pid in (p for p in os.listdir("/proc") if p.isdigit() and int(p) != os.getpid()) if os.path.isdir("/proc") else ():
            try:
                with open(f"/proc/{pid}/environ", "rb") as f:
                    if mark in f.read().split(b"\0"):
                        os.kill(int(pid), signal.SIGKILL)
                        left.append(pid)
            except OSError:
                continue                                     # gone already, or not ours
        if not left:
            return
        time.sleep(0.1)


# ---------------------------------------------------------------- stages

def ping_input_errors(data):
    delay = data.get("delay_seconds", 0)
    if not (isinstance(delay, int) and not isinstance(delay, bool) and 0 <= delay <= 3600):
        return ["$.input.delay_seconds: must be a whole number from 0 to 3600"]
    return []


def run_ping(job):
    """Connection test: a real child process (so the watchdog and restart handling are exercised
    exactly as for Claude), but no Claude call and no cost."""
    request = job["request"]
    delay = request.get("input", {}).get("delay_seconds", 0)
    code, out, err = run_process(job, ["sh", "-c", 'sleep "$1" && echo pong', "ping", str(delay)],
                                 base_env(), stage_timeout_seconds(request))
    if code != 0:
        raise StageError(f"ping process ended with code {code}: {err.strip()[-300:]}")
    return {"status": "done", "summary": "pong", "details": {"reply": out.strip(), "delay_seconds": delay}}


def run_simulated(job):
    """Test runs: a sample result from simulate.py after a short pause, through the same job machinery
    (queue, job file, call-back) as a real stage. No Claude call, no repository access, no cost."""
    request = job["request"]
    pause(job, SIMULATED_SLOW_SECONDS if request["simulate"] == "slow" else SIMULATED_SECONDS)
    if request["stage"] in stages.STAGE_DEFAULTS:       # what a live run would use, so the report shows it
        job["agent"] = {"model": stages.STAGE_MODEL[request["stage"]], "effort": stages.STAGE_EFFORT[request["stage"]]}
    return simulate.run(request, request["client_profile"]["code_repo"])


def store_documents(request):
    """Saves the spec documents of a request to /work/<run_id>/spec/ and replaces their content with
    metadata (kind, name, bytes, sha256, path), so job files stay small and hold no document content.
    Returns a list of errors; an empty list means every document was stored."""
    docs = request.get("documents")
    if not docs:
        return []
    errors, stored = [], []
    folder = os.path.join(WORK_DIR, request["run_id"], "spec")
    for i, doc in enumerate(docs):
        try:
            data = base64.b64decode(doc["content_base64"], validate=True)
        except (ValueError, TypeError):
            errors.append(f"$.documents[{i}].content_base64: not valid base64")
            continue
        if not data:
            errors.append(f"$.documents[{i}]: the file is empty")
            continue
        if len(data) > MAX_DOCUMENT_BYTES:
            errors.append(f"$.documents[{i}]: larger than {MAX_DOCUMENT_BYTES // 1_000_000} MB")
            continue
        name = os.path.basename(doc["name"]).strip() or f"document-{i + 1}"
        path = os.path.join(folder, f"{doc['kind']}-{name}")
        stored.append(({"kind": doc["kind"], "name": name, "media_type": doc.get("media_type", ""),
                        "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "path": path}, data))
    if errors:
        return errors
    os.makedirs(folder, exist_ok=True)
    for meta, data in stored:
        tmp = meta["path"] + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, meta["path"])
    request["documents"] = [meta for meta, _ in stored]
    return []


# stage -> (input check, run): ping here, the real stages from stages.py (filled in at the end of this file, once
# every helper they use is defined). A request with "simulate" for one of SIMULATED_STAGES gets run_simulated.
STAGES = {"ping": (ping_input_errors, run_ping)}
SIMULATED_STAGES = ("analyse", "build", "review", "retro", "remember")


# ---------------------------------------------------------------- job life cycle

def make_result(job, fields):
    """The contract result of a job. A stage that fails after its agent has finished (a lost connection at the push, for
    example) keeps what the agent cost: job["cost_usd"], set by the agent call."""
    request = job["request"]
    started = job.get("started_at")
    finished = now_iso()
    duration = None
    if started:
        duration = round((datetime.fromisoformat(finished) - datetime.fromisoformat(started)).total_seconds(), 1)
    # A stage that another runner had started (this one found it after a restart) was that one's work.
    version = job.get("runner_version") or ("not recorded" if started else RUNNER_VERSION)
    if request["stage"] == "build":
        known = job.get("agent_checks", None if started and not job.get("runner_version") else 0)
        fields = {**fields, "details": {"agent_checks": known, **(fields.get("details") or {})}}
    result = {"contract_version": CONTRACT_VERSION, "request_id": request["request_id"],
              "run_id": request["run_id"], "stage": request["stage"], "started_at": started,
              "finished_at": finished, "duration_seconds": duration, "cost_usd": job.get("cost_usd"),
              "runner_version": version, **({"agent": job["agent"]} if job.get("agent") else {}), **fields}
    errors = schema_errors(result, RESULT_SCHEMA)
    if errors:
        log("invalid_result", request_id=request["request_id"], errors=errors[:10])
        result = {k: result[k] for k in ("contract_version", "request_id", "run_id", "stage", "started_at",
                                         "finished_at", "duration_seconds", "cost_usd", "runner_version")}
        result.update(status="failed", summary="The runner produced a result that breaks the contract.",
                      error={"code": "invalid_output", "message": "; ".join(errors[:10]), "retryable": False})
    return result


def failure(code, message, retryable):
    return {"status": "failed", "summary": message,
            "error": {"code": code, "message": message[:4000], "retryable": retryable}}


def finish(job, fields):
    """Stores the result once, then sends it. A job already finished (e.g. by shutdown) is left alone."""
    with LOCK:
        if job["state"] != "running":
            return
        result = make_result(job, fields)
        stopped = is_stopped(job["request"]["run_id"])       # n8n waits for no result of a stopped run
        set_state(job, "stopped" if stopped else "finished", result=result)
    log("job_finished", request_id=job["request"]["request_id"], stage=job["request"]["stage"],
        status=result["status"], error=(result.get("error") or {}).get("code"),
        seconds=result["duration_seconds"])
    if not stopped:
        threading.Thread(target=deliver, args=(job,), daemon=True).start()


def run_job(job):
    request = job["request"]
    set_state(job, "running", started_at=now_iso(), runner_version=RUNNER_VERSION)
    simulated = bool(request.get("simulate")) and request["stage"] in SIMULATED_STAGES
    log("job_started", request_id=request["request_id"], run_id=request["run_id"], stage=request["stage"],
        client=request["client"], timeout_minutes=stage_timeout_seconds(request) // 60, simulated=simulated)
    try:
        not_stopped(job)
        fields = run_simulated(job) if simulated else STAGES[request["stage"]][1](job)
    except StageStopped:
        fields = stopped_result(job)
    except StageTimeout as e:
        fields = failure("timeout", f"The stage ran past its time limit and was stopped: {e}.", True)
    except StageError as e:
        fields = failure("stage_error", str(e), False)
    except Exception as e:                                   # a bug in the runner: report it, keep serving
        log("job_crashed", request_id=request["request_id"], error=repr(e)[:500])
        fields = failure("stage_error", f"Runner error: {e!r}"[:4000], True)
    if STOPPING.is_set():
        return                                               # shutdown() reports this job as interrupted
    finish(job, fields)


def enqueue(request_id):
    with WAITING_CHANGED:
        WAITING.append(request_id)
        WAITING_CHANGED.notify()


def queue_key(job, now):
    """Smaller runs first: the priority level (raised one level per PRIORITY_AGING_MINUTES waited), then age."""
    accepted = datetime.fromisoformat(job["accepted_at"])
    waited_minutes = (now - accepted).total_seconds() / 60
    level = PRIORITY_RANK.get(job["request"].get("priority"), PRIORITY_RANK["normal"])
    return max(0, level - int(waited_minutes // max(1, PRIORITY_AGING_MINUTES))), accepted


def next_job():
    """Blocks until a job waits, then removes and returns the one to run next."""
    with WAITING_CHANGED:
        while not WAITING:
            WAITING_CHANGED.wait()
        now = datetime.now(timezone.utc)
        with LOCK:
            jobs = {rid: JOBS.get(rid) for rid in WAITING}
        best = min(WAITING, key=lambda rid: queue_key(jobs[rid], now) if jobs[rid] else (-1, now))
        WAITING.remove(best)
        return best


def worker():
    while True:
        request_id = next_job()
        if STOPPING.is_set():
            return
        with LOCK:
            job = JOBS.get(request_id)
        if job and job["state"] == "queued":
            run_job(job)


def n8n_has_finished(refusal):
    """Whether n8n's 409 says that the execution is over ("has finished already", "has finished with error"), not "is running already"."""
    try:
        return b"finished" in refusal.read(10_000)
    except Exception:                                        # the connection broke: not known, so the result is sent again
        return False


def deliver(job, retry_delays=CALLBACK_RETRY_DELAYS, timeout=30):
    """POSTs the result to n8n's resume URL. 2xx: n8n went on. 4xx: n8n will never accept it (the
    execution was stopped, already resumed, or its wait limit passed). Other errors are retried.
    A 409 is final only when the execution has finished. Else n8n still works on it: a stage that ends at once can be
    faster than n8n, which sends the stage first and then goes to sleep. Trying again is safe: n8n takes a result only for
    the stage it waits for (request_id), and a gate refuses the runner's token (403)."""
    request = job["request"]
    url = callback_url(request["resume_url"])
    body = json.dumps(job["result"], ensure_ascii=False).encode("utf-8")
    last_error = "no attempt made"
    if url is None:                                          # N8N_PUBLIC_URL changed since the job came in
        retry_delays, last_error = (), f"resume_url does not start with N8N_PUBLIC_URL ({N8N_PUBLIC_URL})"
    for attempt, delay in enumerate(retry_delays, start=1):
        if delay:
            time.sleep(delay)
        if is_stopped(request["run_id"]):
            last_error = "the run was stopped in n8n"
            break
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json", "X-Runner-Token": read_secret("runner_token")})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = resp.status
        except urllib.error.HTTPError as e:
            status, last_error = e.code, f"HTTP {e.code}"
            if status == 409 and not n8n_has_finished(e):
                status, last_error = None, "HTTP 409: n8n does not wait for the result yet"
        except Exception as e:
            status, last_error = None, str(e)[:300]
        if status and 200 <= status < 300:
            set_state(job, "delivered", delivered_at=now_iso())
            log("callback_sent", request_id=request["request_id"], attempt=attempt, http_status=status)
            return True
        if status and 400 <= status < 500 and status not in (408, 429):
            break
        log("callback_retry", request_id=request["request_id"], attempt=attempt, error=last_error)
    set_state(job, "undeliverable", last_error=last_error)
    log("callback_gave_up", request_id=request["request_id"], error=last_error,
        hint="n8n did not take the result; see the job with GET /jobs/<request_id>")
    return False


def delete_old_folder(path, files, cutoff, run_id, event):
    """Deletes a run's folder when it and these files in it are untouched since the cutoff, and no stage of the run waits,
    runs or has a result on its way. It is renamed first, so a stage never finds half a folder."""
    with LOCK:
        last = max(os.path.getmtime(p) for p in (path, *files) if os.path.exists(p))
        if datetime.fromtimestamp(last, timezone.utc) >= cutoff:
            return
        if any(j["request"]["run_id"] == run_id and j["state"] not in ENDED for j in JOBS.values()):
            return
        gone = os.path.join(os.path.dirname(path), DELETED + os.path.basename(path))
        os.rename(path, gone)
    shutil.rmtree(gone, ignore_errors=True)
    if os.path.exists(gone):
        log("cleanup_failed", run_id=run_id, folder=gone, error="some files could not be deleted; tried again at the next cleanup")
    else:
        log(event, run_id=run_id, days=JOB_RETENTION_DAYS)


def prune(cutoff=None):
    """Deletes what is older than JOB_RETENTION_DAYS: run workspaces (client code, memory, spec documents), the agent's
    sessions of those runs (they quote the same), and delivered jobs. Every stage rewrites the workspace's CLAUDE.md,
    so its age is the time since the run's last stage. At start-up and then once a day."""
    cutoff = cutoff or datetime.now(timezone.utc) - timedelta(days=JOB_RETENTION_DAYS)
    sessions = re.sub(r"[^A-Za-z0-9]", "-", os.path.join(WORK_DIR, ""))         # how Claude Code names a folder's sessions
    for root, prefix, inside, event in ((WORK_DIR, "", ("CLAUDE.md", "run.json"), "workspace_deleted"),
                                        (CLAUDE_SESSIONS, sessions, None, "sessions_deleted")):
        for name in os.listdir(root) if os.path.isdir(root) else ():
            path = os.path.join(root, name)
            try:
                if name.startswith(DELETED):                 # an earlier cleanup was interrupted
                    shutil.rmtree(path, ignore_errors=True)
                elif name.startswith(prefix) and RUN_FOLDER.match(name[len(prefix):]) and os.path.isdir(path):
                    files = [os.path.join(path, x) for x in (os.listdir(path) if inside is None else inside)]
                    delete_old_folder(path, files, cutoff, name[len(prefix):], event)
            except OSError as e:                             # one folder never stops the others
                log("cleanup_failed", folder=path, error=str(e)[:200])
    with LOCK:
        for request_id, job in list(JOBS.items()):
            if job["state"] in ENDED and datetime.fromisoformat(job["updated_at"]) < cutoff:
                del JOBS[request_id]
                if os.path.exists(job_path(request_id)):
                    os.remove(job_path(request_id))


def daily_cleanup(every=24 * 3600):
    while not STOPPING.wait(every):
        try:
            prune()
        except Exception as e:                               # tried again tomorrow
            log("cleanup_failed", error=str(e)[:200])


def recover():
    """At start-up, finish what the previous runner process left behind (restart, crash or power loss)."""
    os.makedirs(JOBS_DIR, exist_ok=True)
    load_stops()
    to_deliver, to_queue = [], []
    for name in sorted(os.listdir(JOBS_DIR)):
        path = os.path.join(JOBS_DIR, name)
        if name.endswith(".tmp"):
            os.remove(path)                                  # half-written by a crash; the old file is intact
            continue
        if not name.endswith(".json"):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                job = json.load(f)
            request_id = job["request"]["request_id"]
        except Exception as e:
            log("job_file_unreadable", file=name, error=str(e)[:200])
            continue
        state = job["state"]
        JOBS[request_id] = job
        if state in ("queued", "running") and is_stopped(job["request"]["run_id"]):
            job["result"] = make_result(job, stopped_result(job))
            set_state(job, "stopped")
            log("job_stopped", request_id=request_id, found="at start-up")
        elif state == "queued":
            to_queue.append(job)
        elif state == "running":
            # the runner stopped without reporting this job (crash or power loss)
            finish(job, failure("interrupted", "The runner stopped unexpectedly (crash or power loss) while "
                                               "this stage was running. Send the stage again.", True))
            log("job_interrupted", request_id=request_id, found="at start-up")
        elif state == "finished":
            to_deliver.append(job)
    prune()                                                  # with every job known, so no run still at work is touched
    for job in sorted(to_queue, key=lambda j: j["accepted_at"]):
        enqueue(job["request"]["request_id"])
        log("job_requeued", request_id=job["request"]["request_id"])
    for job in to_deliver:
        threading.Thread(target=deliver, args=(job,), daemon=True).start()


def shutdown(signum, frame):
    """docker stop / restart: report running stages as interrupted before the container goes away.
    Queued jobs stay queued on disk and start again with the next runner process."""
    STOPPING.set()
    log("stopping", signal=signal.Signals(signum).name)
    with LOCK:
        running = [j for j in JOBS.values() if j["state"] == "running"]
        procs = list(RUNNING.values())
        for job in running:
            stopped = is_stopped(job["request"]["run_id"])
            job["result"] = make_result(job, stopped_result(job) if stopped else failure(
                "interrupted", "The runner was stopped or restarted while this stage was running. "
                               "Send the stage again.", True))
            set_state(job, "stopped" if stopped else "finished")
    for proc in procs:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    for job in running:
        log("job_interrupted", request_id=job["request"]["request_id"], found="at shutdown")
        if job["state"] == "finished":
            deliver(job, retry_delays=(0,), timeout=5)       # one quick try; otherwise retried at next start
    log("stopped")
    os._exit(0)


# ---------------------------------------------------------------- HTTP service

class Handler(BaseHTTPRequestHandler):
    server_version = "code-automation-runner"
    sys_version = ""

    def reply(self, status, body, headers=None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def authorised(self):
        expected = read_secret("runner_token")
        given = self.headers.get("X-Runner-Token", "")
        return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())

    def do_GET(self):
        path = self.path.rstrip("/")
        if path == "/health":
            with LOCK:
                states = [j["state"] for j in JOBS.values()]
            return self.reply(200, {"ok": True, "version": VERSION, "runner_version": RUNNER_VERSION,
                                    "jobs": {"running": states.count("running"), "queued": states.count("queued")}})
        if not self.authorised():
            return self.reply(401, {"error": "missing or wrong X-Runner-Token"})
        if path.startswith("/jobs/"):
            request_id = path[len("/jobs/"):]
            with LOCK:
                job = JOBS.get(request_id)
            if job is None:
                return self.reply(404, {"error": f"no job '{request_id}'"})
            return self.reply(200, {k: job.get(k) for k in ("state", "accepted_at", "started_at", "updated_at",
                                                            "last_error", "result")})
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        if not self.authorised():
            return self.reply(401, {"error": "missing or wrong X-Runner-Token"})
        path = self.path.rstrip("/")
        if path == "/selftest":
            return self.reply(200, selftest())
        if path == "/stage":
            return self.post_stage()
        if path.startswith("/runs/") and path.endswith("/stop"):
            run_id = path[len("/runs/"):-len("/stop")]
            if not RUN_ID.match(run_id):
                return self.reply(400, {"error": "not a run number"})
            try:
                return self.reply(*stop_run(run_id))
            except OSError as e:
                log("stop_not_saved", run_id=run_id, error=str(e)[:200])
                return self.reply(500, {"error": f"the stop could not be saved: {str(e)[:200]}"})
        handlers = {"/clients/check": check_client, "/github/verify": verify_webhook,
                    "/github/review-comments": review_comments,
                    "/github/pr-status": pr_status, "/refs/sync": refs_sync_request, "/refs/status": refs_status,
                    "/refs/check": refs_check}
        if path in handlers:
            body = self.read_json(MAX_WEBHOOK_BYTES)
            if body is None:
                return
            if not isinstance(body, dict):
                return self.reply(400, {"error": "body must be a JSON object"})
            return self.reply(*handlers[path](body))
        self.reply(404, {"error": "not found"})

    def read_json(self, limit):
        """The request body as JSON, or None after answering 413/400."""
        length = int(self.headers.get("Content-Length") or 0)
        if length > limit:
            self.reply(413, {"error": f"body larger than {limit} bytes"})
            return None
        try:
            return json.loads(self.rfile.read(length) or b"null")
        except (json.JSONDecodeError, UnicodeDecodeError):
            self.reply(400, {"error": "body is not valid JSON"})
            return None

    def post_stage(self):
        request = self.read_json(MAX_BODY_BYTES)
        if request is None:
            return
        errors = schema_errors(request, REQUEST_SCHEMA)
        if errors:
            return self.reply(400, {"error": "request breaks the contract", "details": errors})
        if is_stopped(request["run_id"]):
            return self.refuse_stopped(request)
        stage = request["stage"]
        simulated = bool(request.get("simulate")) and stage in SIMULATED_STAGES
        if stage not in STAGES and not simulated:
            return self.reply(501, {"error": f"stage '{stage}' is not available in runner {VERSION}"})
        errors = [] if simulated else STAGES[stage][0](request.get("input", {}))
        if stage != "ping" and not request.get("client_profile"):
            errors.append("$.client_profile: required for every stage but ping (n8n sends it from ca_clients)")
        if callback_url(request["resume_url"]) is None:
            errors.append(f"$.resume_url: must start with N8N_PUBLIC_URL ({N8N_PUBLIC_URL or 'not set'})")
        if not errors:
            errors = store_documents(request)
        if errors:
            return self.reply(400, {"error": "request breaks the contract", "details": errors})
        request_id = request["request_id"]
        with LOCK:
            existing = JOBS.get(request_id)
            if existing:                                     # a retry of a request already taken: no second job
                return self.reply(202, {"accepted": True, "duplicate": True, "request_id": request_id,
                                        "state": existing["state"]})
            if is_stopped(request["run_id"]):                # stopped while its documents were stored
                return self.refuse_stopped(request)
            if active_count() >= MAX_QUEUED_JOBS:
                return self.reply(503, {"error": "runner queue is full; try again later"},
                                  headers={"Retry-After": "60"})
            if STOPPING.is_set():
                return self.reply(503, {"error": "runner is stopping"}, headers={"Retry-After": "30"})
            job = {"request": request, "state": "queued", "result": None,
                   "accepted_at": now_iso(), "started_at": None}
            JOBS[request_id] = job
            set_state(job, "queued")
            position = active_count()
        enqueue(request_id)
        log("job_accepted", request_id=request_id, run_id=request["run_id"], stage=stage,
            client=request["client"], position=position)
        self.reply(202, {"accepted": True, "duplicate": False, "request_id": request_id, "position": position})

    def refuse_stopped(self, request):
        log("stage_refused", request_id=request["request_id"], run_id=request["run_id"], reason="the run was stopped")
        return self.reply(409, {"error": f"run {request['run_id']} was stopped in n8n, so no stage of it runs any more; start a new run"})

    def log_message(self, fmt, *args):
        if self.path.rstrip("/") != "/health":            # the healthcheck runs every 30 s: keep logs readable
            log("http", client=self.client_address[0], message=fmt % args)


class Server(ThreadingHTTPServer):
    daemon_threads = True


def startup_check():
    """Stop at once, with a clear reason, when a secret or setting is missing. Values are never shown."""
    problems = []
    for name in ("claude_credential", "runner_token"):
        try:
            if not read_secret(name):
                problems.append(f"secret '{name}' is empty")
        except OSError as e:
            problems.append(f"secret '{name}': {e.strerror}")
    if not problems:
        try:
            claude_auth()
        except Exception as e:
            problems.append(str(e))
    for name in ("N8N_PUBLIC_URL", "N8N_INTERNAL_URL"):
        if not os.environ.get(name):
            problems.append(f"environment variable {name} is not set")
    if problems:
        log("startup_failed", problems=problems)
        sys.exit(1)


# the stages work in the background, so they can wait for GitHub to come back
STAGES.update(stages.make(type("RunnerHelpers", (), {k: staticmethod(v) if callable(v) and not isinstance(v, type) else v
    for k, v in {"WORK_DIR": WORK_DIR, "JOBS_DIR": JOBS_DIR, "GIT_CREDENTIAL_HELPER": GIT_CREDENTIAL_HELPER, "StageError": StageError,
                 "GitHubError": GitHubError, "GitHubNotSetUp": GitHubNotSetUp, "log": log, "failure": failure, "keep": keep,
                 "GITHUB_RETRY_DELAYS": GITHUB_RETRY_DELAYS,
                 "github": functools.partial(github, delays=GITHUB_RETRY_DELAYS),
                 "installation_for": functools.partial(installation_for, delays=GITHUB_RETRY_DELAYS),
                 "installation_token": functools.partial(installation_token, delays=GITHUB_RETRY_DELAYS),
                 "repo_name": repo_name, "run_process": run_process, "not_stopped": not_stopped, "pause": pause, "base_env": base_env, "claude_auth": claude_auth,
                 "secret_values": secret_values,
                 "stage_timeout_seconds": stage_timeout_seconds, "db_password": db_password,
                 "oca_sync": oca_sync}.items()})))
REQUEST_SCHEMA = load_schema("request.schema.json")
RESULT_SCHEMA = load_schema("result.schema.json")

if __name__ == "__main__":
    if sys.argv[1:] == ["selftest"]:
        outcome = selftest()
        print(json.dumps(outcome, indent=2))
        sys.exit(0 if outcome["ok"] else 1)
    startup_check()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    for _ in range(MAX_PARALLEL_JOBS):
        threading.Thread(target=worker, daemon=True).start()
    recover()
    threading.Thread(target=startup_oca_sync, daemon=True).start()
    threading.Thread(target=daily_cleanup, daemon=True).start()
    try:
        github_app = f"app {app_config()['app_id']}"
    except GitHubError as e:
        github_app = f"not set up ({e})"
    log("started", port=PORT, version=RUNNER_VERSION, max_parallel_jobs=MAX_PARALLEL_JOBS, github_app=github_app)
    Server(("0.0.0.0", PORT), Handler).serve_forever()
