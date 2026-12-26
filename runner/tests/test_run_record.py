"""
Tests of what the run record says about a run: exactly which code worked on it (code_version.py), and how often the agent ran the
Gate 2 checks in a build (check_server.py counts, agent_checks.py reads). No Odoo, no Claude, about ten seconds:

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" -v "$PWD/runner/Dockerfile:/Dockerfile:ro" code-automation/runner:dev /t/test_run_record.py

A real agent call and the real sandbox are in test_stages.py (Stages.test_9g_checks_run_by_the_agent).
"""
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="record-")
os.environ.setdefault("CONTRACT_DIR", next(p for p in (os.path.join(RUNNER, "contract"), os.path.join(os.path.dirname(RUNNER), "contract"))
                                              if os.path.isdir(p)))
os.environ.update(WORK_DIR=os.path.join(TMP, "work"), JOBS_DIR=os.path.join(TMP, "work", "jobs"), HOME=os.path.join(TMP, "home"))
sys.path.insert(0, RUNNER)
import app  # noqa: E402
import agent_checks  # noqa: E402
import check_server  # noqa: E402
import code_version  # noqa: E402

RUN = "R-20261225-1"


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def wait_until(ready, seconds=20):
    end = time.time() + seconds
    while not ready():
        if time.time() > end:
            raise AssertionError("not in time")
        time.sleep(0.05)


