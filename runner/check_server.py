"""
The Gate 2 sandbox: runs the Odoo checks (adapters/odoo/check.py) in a container of its own.

Installing a module and running its tests executes code the agent wrote, and code of OCA modules. This container holds
nothing that code could misuse: no GitHub App key, no Claude credential, no runner token, no internet, and no folder of
any run. The caller sends a copy of what one check needs; the answer and the Odoo log go back over HTTP.

    GET  /health   {"ok": true, "series": "20.0", "isolated": true}
    GET  /checks/<caller>   {"started": "…", "full": 2}: how many full checks started for this caller (see "caller" below) since
                   this server started, which "started" names: another value means that the count began again at zero
    POST /check    a compressed tar -> {"code": n, "stdout": "...", "stderr": "...", "log": "..." or null}

      request.json   {"module": "x_credit_limit", "skip_install": false, "existed": true: the base branch has it already}, or with
                     "before_code": true: the files are the module without the change, with the new tests; what each test did there is reported.
                     "caller": "R-…-build-1" (optional): count this check for this stage, unless it is a quick one or "before_code"
      repo/          the client's repository, without .git
      base/          the module as it is on the base branch, when it is there
      ts.md          the approved technical spec (optional)
      oca.json       the client's OCA repositories (optional; the library itself is mounted read-only at /refs)
      libraries/     automated tests only: their own small OCA library

One check at a time, each from a clean slate. A check gets a new folder and home folder. When it ends, every process it
left behind is killed and every folder it could write to is emptied, before the answer goes out: the code of one client
can neither read the next client's code nor wait for it. The container's own files are read-only (docker-compose.yml).

A check belongs to the connection that asked for it. When the caller is gone (its run was stopped, or its stage reached its
time limit), a waiting check gives up its turn and a running one is ended within seconds, with the same clean slate and its
test database dropped. So nobody can end the check of another run, and no run waits behind a check nobody waits for.

The runner and the agent call it through check.py itself (ODOO_CHECK_URL). Reached only on the runner-db network.
"""
import collections
import ctypes
import json
import importlib.util
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("CHECK_PORT", "8070"))
CHECK_SCRIPT = os.environ.get("CHECK_SCRIPT", "/runner/adapters/odoo/check.py")
# Longer than the limits of all steps together (check.py: 1500 s to install and test, regression.py: 1200 s and 600 s), so a step
# that takes too long is named by its own limit
TIMEOUT = int(os.environ.get("CHECK_TIMEOUT_SECONDS", "3600"))
# Set in docker-compose.yml, where this process has the container for itself. Never set it elsewhere: after each check
# it kills every process this user may kill and empties SCRATCH_DIRS.
DEDICATED = os.environ.get("CHECK_DEDICATED_CONTAINER") == "1"
SCRATCH_DIRS = ("/tmp", "/dev/shm", "/var/lib/odoo", "/mnt/extra-addons")
WORK_VOLUME = "/work/jobs"                       # the runner's job store: must not be here
MAX_UPLOAD_BYTES = int(os.environ.get("CHECK_MAX_UPLOAD_BYTES", "300000000"))
MAX_UNPACKED_BYTES = int(os.environ.get("CHECK_MAX_BUNDLE_BYTES", "400000000")) + 1_000_000
MAX_FILES = 60_000
MAX_LOG_BYTES = 20_000_000
READ_TIMEOUT = 60                                # seconds without a byte of the upload
KEEP_ENV = ("PATH", "LANG", "LC_ALL", "TZ", "ODOO_SERIES", "ODOO_ADDONS", "ODOO_TEST_DB_HOST", "ODOO_TEST_DB_USER",
            "COVERAGE_NEEDED", "CHECK_INSTALL_TIMEOUT", "CHECK_UPGRADE_TIMEOUT", "CHECK_STANDARD_TIMEOUT")
STARTED = os.urandom(8).hex()                    # this server's own count, see GET /checks
COUNTS, COUNTING, MAX_COUNTS = collections.OrderedDict(), threading.Lock(), 1000
CALLER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,149}")
QUEUE, TURN = collections.deque(), threading.Condition()     # one check at a time, in the order they came


