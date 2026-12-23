"""
Unit tests for the runner's cleanup of old client data (prune), in a temporary folder.

    docker cp runner/tests/test_cleanup.py code-automation-runner-1:/tmp/test_cleanup.py
    docker exec -e RUNNER_DIR=/runner code-automation-runner-1 python3 /tmp/test_cleanup.py

It never looks at the runner's own /work or sessions: both are set to the temporary folder before the runner's code loads.
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="cleanup-")
WORK, HOME = os.path.join(TMP, "work"), os.path.join(TMP, "home")
os.environ.setdefault("CONTRACT_DIR", next(p for p in (os.path.join(RUNNER, "contract"), os.path.join(os.path.dirname(RUNNER), "contract"))
                                              if os.path.isdir(p)))
os.environ.update(WORK_DIR=WORK, JOBS_DIR=os.path.join(WORK, "jobs"), HOME=HOME)
sys.path.insert(0, RUNNER)
import app  # noqa: E402

DAY = 24 * 3600
SESSIONS = os.path.join(HOME, ".claude", "projects")


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def aged(path, days):
    then = time.time() - days * DAY
    for folder, _, files in os.walk(path, topdown=False):
        for name in files:
            os.utime(os.path.join(folder, name), (then, then))
        os.utime(folder, (then, then))


def put(path, text="x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def workspace(run, days):
    ws = os.path.join(WORK, run)
    for name in ("CLAUDE.md", "run.json", "repo/secret_client_code.py", "spec/fs.docx"):
        put(os.path.join(ws, name))
    aged(ws, days)
    return ws


def session(run, days):
    folder = os.path.join(SESSIONS, "-".join(WORK.split("/")).replace("_", "-") + "-" + run)
    put(os.path.join(folder, "0a1b.jsonl"))
    aged(folder, days)
    return folder


def job(run, state, days):
    at = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    data = {"request": {"request_id": f"{run}-build-1", "run_id": run, "stage": "build", "resume_url": "http://n8n/x"},
            "state": state, "accepted_at": at, "updated_at": at, "result": None}
    app.JOBS[f"{run}-build-1"] = data
    put(app.job_path(f"{run}-build-1"), json.dumps(data))
    return app.job_path(f"{run}-build-1")


class Cleanup(unittest.TestCase):
    def setUp(self):
        self.assertTrue(app.WORK_DIR.startswith(TMP) and app.JOBS_DIR.startswith(TMP) and app.CLAUDE_SESSIONS.startswith(TMP),
                        "the test would touch the runner's real data")
        shutil.rmtree(TMP, ignore_errors=True)
        os.makedirs(app.JOBS_DIR)
        os.makedirs(SESSIONS)
        app.JOBS.clear()
        self.lines = []
        for patch in (mock.patch.object(app, "log", lambda event, **f: self.lines.append((event, f))),
                      mock.patch.object(app, "JOB_RETENTION_DAYS", 30)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_only_what_is_old_and_finished_goes(self):
        old, new = "R-20261101-1", "R-20261220-2"
        gone = [workspace(old, 31), session(old, 31), job(old, "delivered", 31), job("R-20261101-3", "undeliverable", 31)]
        stay = [workspace(new, 29), session(new, 29), job(new, "delivered", 29)]
        for name in ("oca-20.0", "R-20261101-1-notes", "somebody"):          # not a run's folder, however old
            put(os.path.join(WORK, name, "file"))
            aged(os.path.join(WORK, name), 400)
            stay.append(os.path.join(WORK, name))
        other = os.path.join(SESSIONS, "-home-runner")
        put(os.path.join(other, "s.jsonl"))
        aged(other, 400)
        app.prune()
        self.assertEqual([p for p in gone if os.path.exists(p)], [])
        self.assertEqual([p for p in [*stay, other] if not os.path.exists(p)], [])
        self.assertEqual(sorted(app.JOBS), [f"{new}-build-1"])
        self.assertEqual([e for e, _ in self.lines], ["workspace_deleted", "sessions_deleted"])
        app.prune()                                                          # nothing left to do
        self.assertEqual(len(self.lines), 2)

    def test_a_run_at_work_is_never_touched(self):
        for n, state in enumerate(("queued", "running", "finished")):
            run = f"R-20261101-{n}"
            stay = [workspace(run, 90), session(run, 90), job(run, state, 90)]
            app.prune()
            self.assertEqual([p for p in stay if not os.path.exists(p)], [], state)

    def test_a_recent_stage_keeps_the_run(self):
        ws = workspace("R-20261101-1", 90)
        os.utime(os.path.join(ws, "CLAUDE.md"))                              # a stage ran today
        app.prune()
        self.assertTrue(os.path.exists(os.path.join(ws, "repo", "secret_client_code.py")))

    def test_an_interrupted_cleanup_is_finished(self):
        half = os.path.join(WORK, app.DELETED + "R-20261101-1")
        put(os.path.join(half, "repo", "a.py"))
        app.prune()
        self.assertFalse(os.path.exists(half))

    def test_one_folder_never_stops_the_others(self):
        first, second = workspace("R-20261101-1", 60), workspace("R-20261101-2", 60)
        real = os.rename

        def rename(a, b):
            if a == first:
                raise PermissionError("not allowed")
            real(a, b)
        with mock.patch.object(app.os, "rename", rename):
            app.prune()
        self.assertEqual((os.path.exists(first), os.path.exists(second)), (True, False))
        self.assertIn("cleanup_failed", [e for e, _ in self.lines])

    def test_at_start_up_and_then_again(self):
        gone, busy = workspace("R-20261101-1", 60), workspace("R-20261101-2", 60)
        old = job("R-20261101-1", "delivered", 60)
        job("R-20261101-2", "queued", 60)
        app.JOBS.clear()                                                     # a new process knows only the files
        with mock.patch.object(app, "enqueue"):
            app.recover()
        self.assertEqual([os.path.exists(p) for p in (gone, old, busy)], [False, False, True])
        # the daily thread: goes on after an error, and stops with the runner
        done, stop = [], threading.Event()

        def prune():
            done.append(1)
            if len(done) == 1:
                raise RuntimeError("disk trouble")
            if len(done) == 3:
                stop.set()
        with mock.patch.object(app, "STOPPING", stop), mock.patch.object(app, "prune", prune):
            thread = threading.Thread(target=app.daily_cleanup, args=(0.01,), daemon=True)
            thread.start()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(done), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