class CodeVersion(unittest.TestCase):
    """The text the image build writes, from a small repository of its own."""

    def setUp(self):
        self.root = tempfile.mkdtemp(dir=TMP)
        for name in ("contract/a.json", "runner/app.py", "runner/tests/test_x.py", "runner/README.md", "adapters/x.py", "playbooks/p.md", "templates/memory/g.md",
                     "docs/d.md"):
            write(os.path.join(self.root, name), name + "\n")
        write(os.path.join(self.root, ".gitignore"), "__pycache__/\n")
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "start")
        self.head = self.git("rev-parse", "HEAD")[:12]

    def git(self, *args):
        return subprocess.run(["/usr/bin/git" if os.path.exists("/usr/bin/git") else "git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=self.root,
                              check=True, capture_output=True, text=True).stdout.strip()

    def version(self):
        return code_version.describe(os.path.join(self.root, ".git"), self.root)

    def change(self, name, text="changed\n"):
        write(os.path.join(self.root, name), text)

    def test_exactly_a_commit(self):
        self.assertEqual(self.version(), self.head)

    def test_what_is_not_in_the_image_does_not_count(self):
        for name in ("docs/d.md", "runner/tests/test_x.py", "runner/README.md", "runner/__pycache__/app.pyc"):
            self.change(name)
        self.assertEqual(self.version(), self.head)

    def test_changes(self):
        seen = set()
        for what, do in (("changed", lambda: self.change("runner/app.py")), ("changed again", lambda: self.change("runner/app.py", "more\n")),
                         ("a new file", lambda: self.change("playbooks/new.md")), ("deleted", lambda: os.remove(os.path.join(self.root, "adapters", "x.py")))):
            do()
            with self.subTest(what):
                text = self.version()
                self.assertRegex(text, rf"^{self.head} \+ uncommitted changes [0-9a-f]{{8}}$")
                self.assertEqual(text, self.version(), "the same files give the same text")
                self.assertNotIn(text, seen, "other files give another one")
                seen.add(text)

    def test_the_repository_is_not_touched(self):
        self.change("runner/app.py")
        before = self.git("status", "--porcelain")
        self.version()
        self.assertEqual(self.git("status", "--porcelain"), before)
        self.assertIn(" M runner/app.py", " " + before)

    def test_no_git(self):
        for name in ("missing", "docs"):
            self.assertEqual(code_version.describe(os.path.join(self.root, name), self.root), "")

    def test_what_the_runner_says(self):
        path = os.path.join(self.root, "CODE_VERSION")
        self.assertEqual(code_version.full("dev", path), "dev (commit not known)")
        write(path, "0123456789ab\n")
        self.assertEqual(code_version.full("v1.0.0", path), "v1.0.0 (0123456789ab)")

    def test_every_file_of_the_image_is_compared(self):
        """What the Dockerfile copies into the image is what code_version.py compares."""
        path = os.path.join(os.path.dirname(HERE), "Dockerfile")
        if not os.path.exists(path):
            self.skipTest("the Dockerfile is not here")
        with open(path, encoding="utf-8") as f:
            lines = f.read().replace("\\\n", " ").splitlines()
        copied = [x for line in lines if line.startswith("COPY ") and "--from" not in line
                  for x in line.split()[1:-1] if not x.startswith("--") and not x.startswith(".")]
        self.assertIn("runner/app.py", copied)
        for name in copied:
            self.assertTrue(any(f"{name}/".startswith(f"{folder}/") for folder in code_version.IN_IMAGE), name)
        left_out = {x.rsplit(")", 1)[1] for x in code_version.NOT_IN_IMAGE}
        self.assertFalse(left_out & {x.rstrip("/") for x in copied})


class SandboxCounts(unittest.TestCase):
    """The sandbox's own server, with a check that takes no time."""

    def setUp(self):
        script = os.path.join(TMP, "check.py")
        write(script, "print('{}')\n")
        for patch in (mock.patch.object(check_server, "CHECK_SCRIPT", script), mock.patch.object(check_server, "log", lambda *a, **k: None),
                      mock.patch.object(check_server, "COUNTS", type(check_server.COUNTS)())):
            patch.start()
            self.addCleanup(patch.stop)
        self.assertFalse(check_server.DEDICATED, "never kill processes in a test")
        self.url = self.serve(check_server.Handler)

    def serve(self, handler, port=0):
        self.server = ThreadingHTTPServer(("127.0.0.1", port), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def check(self, **request):
        body = io.BytesIO()
        with tarfile.open(fileobj=body, mode="w:gz") as tar:
            data = json.dumps({"module": "x_mod", **request}).encode()
            info = tarfile.TarInfo("request.json")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        with urllib.request.urlopen(urllib.request.Request(self.url + "/check", data=body.getvalue(), method="POST"), timeout=30) as r:
            return json.loads(r.read())

    def count(self, caller):
        with urllib.request.urlopen(f"{self.url}/checks/{caller}", timeout=10) as r:
            return json.loads(r.read())

    def test_only_full_checks_of_this_caller(self):
        self.assertEqual(self.count("a")["full"], 0)
        self.check(caller="a")
        self.check(caller="a")
        self.check(caller="b")
        self.check(caller="a", skip_install=True)           # quick feedback
        self.check(caller="a", before_code=True)            # the tests without the change
        self.check()                                        # the runner's own check
        self.assertEqual((self.count("a")["full"], self.count("b")["full"], self.count("c")["full"]), (2, 1, 0))
        self.assertEqual(self.count("a")["started"], self.count("b")["started"])

    def test_odd_callers(self):
        for caller in ("x" * 200, "a b", "../x", 7, None, ["a"]):
            self.assertEqual(self.check(caller=caller)["code"], 0, "the check runs all the same")
        self.assertFalse(check_server.COUNTS)

    def test_memory_is_limited(self):
        with mock.patch.object(check_server, "MAX_COUNTS", 3):
            for n in range(5):
                check_server.count(f"c{n}")
            check_server.count("c2")
            check_server.count("c9")
        self.assertEqual(dict(check_server.COUNTS), {"c4": 1, "c2": 2, "c9": 1}, "the ones used last stay")


class Watch(SandboxCounts):
    """agent_checks.Watch: what the runner keeps of it while the agent works."""
    for _name in [n for n in dir(SandboxCounts) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(agent_checks, "EVERY", 0.05)
        patch.start()
        self.addCleanup(patch.stop)
        self.job = {"request": {"request_id": f"{RUN}-build-1"}, "agent_checks": 0}
        self.saved = []

    def watch(self, url=None):
        return agent_checks.Watch(self.job, self.url if url is None else url, lambda job, **f: (job.update(f), self.saved.append(f["agent_checks"])))

    def agent(self, times):
        for _ in range(times):
            self.check(caller=self.job["request"]["request_id"])

    def test_none_one_several(self):
        for times, total in ((0, 0), (1, 1), (3, 4)):        # one stage may call the agent more than once
            with self.watch():
                self.agent(times)
            self.assertEqual(self.job["agent_checks"], total)

    def test_kept_while_the_agent_works(self):
        with self.watch():
            self.agent(2)
            wait_until(lambda: self.saved and self.saved[-1] == 2)
        self.assertEqual(self.saved, sorted(set(self.saved)), "saved only when it changed")

    def test_the_sandbox_starts_again(self):
        with self.watch():
            self.agent(2)
            wait_until(lambda: self.job["agent_checks"] == 2)
            with mock.patch.object(check_server, "STARTED", "another"):
                check_server.COUNTS.clear()
                self.agent(1)
                wait_until(lambda: self.job["agent_checks"] == 3)
        self.assertEqual(self.job["agent_checks"], 3)

    def test_unknown_is_never_a_number(self):
        with self.subTest("nobody answers"), self.watch("http://127.0.0.1:9"):
            pass
        self.assertIsNone(self.job["agent_checks"])
        with self.subTest("the checks run without a sandbox"), self.watch(""):
            pass
        self.assertIsNone(self.job["agent_checks"])
        old = type("Old", (check_server.Handler,), {"do_GET": lambda h: h.reply(404, {"error": "not found"})})
        with self.subTest("a sandbox from before this was counted"), self.watch(self.serve(old)):
            pass
        self.assertIsNone(self.job["agent_checks"])
        with self.watch():                                    # later in the stage it answers: its count covers the whole stage
            self.agent(1)
        self.assertEqual(self.job["agent_checks"], 1)

    def test_an_error_of_the_agent_goes_through(self):
        with self.assertRaises(app.StageTimeout), self.watch():
            self.agent(1)
            raise app.StageTimeout("x")
        self.assertEqual(self.job["agent_checks"], 1)


class Results(unittest.TestCase):
    """What a result, and the answer to a stop, says about the version and the count."""

    def setUp(self):
        shutil.rmtree(app.JOBS_DIR, ignore_errors=True)
        os.makedirs(app.JOBS_DIR)
        self.sent = []
        for patch in (mock.patch.object(app, "log", lambda *a, **k: None), mock.patch.object(app, "RUNNER_VERSION", "dev (new)"),
                      mock.patch.object(app, "deliver", lambda job, **k: self.sent.append(job["result"])), mock.patch.dict(app.STAGES)):
            patch.start()
            self.addCleanup(patch.stop)
        self.forget()
        self.addCleanup(self.forget)

    def forget(self):
        app.JOBS.clear()
        app.STOPPED.clear()
        app.WAITING.clear()

    def job(self, stage="build", n=1, **more):
        request = {"contract_version": "1", "request_id": f"{RUN}-{stage}-{n}", "run_id": RUN, "stage": stage, "client": "acme",
                   "resume_url": "http://n8n/webhook-waiting/1"}
        job = {"request": request, "state": "queued", "result": None, "accepted_at": app.now_iso(), "started_at": None, **more}
        app.JOBS[request["request_id"]] = job
        app.save_job(job)
        return job

    def last(self):
        wait_until(lambda: self.sent)
        r = self.sent.pop()
        self.assertEqual(app.schema_errors(r, app.RESULT_SCHEMA), [])
        return r["runner_version"], (r.get("details") or {}).get("agent_checks", "absent")

    def test_a_build(self):
        def build(job):
            app.keep(job, agent_checks=3)
            return {"status": "done", "summary": "x", "details": {"module": "x_mod"}}
        app.STAGES["build"] = (lambda i: [], build)
        app.run_job(self.job(agent_checks=0))
        self.assertEqual(self.last(), ("dev (new)", 3))
        app.STAGES["build"] = (lambda i: [], lambda job: (_ for _ in ()).throw(app.StageError("before the agent")))
        app.run_job(self.job(n=2, agent_checks=0))
        self.assertEqual(self.last(), ("dev (new)", 0))
        app.run_job(self.job(n=3))                            # accepted by an older runner, which did not count: nothing ran there
        self.assertEqual(self.last(), ("dev (new)", 0))

    def test_only_a_build(self):
        app.STAGES["retro"] = (lambda i: [], lambda job: {"status": "done", "summary": "x"})
        app.run_job(self.job("retro"))
        self.assertEqual(self.last(), ("dev (new)", "absent"))

    def test_a_simulated_build(self):
        job = self.job(agent_checks=0)
        job["request"].update(simulate="done", project="X", client_profile={"code_repo": "https://github.com/acme-co/x.git"})
        app.run_job(job)
        self.assertEqual(job["result"]["status"], "done", job["result"])
        self.assertEqual(self.last(), ("dev (new)", 2))
        self.assertEqual(app.stop_run(RUN)[1]["jobs"][0]["agent_checks"], 2, "also when the run is stopped just after it")

    def test_interrupted_and_found_by_a_newer_runner(self):
        """The version that worked is named, not the one that reports it; the count is what was seen until then."""
        self.job(state="running", started_at=app.now_iso(), runner_version="dev (old)", agent_checks=2)
        self.job(n=2, state="running", started_at=app.now_iso())       # an older runner that kept neither
        self.forget()
        app.recover()
        wait_until(lambda: len(self.sent) == 2)
        self.sent.sort(key=lambda r: r["request_id"], reverse=True)
        self.assertEqual(self.last(), ("dev (old)", 2))
        self.assertEqual(self.last(), ("not recorded", None))

    def test_interrupted_by_a_shutdown(self):
        self.job(state="running", started_at=app.now_iso(), runner_version="dev (new)", agent_checks=1)
        self.addCleanup(app.STOPPING.clear)
        with mock.patch.object(os, "_exit"):
            app.shutdown(signal.SIGTERM, None)
        self.assertEqual(self.last(), ("dev (new)", 1))

    def test_a_stopped_run(self):
        self.job(state="running", started_at=app.now_iso(), runner_version="dev (old)", agent_checks=2, agent_running=True)
        self.job("review", state="queued")
        self.forget()
        app.save_stop(RUN)
        app.recover()
        jobs = app.stop_run(RUN)[1]["jobs"]
        self.assertEqual({j["stage"]: (j["runner_version"], j["agent_checks"]) for j in jobs},
                         {"build": ("dev (old)", 2), "review": (None, None)}, "a stage that never started had no version")


if __name__ == "__main__":
    unittest.main(verbosity=1)
