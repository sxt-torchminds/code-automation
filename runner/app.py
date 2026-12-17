"""
runner: the service that runs Claude Code for the code-automation framework.

Milestone 3 version: health check and self-test only. Stage requests (analyse, build, review, retro)
are added in Milestone 4.

  GET  /health     {"ok": true, "version": "..."}          no token; used by the Docker healthcheck
  POST /selftest   checks Claude, GitHub access per client and the egress allowlist
                   needs the header  X-Runner-Token: <secrets/runner_token>

Self-test from the command line (inside the container, so no token is needed):
  docker compose exec runner python3 /runner/app.py selftest

Secrets are files in /run/secrets (Docker Compose secrets). They are never taken from a request or
from the container environment, and never written to a log:
  claude_credential   an Anthropic API key (sk-ant-api...) or a Claude subscription token (sk-ant-oat...)
  runner_token        shared with the n8n credential "Code runner"
  clients             JSON: per client, its code repo, memory repo and GitHub token
"""
import hmac
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SECRETS_DIR = os.environ.get("SECRETS_DIR", "/run/secrets")
PORT = int(os.environ.get("PORT", "8000"))
VERSION = os.environ.get("FRAMEWORK_VERSION", "dev")

# Only these variables reach child processes; secrets are added per call, and only the ones it needs.
PASS_THROUGH = ("PATH", "LANG", "TZ", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                "NO_PROXY", "no_proxy")
# Git reads the token from the environment, so it is never written into a URL or .git/config.
GIT_CREDENTIAL_HELPER = '!f() { echo username=x-access-token; echo "password=$GH_TOKEN"; }; f'
NOT_ALLOWED_URL = "https://example.com"


def log(event, **fields):
    """One JSON line per event on stdout (read with docker logs). Never pass a secret here."""
    print(json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      "event": event, **fields}), flush=True)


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


# ---------------------------------------------------------------- HTTP service

class Handler(BaseHTTPRequestHandler):
    server_version = "code-automation-runner"
    sys_version = ""

    def reply(self, status, body):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authorised(self):
        expected = read_secret("runner_token")
        given = self.headers.get("X-Runner-Token", "")
        return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())

    def do_GET(self):
        if self.path.rstrip("/") == "/health":
            return self.reply(200, {"ok": True, "version": VERSION})
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        if not self.authorised():
            return self.reply(401, {"error": "missing or wrong X-Runner-Token"})
        if self.path.rstrip("/") == "/selftest":
            return self.reply(200, selftest())
        self.reply(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        if self.path.rstrip("/") != "/health":            # the healthcheck runs every 30 s: keep logs readable
            log("http", client=self.client_address[0], message=fmt % args)


def startup_check():
    """Stop at once, with a clear reason, when a secret is missing or malformed. Values are never shown."""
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
    if problems:
        log("startup_failed", problems=problems)
        sys.exit(1)


if __name__ == "__main__":
    if sys.argv[1:] == ["selftest"]:
        outcome = selftest()
        print(json.dumps(outcome, indent=2))
        sys.exit(0 if outcome["ok"] else 1)
    startup_check()
    log("started", port=PORT, version=VERSION)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