def log(event, **fields):
    print(json.dumps({"event": event, **fields}), flush=True)


class BadRequest(Exception):
    """The upload is not a check request."""


class CallerGone(Exception):
    """Nobody waits for this check any more."""


def hung_up(connection):
    """Whether the caller closed its connection. It never does before it has its answer, unless it was ended."""
    poll = select.poll()
    poll.register(connection, select.POLLRDHUP)
    return bool(poll.poll(0))


def count(caller):
    """One more full check of this caller. The callers used last are remembered."""
    with COUNTING:
        COUNTS[caller] = COUNTS.pop(caller, 0) + 1
        while len(COUNTS) > MAX_COUNTS:
            COUNTS.popitem(last=False)


class Turn:
    """with Turn(gone): this check's turn. Raises CallerGone, and leaves the queue, when gone() says so first."""

    def __init__(self, gone):
        self.gone = gone

    def __enter__(self):
        with TURN:
            QUEUE.append(self)
            try:
                while QUEUE[0] is not self:
                    TURN.wait(1)
                    if self.gone():
                        raise CallerGone()
            except BaseException:
                self.leave()
                raise
        return self

    def __exit__(self, *exc):
        with TURN:
            self.leave()

    def leave(self):
        QUEUE.remove(self)
        TURN.notify_all()


def password():
    try:
        with open("/run/secrets/odoo_test_db_password", encoding="utf-8-sig") as f:
            return f.read().strip()
    except OSError:
        return ""


def not_inspectable():
    """This process may not be read or changed by others of the same user (the code under test runs as that user)."""
    try:
        ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0)               # PR_SET_DUMPABLE, 0
    except (OSError, AttributeError):
        pass


def isolated():
    return DEDICATED and not os.path.exists(WORK_VOLUME)


def lint_versions():
    """The lint tools of this sandbox, or "" when they are missing (the lint check then fails every build)."""
    spec = importlib.util.spec_from_file_location("lint", os.path.join(os.path.dirname(CHECK_SCRIPT), "lint", "lint.py"))
    try:
        lint = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lint)
        return lint.versions()
    except Exception as e:
        log("lint_tools_missing", error=str(e)[:200])
        return ""


def empty(folder):
    """Deletes everything in a folder, whatever permissions the code under test gave it. Returns what could not go."""
    def retry(function, path, _):
        try:
            os.chmod(os.path.dirname(path), 0o700)
            if not os.path.islink(path):
                os.chmod(path, 0o700)
            shutil.rmtree(path) if os.path.isdir(path) and not os.path.islink(path) else os.unlink(path)
        except OSError:
            pass
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    for name in names:
        path = os.path.join(folder, name)
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, onerror=retry)
            else:
                os.unlink(path)
        except OSError:
            pass
    return [os.path.join(folder, n) for n in os.listdir(folder)]


def clean_slate():
    """Kills every process a check left behind (kill(-1) spares only this process and the container's init), then empties
    every folder it could write to. Returns False when something is still there: the container then restarts."""
    if not DEDICATED:
        return True
    for _ in range(100):
        try:
            os.kill(-1, signal.SIGKILL)
        except ProcessLookupError:
            break                                                    # nobody left
        except PermissionError:
            return False
        time.sleep(0.05)
    else:
        return False
    left = [p for folder in SCRATCH_DIRS if os.access(folder, os.W_OK) for p in empty(folder)]
    if left:
        log("not_clean", left=left[:10])
    return not left


