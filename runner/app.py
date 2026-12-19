"""
runner: the service that runs Claude Code for the code-automation framework.

Health check, self-test, and stage jobs with call-back to n8n. The 'ping' stage is a connection test
that does not call Claude. analyse, build, review, retro and remember exist only as simulations
(request field "simulate", see simulate.py) until their playbooks are built.
Spec documents arrive base64-encoded in analyse requests; they are saved to /work/<run_id>/spec/ and
the job file keeps only their metadata.

  GET  /health          {"ok": true, ...}                    no token; used by the Docker healthcheck
  POST /selftest        checks Claude, GitHub access per client and the egress allowlist
  POST /stage           starts a stage job (contract/request.schema.json); answers 202 at once
  GET  /jobs/<id>       state and result of one job (for troubleshooting)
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

Self-test from the command line (inside the container, so no token is needed):
  docker compose exec runner python3 /runner/app.py selftest

Secrets are files in /run/secrets (Docker Compose secrets). They are never taken from a request or
from the container environment, and never written to a log:
  claude_credential   an Anthropic API key (sk-ant-api...) or a Claude subscription token (sk-ant-oat...)
  runner_token        shared with the n8n credential "Code runner"
  clients             JSON: per client, its code repo, memory repo and GitHub token
"""
import base64
import hashlib
import hmac
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import simulate

SECRETS_DIR = os.environ.get("SECRETS_DIR", "/run/secrets")
CONTRACT_DIR = os.environ.get("CONTRACT_DIR", "/runner/contract")
JOBS_DIR = os.environ.get("JOBS_DIR", "/work/jobs")
PORT = int(os.environ.get("PORT", "8000"))
VERSION = os.environ.get("FRAMEWORK_VERSION", "dev")
N8N_PUBLIC_URL = os.environ.get("N8N_PUBLIC_URL", "").rstrip("/")
N8N_INTERNAL_URL = os.environ.get("N8N_INTERNAL_URL", "").rstrip("/")
MAX_PARALLEL_JOBS = int(os.environ.get("MAX_PARALLEL_JOBS", "1"))
MAX_QUEUED_JOBS = int(os.environ.get("MAX_QUEUED_JOBS", "20"))
PRIORITY_AGING_MINUTES = int(os.environ.get("PRIORITY_AGING_MINUTES", "60"))
PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}
JOB_RETENTION_DAYS = int(os.environ.get("JOB_RETENTION_DAYS", "30"))

CONTRACT_VERSION = "1"
MAX_BODY_BYTES = 40_000_000                    # spec documents travel base64-encoded in analyse requests
MAX_DOCUMENT_BYTES = 10_000_000                 # one document, decoded
WORK_DIR = os.environ.get("WORK_DIR", "/work")
STAGE_TIMEOUT_MINUTES = {"ping": 5, "analyse": 30, "build": 120, "review": 45, "retro": 20, "remember": 10}
CALLBACK_RETRY_DELAYS = (0, 5, 15, 60, 300)     # seconds before each try: about 6 minutes in total
KILL_GRACE_SECONDS = 10                         # SIGTERM first; SIGKILL if still alive after this
SIMULATED_SECONDS = 2                           # a simulated stage answers after this pause
SIMULATED_SLOW_SECONDS = 90                     # simulate "slow": tests n8n's wait limit

# Only these variables reach child processes; secrets are added per call, and only the ones it needs.
PASS_THROUGH = ("PATH", "LANG", "TZ", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                "NO_PROXY", "no_proxy")
# Git reads the token from the environment, so it is never written into a URL or .git/config.
GIT_CREDENTIAL_HELPER = '!f() { echo username=x-access-token; echo "password=$GH_TOKEN"; }; f'
NOT_ALLOWED_URL = "https://example.com"


def log(event, **fields):
    """One JSON line per event on stdout (read with docker logs). Never pass a secret here."""
    print(json.dumps({"ts": now_iso(), "event": event, **fields}, ensure_ascii=False), flush=True)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_secret(name):
    with open(os.path.join(SECRETS_DIR, name), encoding="utf-8-sig") as f:
        return f.read().strip()


def load_clients():
    clients = json.loads(read_secret("clients"))
    for name, client in clients.items():
        missing = [k for k in ("code_repo", "memory_repo", "github_token") if not client.get(k)]
        if missing:
            raise ValueError(f"client '{name}' in clients.json is missing: {', '.join(missing)}")
    return clients


def claude_auth():
    """The one secret file may hold either kind of Claude credential; switching needs no code change."""
    value = read_secret("claude_credential")
    if value.startswith("sk-ant-api"):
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
        if "items" in schema:
            for i, item in enumerate(value):
                errors += schema_errors(item, schema["items"], f"{path}[{i}]")
    return errors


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


