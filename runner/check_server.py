"""
The Gate 2 sandbox: runs the Odoo checks (adapters/odoo/check.py) in a container of its own.

Installing a module and running its tests executes code the agent wrote. This container holds nothing that code
could misuse: no GitHub App key, no Claude credential, no runner token, no internet. It shares only the work volume
(to read the run's workspace and write the check log) and the throwaway test database.

    GET  /health   {"ok": true}
    POST /check    {"cwd": "/work/<run>", "argv": [check.py arguments]} -> {"code": n, "stdout": "...", "stderr": "..."}

The runner and the agent call it through check.py itself: with ODOO_CHECK_URL set, check.py forwards its arguments
here instead of running the checks. Reached only on the runner-db network (runner and test database).
"""
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("CHECK_PORT", "8070"))
WORK_DIR = os.path.realpath(os.environ.get("WORK_DIR", "/work"))
CHECK_SCRIPT = os.environ.get("CHECK_SCRIPT", "/runner/adapters/odoo/check.py")
SLOTS = threading.BoundedSemaphore(int(os.environ.get("MAX_PARALLEL_CHECKS", "2")))
TIMEOUT = int(os.environ.get("CHECK_TIMEOUT_SECONDS", "1800"))
PATH_FLAGS = ("--repo", "--ts", "--report")
FLAGS = {"--repo", "--module", "--ts", "--base", "--report", "--skip-install"}
KEEP_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "ODOO_RC", "ODOO_SERIES", "ODOO_ADDONS", "ODOO_TEST_DB_HOST", "ODOO_TEST_DB_USER",
            "COVERAGE_NEEDED", "CHECK_INSTALL_TIMEOUT")


def log(event, **fields):
    print(json.dumps({"event": event, **fields}), flush=True)


def inside(path, root):
    real = os.path.realpath(path)
    return real == root or real.startswith(root + os.sep)


def problems(cwd, argv):
    if not isinstance(cwd, str) or not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        return "cwd (string) and argv (list of strings) are required"
    if not inside(cwd, WORK_DIR) or inside(cwd, os.path.join(WORK_DIR, "jobs")) or not os.path.isdir(cwd):
        return f"cwd must be a run workspace under {WORK_DIR}"
    i = 0
    while i < len(argv):
        flag = argv[i].split("=", 1)[0]
        if flag not in FLAGS:
            return f"argument not allowed: {argv[i][:60]}"
        if flag == "--skip-install":
            i += 1
            continue
        value = argv[i].split("=", 1)[1] if "=" in argv[i] else (argv[i + 1] if i + 1 < len(argv) else None)
        if value is None:
            return f"{flag} needs a value"
        if flag in PATH_FLAGS and value and not inside(os.path.join(cwd, value), os.path.realpath(cwd)):
            return f"{flag} must stay inside the workspace"
        i += 1 if "=" in argv[i] else 2
    return None


def password():
    try:
        with open("/run/secrets/odoo_test_db_password", encoding="utf-8-sig") as f:
            return f.read().strip()
    except OSError:
        return ""


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self.reply(200, {"ok": True, "series": os.environ.get("ODOO_SERIES", "20.0")})
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/check":
            return self.reply(404, {"error": "not found"})
        try:
            req = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 100_000)) or b"{}")
        except ValueError:
            return self.reply(400, {"error": "body is not JSON"})
        cwd, argv = req.get("cwd"), req.get("argv")
        wrong = problems(cwd, argv)
        if wrong:
            log("check_refused", reason=wrong)
            return self.reply(400, {"error": wrong})
        env = {k: os.environ[k] for k in KEEP_ENV if k in os.environ}
        env["PGPASSWORD"] = password()
        with SLOTS:
            log("check_started", cwd=cwd, argv=argv)
            try:
                p = subprocess.run(["python3", "-I", CHECK_SCRIPT, *argv], cwd=cwd, env=env, capture_output=True,
                                   text=True, timeout=TIMEOUT, start_new_session=True)
                out = {"code": p.returncode, "stdout": p.stdout[-2_000_000:], "stderr": p.stderr[-20_000:]}
            except subprocess.TimeoutExpired:
                out = {"code": -1, "stdout": "", "stderr": f"the checks ran past {TIMEOUT} seconds and were stopped"}
        log("check_finished", cwd=cwd, code=out["code"])
        self.reply(200, out)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    log("started", port=PORT, work_dir=WORK_DIR)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