def unpack(archive, dest):
    """Unpacks the upload: plain files, folders and links that stay inside dest, up to a size limit. Links are made last,
    so nothing is ever written through one."""
    links, total, files = [], 0, 0
    try:
        with tarfile.open(fileobj=archive, mode="r|gz") as tar:
            for member in tar:
                files += 1
                parts = member.name.split("/")
                if member.name.startswith("/") or ".." in parts or ".git" in parts or files > MAX_FILES:
                    raise BadRequest(f"not allowed in a check: {member.name[:100]!r}" if files <= MAX_FILES else "too many files")
                path = os.path.join(dest, *parts)
                if member.issym():
                    links.append((path, member.linkname))
                    continue
                if not member.isreg():
                    raise BadRequest(f"not a plain file: {member.name[:100]!r}")
                total += member.size
                if total > MAX_UNPACKED_BYTES:
                    raise BadRequest(f"the files are larger than {MAX_UNPACKED_BYTES} bytes")
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "xb") as out:
                    shutil.copyfileobj(tar.extractfile(member), out)
                os.chmod(path, 0o755 if member.mode & 0o100 else 0o644)
    except (tarfile.TarError, EOFError, OSError, UnicodeError, ValueError) as e:
        raise BadRequest(f"the upload cannot be unpacked: {str(e)[:200]}")
    root = os.path.realpath(dest)
    for path, target in links:
        real = os.path.realpath(os.path.join(os.path.dirname(path), target))
        if os.path.isabs(target) or not real.startswith(root + os.sep) or os.path.lexists(path):
            raise BadRequest(f"a link leaves the check's folder: {target[:100]!r}")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.symlink(target, path)


def read_log(path):
    """The Odoo log, unless the code under test replaced it by something else. The middle of a very long one is left out."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        size, half = os.fstat(fd).st_size, MAX_LOG_BYTES // 2
        if size <= MAX_LOG_BYTES:
            data = f.read(MAX_LOG_BYTES)
        else:
            head = f.read(half)
            f.seek(size - half)
            data = head + f"\n... {size - 2 * half} bytes left out ...\n".encode() + f.read(half)
    return data.decode("utf-8", "replace")


def drop_databases(prefix):
    """Drops the test database of a check that was ended before it could do so itself."""
    try:
        import psycopg2
        conn = psycopg2.connect(dbname="postgres", host=os.environ.get("ODOO_TEST_DB_HOST"), user=os.environ.get("ODOO_TEST_DB_USER"),
                                password=password(), connect_timeout=10)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT datname FROM pg_database WHERE starts_with(datname, %s)", (prefix,))
            for (name,) in cur.fetchall():
                cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
                log("database_dropped", name=name)
        conn.close()
    except Exception as e:                       # a leftover test database is untidy, not a reason to hold up the next check
        log("database_not_dropped", prefix=prefix, error=str(e)[:200])


def run_check(archive, gone=lambda: False):
    """One check in a folder of its own. gone(): whether the caller still waits; CallerGone when it does not."""
    folder = os.path.realpath(tempfile.mkdtemp(prefix="check-"))
    try:
        ws, home = os.path.join(folder, "workspace"), os.path.join(folder, "home")
        os.makedirs(home)
        os.makedirs(ws)
        unpack(archive, ws)
        try:
            with open(os.path.join(ws, "request.json"), encoding="utf-8") as f:
                request = json.load(f)
            module, quick = request["module"], request.get("skip_install") is True
            before, existed = request.get("before_code") is True, request.get("existed") is True
            caller = request.get("caller")
            assert isinstance(module, str) and module and not module.startswith("-")
        except (OSError, ValueError, KeyError, TypeError, AssertionError):
            raise BadRequest("request.json with a module name is required")
        os.makedirs(os.path.join(ws, "repo"), exist_ok=True)
        os.makedirs(os.path.join(ws, "report"), exist_ok=True)
        argv = ["--in-sandbox", "--repo", "repo", "--module", module, "--report", "report/check.log",
                *(["--ts", "ts.md"] if os.path.isfile(os.path.join(ws, "ts.md")) else []),
                *(["--skip-install"] if quick else []), *(["--before-code"] if before else []),
                *(["--existed"] if existed else [])]
        env = {k: os.environ[k] for k in KEEP_ENV if k in os.environ}
        db_prefix = f"ca_{re.sub(r'[^a-z0-9]', '_', module.lower())[:30]}_{os.urandom(4).hex()}"
        env.update(HOME=home, PGPASSWORD=password(), CHECK_DB_PREFIX=db_prefix)
        if gone():
            raise CallerGone()
        if not quick and not before and isinstance(caller, str) and CALLER.fullmatch(caller):
            count(caller)
        log("check_started", module=module, quick=quick, before_code=before)
        started = time.monotonic()
        # files, not pipes: a process that the module's code left running would keep a pipe open, and this check waiting
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            p = subprocess.Popen(["python3", "-I", CHECK_SCRIPT, *argv], cwd=ws, env=env, stdin=subprocess.DEVNULL,
                                 stdout=stdout, stderr=stderr, start_new_session=True)
            left = None
            while p.poll() is None and not left:
                left = "caller" if gone() else "time" if time.monotonic() - started > TIMEOUT else None
                if not left:
                    try:
                        p.wait(1)
                    except subprocess.TimeoutExpired:
                        pass
            if left:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                p.wait()
                drop_databases(db_prefix)
                if left == "caller":
                    log("check_ended", module=module, reason="the caller is gone", seconds=round(time.monotonic() - started))
                    raise CallerGone()
                out = {"code": -1, "stdout": "", "stderr": f"the checks ran past {TIMEOUT} seconds and were stopped"}
            else:
                out = {"code": p.returncode, "stdout": tail(stdout, 2_000_000), "stderr": tail(stderr, 20_000)}
        out["log"] = None if quick else read_log(os.path.join(ws, "report", "check.log"))
        log("check_finished", module=module, code=out["code"], seconds=round(time.monotonic() - started))
        return out
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def tail(file, size):
    """The end of an open file as text."""
    file.seek(0, os.SEEK_END)
    file.seek(max(0, file.tell() - size))
    return file.read(size).decode(errors="replace")


class Upload:
    """The request's body as a file, no longer than it said it would be."""

    def __init__(self, stream, length):
        self.stream, self.left = stream, length

    def read(self, size=-1):
        data = self.stream.read(self.left if size < 0 else min(size, self.left))
        self.left -= len(data)
        return data

    def finish(self):
        """Reads what is left, so that the caller, still sending, gets the answer and not a closed connection."""
        try:
            while self.read(1 << 16):
                pass
        except OSError:
            pass