def check_repo(url, token):
    try:
        proc = subprocess.run(
            ["git", "-c", "credential.helper=", "-c", f"credential.helper={GIT_CREDENTIAL_HELPER}",
             "ls-remote", "--heads", url],
            env={**base_env(), "GH_TOKEN": token}, capture_output=True, text=True, timeout=60)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    if proc.returncode != 0:
        return {"ok": False, "error": proc.stderr.strip()[-400:]}
    branches = [line.split("refs/heads/", 1)[1] for line in proc.stdout.splitlines() if "refs/heads/" in line]
    return {"ok": True, "branches": branches}


def check_github():
    try:
        clients = load_clients()
    except Exception as e:
        return {"ok": False, "error": str(e)}
    results = {name: {"code_repo": check_repo(c["code_repo"], c["github_token"]),
                      "memory_repo": check_repo(c["memory_repo"], c["github_token"])}
               for name, c in clients.items()}
    ok = all(r["ok"] for repos in results.values() for r in repos.values())
    return {"ok": ok, "clients": results}


def check_egress():
    """A site that is not on the allowlist must be refused (HTTP 403) by the egress proxy."""
    try:
        urllib.request.urlopen(NOT_ALLOWED_URL, timeout=15)
    except Exception as e:
        if "403" in str(e):
            return {"ok": True, "refused": NOT_ALLOWED_URL}
        return {"ok": False, "error": f"unexpected error (is the egress proxy running?): {str(e)[:200]}"}
    return {"ok": False, "error": f"{NOT_ALLOWED_URL} was reachable: the runner is not limited to the allowlist"}


def selftest():
    checks = {"claude": check_claude(), "github": check_github(), "egress": check_egress()}
    result = {"ok": all(c["ok"] for c in checks.values()), "version": VERSION, **checks}
    log("selftest", ok=result["ok"], **{name: c["ok"] for name, c in checks.items()})
    return result


# ---------------------------------------------------------------- jobs: store, queue, workers
#
# Job file /work/jobs/<request_id>.json:  {"request": {...}, "state": ..., "result": {...} or null, ...}
# state:  queued -> running -> finished -> delivered
#                                       -> undeliverable   (n8n refused it, or stayed unreachable)

LOCK = threading.RLock()        # guards JOBS, RUNNING and every job file write
JOBS = {}                       # request_id -> job (all jobs not yet delivered, plus recent ones)
RUNNING = {}                    # request_id -> subprocess.Popen of the stage's current process
WAITING = []                    # request_ids of queued jobs; a worker takes the best one (see next_job)
WAITING_CHANGED = threading.Condition()
STOPPING = threading.Event()


class StageError(Exception):
    """The stage itself failed; the message goes to the human at the gate."""


class StageTimeout(Exception):
    """The watchdog stopped the stage at its time limit."""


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
    proc = subprocess.Popen(argv, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True)
    with LOCK:
        RUNNING[request_id] = proc
    try:
        out, err = proc.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        stop_process_group(proc)
        raise StageTimeout(f"stopped by the watchdog after {timeout_seconds // 60} minute(s)")
    finally:
        with LOCK:
            RUNNING.pop(request_id, None)
    return proc.returncode, out, err


