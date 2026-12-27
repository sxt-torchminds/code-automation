"""
Tests for stopping a run (POST /runs/<run_id>/stop), with real processes and the runner's real HTTP service, in a temporary
folder. No Claude, no GitHub, no sandbox: those are in test_stages.py (class StopRun, and Sandbox for the Gate 2 check).
Also what the runner does when n8n does not take a result.

    docker cp runner/tests/test_stop.py code-automation-runner-1:/tmp/test_stop.py
    docker exec -e RUNNER_DIR=/runner code-automation-runner-1 python3 /tmp/test_stop.py
"""
import http.server
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="stop-")
WORK = os.path.join(TMP, "work")
os.environ.setdefault("CONTRACT_DIR", next(p for p in (os.path.join(RUNNER, "contract"), os.path.join(os.path.dirname(RUNNER), "contract"))
                                              if os.path.isdir(p)))
os.environ.update(WORK_DIR=WORK, JOBS_DIR=os.path.join(WORK, "jobs"), HOME=os.path.join(TMP, "home"))
sys.path.insert(0, RUNNER)
import app  # noqa: E402

A, B = "R-20261224-1", "R-20261224-10"                       # one's number is the start of the other's
SLEEP = ["sh", "-c", "sleep 98765 & setsid sleep 98766 & echo $! > \"$1\"; wait", "x"]     # one child leaves the process group


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def wait_until(ready, seconds=20):
    end = time.time() + seconds
    while not ready():
        if time.time() > end:
            raise AssertionError("not in time")
        time.sleep(0.05)


def alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