class Handler(BaseHTTPRequestHandler):
    timeout = READ_TIMEOUT

    def reply(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self.reply(200, {"ok": True, "series": os.environ.get("ODOO_SERIES", "20.0"), "isolated": isolated(),
                                    "lint": lint_versions()})
        if self.path.startswith("/checks/"):
            with COUNTING:
                return self.reply(200, {"started": STARTED, "full": COUNTS.get(self.path[len("/checks/"):], 0)})
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        self.close_connection = True
        if self.path != "/check":
            return self.reply(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if not 0 < length <= MAX_UPLOAD_BYTES:
            return self.reply(413 if length > 0 else 400, {"error": f"the upload must have 1 to {MAX_UPLOAD_BYTES} bytes"})
        # The upload is read only when it is this check's turn: before that, its files must not be on this disk.
        gone = lambda: hung_up(self.connection)
        try:
            with Turn(gone):
                self.check(length, gone)
        except CallerGone:
            log("check_dropped", reason="the caller left while the check waited for its turn")

    def check(self, length, gone):
        upload = Upload(self.rfile, length)
        status = answer = None
        try:
            status, answer = 200, run_check(upload, gone)
        except BadRequest as e:
            log("check_refused", reason=str(e))
            status, answer = 400, {"error": str(e)}
        except CallerGone:
            pass                                         # nobody to answer; the clean slate below all the same
        upload.finish()
        clean = clean_slate()
        if status:
            try:
                self.reply(status, answer)
            except OSError as e:                         # the caller left just now
                log("answer_not_sent", error=str(e)[:200])
        if not clean:                                    # never the next check on what this one left: a new container
            log("restarting", reason="the sandbox could not be cleaned")
            os._exit(1)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    not_inspectable()
    if not clean_slate():
        log("not_clean_at_start")
    log("started", port=PORT, isolated=isolated())
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