def stop_process_group(proc):
    for sig, wait in ((signal.SIGTERM, KILL_GRACE_SECONDS), (signal.SIGKILL, 5)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        try:
            proc.communicate(timeout=wait)
            break
        except subprocess.TimeoutExpired:
            continue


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
    time.sleep(SIMULATED_SLOW_SECONDS if request["simulate"] == "slow" else SIMULATED_SECONDS)
    return simulate.run(request, load_clients()[request["client"]]["code_repo"])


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


# stage -> (input check, run). Stages not listed are part of the contract but not built yet;
# with "simulate" in the request they are answered by run_simulated.
STAGES = {"ping": (ping_input_errors, run_ping)}


# ---------------------------------------------------------------- job life cycle

def make_result(job, fields):
    request = job["request"]
    started = job.get("started_at")
    finished = now_iso()
    duration = None
    if started:
        duration = round((datetime.fromisoformat(finished) - datetime.fromisoformat(started)).total_seconds(), 1)
    result = {"contract_version": CONTRACT_VERSION, "request_id": request["request_id"],
              "run_id": request["run_id"], "stage": request["stage"], "started_at": started,
              "finished_at": finished, "duration_seconds": duration, "cost_usd": None,
              "runner_version": VERSION, **fields}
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
        set_state(job, "finished", result=result)
    log("job_finished", request_id=job["request"]["request_id"], stage=job["request"]["stage"],
        status=result["status"], error=(result.get("error") or {}).get("code"),
        seconds=result["duration_seconds"])
    threading.Thread(target=deliver, args=(job,), daemon=True).start()


def run_job(job):
    request = job["request"]
    set_state(job, "running", started_at=now_iso())
    simulated = bool(request.get("simulate")) and request["stage"] not in STAGES
    log("job_started", request_id=request["request_id"], run_id=request["run_id"], stage=request["stage"],
        client=request["client"], timeout_minutes=stage_timeout_seconds(request) // 60, simulated=simulated)
    try:
        fields = run_simulated(job) if simulated else STAGES[request["stage"]][1](job)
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


def deliver(job, retry_delays=CALLBACK_RETRY_DELAYS, timeout=30):
    """POSTs the result to n8n's resume URL. 2xx: n8n went on. 4xx: n8n will never accept it (the
    execution was stopped, already resumed, or its wait limit passed). Other errors are retried."""
    request = job["request"]
    url = callback_url(request["resume_url"])
    body = json.dumps(job["result"], ensure_ascii=False).encode("utf-8")
    last_error = "no attempt made"
    if url is None:                                          # N8N_PUBLIC_URL changed since the job came in
        retry_delays, last_error = (), f"resume_url does not start with N8N_PUBLIC_URL ({N8N_PUBLIC_URL})"
    for attempt, delay in enumerate(retry_delays, start=1):
        if delay:
            time.sleep(delay)
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json", "X-Runner-Token": read_secret("runner_token")})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = resp.status
        except urllib.error.HTTPError as e:
            status, last_error = e.code, f"HTTP {e.code}"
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


def recover():
    """At start-up, finish what the previous runner process left behind (restart, crash or power loss)."""
    os.makedirs(JOBS_DIR, exist_ok=True)
    cutoff = datetime.now(timezone.utc) - timedelta(days=JOB_RETENTION_DAYS)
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
        if state in ("delivered", "undeliverable"):
            if datetime.fromisoformat(job["updated_at"]) < cutoff:
                os.remove(path)
                continue
        JOBS[request_id] = job
        if state == "queued":
            to_queue.append(job)
        elif state == "running":
            # the runner stopped without reporting this job (crash or power loss)
            finish(job, failure("interrupted", "The runner stopped unexpectedly (crash or power loss) while "
                                               "this stage was running. Send the stage again.", True))
            log("job_interrupted", request_id=request_id, found="at start-up")
        elif state == "finished":
            to_deliver.append(job)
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
            job["result"] = make_result(job, failure(
                "interrupted", "The runner was stopped or restarted while this stage was running. "
                               "Send the stage again.", True))
            set_state(job, "finished")
    for proc in procs:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    for job in running:
        log("job_interrupted", request_id=job["request"]["request_id"], found="at shutdown")
        deliver(job, retry_delays=(0,), timeout=5)           # one quick try; otherwise retried at next start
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
            return self.reply(200, {"ok": True, "version": VERSION,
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
        self.reply(404, {"error": "not found"})

    def post_stage(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            return self.reply(413, {"error": f"body larger than {MAX_BODY_BYTES} bytes"})
        try:
            request = json.loads(self.rfile.read(length) or b"null")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return self.reply(400, {"error": "body is not valid JSON"})
        errors = schema_errors(request, REQUEST_SCHEMA)
        if errors:
            return self.reply(400, {"error": "request breaks the contract", "details": errors})
        stage = request["stage"]
        if stage not in STAGES and not request.get("simulate"):
            return self.reply(501, {"error": f"stage '{stage}' is not available in runner {VERSION} yet "
                                             "(only as a simulation: add \"simulate\")"})
        errors = STAGES[stage][0](request.get("input", {})) if stage in STAGES else []
        if request["client"] not in load_clients():
            errors.append(f"$.client: '{request['client']}' is not in clients.json")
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

    def log_message(self, fmt, *args):
        if self.path.rstrip("/") != "/health":            # the healthcheck runs every 30 s: keep logs readable
            log("http", client=self.client_address[0], message=fmt % args)


class Server(ThreadingHTTPServer):
    daemon_threads = True


def startup_check():
    """Stop at once, with a clear reason, when a secret or setting is missing. Values are never shown."""
    problems = []
    for name in ("claude_credential", "runner_token", "clients"):
        try:
            if not read_secret(name):
                problems.append(f"secret '{name}' is empty")
        except OSError as e:
            problems.append(f"secret '{name}': {e.strerror}")
    if not problems:
        for check in (claude_auth, load_clients):
            try:
                check()
            except Exception as e:
                problems.append(str(e))
    for name in ("N8N_PUBLIC_URL", "N8N_INTERNAL_URL"):
        if not os.environ.get(name):
            problems.append(f"environment variable {name} is not set")
    if problems:
        log("startup_failed", problems=problems)
        sys.exit(1)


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
    log("started", port=PORT, version=VERSION, max_parallel_jobs=MAX_PARALLEL_JOBS)
    Server(("0.0.0.0", PORT), Handler).serve_forever()