class Stop(unittest.TestCase):
    def setUp(self):
        self.assertTrue(app.WORK_DIR.startswith(TMP) and app.JOBS_DIR.startswith(TMP), "the test would touch the runner's real data")
        shutil.rmtree(TMP, ignore_errors=True)
        os.makedirs(app.JOBS_DIR)
        self.lines, self.results, self.refusals = [], [], []                # refusals: what n8n answers first, before it takes a result
        test = self

        class N8n(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                result = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                status, message = test.refusals.pop(0) if test.refusals else (200, "")
                if status == 200:
                    test.results.append(result)
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps({"code": status, "message": message}).encode())

            def log_message(self, *a):
                pass
        self.n8n = http.server.ThreadingHTTPServer(("127.0.0.1", 0), N8n)
        self.runner = app.Server(("127.0.0.1", 0), app.Handler)
        self.url = f"http://127.0.0.1:{self.runner.server_port}"
        for server in (self.n8n, self.runner):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        n8n = f"http://127.0.0.1:{self.n8n.server_port}"
        for patch in (mock.patch.object(app, "log", lambda event, **f: self.lines.append((event, f))),
                      mock.patch.object(app, "read_secret", lambda name: "token"),
                      mock.patch.object(app, "N8N_PUBLIC_URL", n8n), mock.patch.object(app, "N8N_INTERNAL_URL", n8n),
                      mock.patch.object(app, "KILL_GRACE_SECONDS", 1), mock.patch.dict(app.STAGES)):
            patch.start()
            self.addCleanup(patch.stop)
        self.forget()
        self.addCleanup(self.forget)

    def forget(self):
        """The runner's memory, as after a restart."""
        app.JOBS.clear()
        app.STOPPED.clear()
        app.WAITING.clear()
        app.RUNNING.clear()

    def http(self, method, path, body=None, token="token"):
        req = urllib.request.Request(self.url + path, data=json.dumps(body or {}).encode(), method=method,
                                     headers={"X-Runner-Token": token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def request(self, run, stage="ping", n=1, **more):
        return {"contract_version": "1", "request_id": f"{run}-{stage}-{n}", "run_id": run, "stage": stage, "client": "acme",
                "resume_url": app.N8N_PUBLIC_URL + "/webhook-waiting/1", **more}

    def send(self, run, stage="ping", n=1, **more):
        return self.http("POST", "/stage", self.request(run, stage, n, **more))

    def stop(self, run):
        status, body = self.http("POST", f"/runs/{run}/stop")
        self.assertEqual(status, 200, body)
        return body

    def work(self, times=1):
        """A worker, for this many jobs."""
        def one():
            for _ in range(times):
                job = app.JOBS[app.next_job()]
                if job["state"] == "queued":
                    app.run_job(job)
        t = threading.Thread(target=one, daemon=True)
        t.start()
        return t

    def stage(self, run):
        """'ping' does this instead."""
        app.STAGES["ping"] = (app.ping_input_errors, run)

    def state(self, run, n=1):
        with open(app.job_path(f"{run}-ping-{n}"), encoding="utf-8") as f:
            return json.load(f)["state"]

    def test_a_queued_stage_never_starts_and_other_runs_go_on(self):
        for run in (A, B):
            self.assertEqual(self.send(run)[0], 202)
        body = self.stop(A)
        self.assertEqual([(j["request_id"], j["state"], j["stopped"], j["cost_usd"], j["cost_complete"]) for j in body["jobs"]],
                         [(f"{A}-ping-1", "stopped", True, None, True)])
        self.assertEqual((body["working"], self.state(A), self.state(B)), ([], "stopped", "queued"))
        self.work().join(20)
        wait_until(lambda: self.state(B) == "delivered")
        self.assertEqual([r["run_id"] for r in self.results], [B], "n8n waits for nothing of the stopped run")

    def test_a_running_stage_ends_with_everything_it_started(self):
        pid_file, steps = os.path.join(TMP, "pid"), []

        def stage(job):
            steps.append("first")
            app.run_process(job, [*SLEEP, pid_file], app.base_env(), 300)
            steps.append("second")
            return {"status": "done", "summary": "x"}
        self.stage(stage)
        self.send(A)
        worker = self.work()
        wait_until(lambda: os.path.exists(pid_file) and os.path.getsize(pid_file))
        started = time.time()
        body = self.stop(A)
        self.assertLess(time.time() - started, 10)
        worker.join(10)
        self.assertEqual((steps, body["working"], self.state(A), self.results), (["first"], [], "stopped", []))
        with open(pid_file) as f:
            wait_until(lambda pid=int(f.read()): not alive(pid), 5)          # the child in a process group of its own
        self.assertEqual(app.JOBS[f"{A}-ping-1"]["result"]["error"]["code"], "stopped")
        self.assertNotIn(f"{A}-ping-1", app.RUNNING)

    def test_a_stop_between_two_steps(self):
        """No process runs at that moment, so there is nothing to kill: the next step must not start."""
        between, go, marker = threading.Event(), threading.Event(), os.path.join(TMP, "second-step")

        def stage(job):
            app.run_process(job, ["true"], app.base_env(), 60)
            between.set()
            go.wait(20)
            app.run_process(job, ["touch", marker], app.base_env(), 60)
            return {"status": "done", "summary": "x"}
        self.stage(stage)
        self.send(A)
        worker = self.work()
        self.assertTrue(between.wait(20))
        with mock.patch.object(app, "STOP_WAIT_SECONDS", 0.5):
            self.assertEqual(self.stop(A)["working"], [f"{A}-ping-1"], "still at work, and n8n is told so")
        go.set()
        worker.join(10)
        self.assertFalse(os.path.exists(marker), "the second step started after the stop")
        body = self.stop(A)                                                  # n8n asks again
        self.assertEqual((body["working"], body["jobs"][0]["state"], self.results), ([], "stopped", []))

    def test_the_wait_before_another_try_ends_at_the_stop(self):
        job = {"request": self.request(A)}
        t0 = time.time()
        threading.Timer(0.5, app.save_stop, [A]).start()
        self.assertRaises(app.StageStopped, app.pause, job, 60)
        self.assertLess(time.time() - t0, 5)
        tries = []
        with mock.patch.object(app, "github_once", lambda *a: tries.append(a) or (502, {})):
            self.assertRaises(app.StageStopped, app.github, "POST", "/repos/x/y/pulls", "t", delays=(0, 0),
                              before=lambda: app.not_stopped(job))
        self.assertEqual(tries, [], "no GitHub call after the stop")

    def test_github_is_not_tried_again_after_a_stop(self):
        job, tries = {"request": self.request(A)}, []

        def lost(*a):
            tries.append(a)
            app.save_stop(A)                                                 # stopped while the first try was under way
            return 502, {}
        with mock.patch.object(app, "github_once", lost):
            self.assertRaises(app.StageStopped, app.github, "POST", "/repos/x/y/pulls", "t", delays=(0, 0, 0),
                              before=lambda: app.not_stopped(job))
        self.assertEqual(len(tries), 1)

    def test_a_result_that_comes_before_n8n_waits_for_it(self):
        """n8n sends the stage and only then goes to sleep. Until it sleeps it answers 409, in its own words (waiting-webhooks.js)."""
        def deliver(*refusals):
            self.results.clear()
            self.lines.clear()
            self.refusals[:] = refusals
            job = {"request": self.request(A), "result": {"run_id": A}, "state": "finished"}
            took = app.deliver(job, retry_delays=(0, 0, 0))
            return took, job["state"], len(self.results), [event for event, _ in self.lines if event.startswith("callback")]
        for early in ('The execution "7" is running already.', 'The execution "7" is about to resume.'):
            with self.subTest(early):
                self.assertEqual(deliver((409, early), (409, early)),
                                 (True, "delivered", 1, ["callback_retry", "callback_retry", "callback_sent"]))
        self.assertEqual(deliver(*[(409, "The execution is running already.")] * 3)[:3], (False, "undeliverable", 0), "not for ever")
        for status, final in ((409, 'The execution "7 has finished already.'), (409, 'The execution "7" has finished with error.'),
                              (403, "Authorization data is wrong!"), (404, 'The execution "7" does not exist.')):
            with self.subTest(final):
                self.assertEqual(deliver((status, final)), (False, "undeliverable", 0, ["callback_gave_up"]), "n8n never takes it")

    def test_a_restart_after_a_stop(self):
        """The stop outlives the runner: nothing of the run starts or is reported, and later stages are refused."""
        for run in (A, B):
            self.send(run)
        app.save_stop(A)                                                     # the power went out right after the stop was saved
        running = dict(app.JOBS[f"{A}-ping-1"], state="running", request=self.request(A, n=2), started_at=app.now_iso(), cost_usd=1.5,
                       agent_running=True)
        app.save_job(running)
        self.forget()
        app.recover()
        self.assertEqual((self.state(A), self.state(A, 2), self.state(B), app.WAITING), ("stopped", "stopped", "queued", [f"{B}-ping-1"]))
        status, body = self.send(A, n=3)
        self.assertEqual(status, 409, body)
        self.assertIn("was stopped in n8n", body["error"])
        self.assertFalse(os.path.exists(app.job_path(f"{A}-ping-3")))
        self.assertEqual(self.send(B, n=2)[0], 202)
        second = self.stop(A)["jobs"][1]
        self.assertEqual((second["cost_usd"], second["cost_complete"]), (1.5, False), "Claude was at work: its last call is not counted")
        time.sleep(0.3)
        self.assertEqual(self.results, [])

    def test_a_restart_during_a_stop_reports_nothing(self):
        """docker stop while a stopped stage is still ending."""
        self.send(A)
        self.send(B)
        for run in (A, B):
            app.set_state(app.JOBS[f"{run}-ping-1"], "running", started_at=app.now_iso())
        app.save_stop(A)
        with mock.patch.object(os, "_exit"):
            app.shutdown(signal.SIGTERM, None)
        self.addCleanup(app.STOPPING.clear)
        self.assertEqual((self.state(A), self.state(B)), ("stopped", "delivered"))
        self.assertEqual([(r["run_id"], r["error"]["code"]) for r in self.results], [(B, "interrupted")])

    def test_a_damaged_stop_file_still_counts(self):
        app.save_stop(A)
        with open(os.path.join(app.stops_dir(), f"{A}.json"), "w") as f:
            f.write("{")
        self.forget()
        app.recover()
        self.assertEqual(self.send(A)[0], 409)

    def test_a_later_stage_is_refused_before_anything_is_stored(self):
        self.stop(A)                                                         # a run the runner has no job of (stopped at intake)
        doc = {"kind": "FS", "name": "fs.md", "media_type": "text/markdown", "content_base64": "eA=="}
        status, body = self.send(A, "analyse", simulate="done", documents=[doc], client_profile={
            "code_repo": "https://github.com/a/b.git", "memory_repo": "https://github.com/a/m.git", "system": "odoo", "version": "20.0",
            "edition": "community"})
        self.assertEqual(status, 409, body)
        self.assertFalse(os.path.exists(os.path.join(WORK, A)), "its documents were stored")
        self.assertEqual(self.send(B)[0], 202)

    def test_a_simulated_stage_ends_at_once(self):
        with mock.patch.object(app, "SIMULATED_SLOW_SECONDS", 60):
            self.send(A, "analyse", simulate="slow", client_profile={
                "code_repo": "https://github.com/a/b.git", "memory_repo": "https://github.com/a/m.git", "system": "odoo", "version": "20.0",
                "edition": "community"})
            worker = self.work()
            wait_until(lambda: app.JOBS[f"{A}-analyse-1"]["state"] == "running")
            self.assertEqual(self.stop(A)["working"], [])
            worker.join(5)
            self.assertFalse(worker.is_alive())

    def test_what_a_finished_stage_cost_and_made_is_reported(self):
        """Its result came too late for n8n: the closing report still needs it. Asked twice, the answer is the same."""
        def stage(job):
            job["reached"] = {"branch": "run/x", "commit": "abc", "push_unsure": False}
            job["cost_usd"] = 2.25
            return {"status": "done", "summary": "Built.", "cost_usd": 2.25, "branch": "run/x", "commit": "abc",
                    "pull_request": {"url": "https://github.com/a/b/pull/7", "number": 7}}
        self.stage(stage)
        self.send(A)
        self.work().join(20)
        wait_until(lambda: self.state(A) == "delivered")
        first, second = self.stop(A), self.stop(A)
        self.assertEqual(first, second)
        job = first["jobs"][0]
        self.assertEqual((job["status"], job["stopped"], job["cost_usd"], job["branch"], job["commit"], job["pull_request"]),
                         ("done", False, 2.25, "run/x", "abc", "https://github.com/a/b/pull/7"))
        self.assertEqual(sum(e == "run_stopped" for e, _ in self.lines), 1)

    def test_what_was_on_github_when_it_was_stopped(self):
        def stage(job):
            job["reached"] = {"branch": "run/x", "commit": "abc", "push_unsure": True}
            job["cost_usd"], job["agent_running"] = 0.75, False
            app.save_stop(A)
            app.not_stopped(job)
        self.stage(stage)
        self.send(A)
        self.work().join(20)
        job = self.stop(A)["jobs"][0]
        self.assertEqual((job["state"], job["stopped"], job["push_unsure"], job["branch"], job["cost_usd"], job["cost_complete"]),
                         ("stopped", True, True, "run/x", 0.75, True))

    def test_a_stop_that_cannot_be_saved_is_not_confirmed(self):
        self.send(A)
        with mock.patch.object(os, "replace", side_effect=OSError("disk full")):
            status, body = self.http("POST", f"/runs/{A}/stop")
        self.assertEqual(status, 500, body)
        self.assertEqual((app.is_stopped(A), self.state(A)), (False, "queued"))

    def test_who_may_stop_and_what(self):
        self.assertEqual(self.http("POST", f"/runs/{A}/stop", token="wrong")[0], 401)
        for bad in ("..", "a%2Fb", ".hidden", "x" * 101):
            self.assertEqual(self.http("POST", f"/runs/{bad}/stop")[0], 400, bad)
        self.assertEqual(app.STOPPED, {})

    def test_the_time_limit_also_ends_what_left_the_process_group(self):
        pid_file = os.path.join(TMP, "pid")
        with self.assertRaises(app.StageTimeout):
            app.run_process({"request": self.request(A)}, [*SLEEP, pid_file], app.base_env(), 1)
        with open(pid_file) as f:
            self.assertFalse(alive(int(f.read())))

    def test_cleanup_keeps_the_stop(self):
        self.send(A)
        self.stop(A)
        app.JOBS[f"{A}-ping-1"]["updated_at"] = "2020-01-01T00:00:00+00:00"
        app.prune()
        self.assertEqual(app.JOBS, {})
        self.forget()
        app.recover()
        self.assertEqual(self.send(A)[0], 409, "the stop went with the old job files")


if __name__ == "__main__":
    unittest.main(verbosity=2)
