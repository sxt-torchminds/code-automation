"""
Unit tests for what the remember stage writes to a client's memory repository (stages.py): the lessons kept at Gate 5, the as-built
spec of the run (projects/<project>/specs/<run>.md) and the list of specs (projects/specs.md). Local git repositories stand in
for GitHub, in a temporary folder. No Claude, no Odoo, no internet.

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_memory.py
"""
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="memory-")
WORK, REMOTES = os.path.join(TMP, "work"), os.path.join(TMP, "remotes")
os.environ.setdefault("CONTRACT_DIR", next(p for p in (os.path.join(RUNNER, "contract"), os.path.join(os.path.dirname(RUNNER), "contract"))
                                              if os.path.isdir(p)))
os.environ.update(WORK_DIR=WORK, JOBS_DIR=os.path.join(WORK, "jobs"), REFS_DIR=os.path.join(TMP, "refs"))
sys.path.insert(0, RUNNER)
import app  # noqa: E402
import stages  # noqa: E402

BARE = os.path.join(REMOTES, "our-co", "memory-acme.git")
LIST = "projects/specs.md"
TOKEN = "ghp_" + "".join(chr(97 + (i * 7) % 26) + str(i % 10) for i in range(18))     # made up, put together here


def git(*argv, cwd=None):
    p = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *argv], cwd=cwd, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def push(files):
    """Somebody else's commit on the memory repository. Text; None removes the file; ("link", target) makes a link."""
    seed = tempfile.mkdtemp(dir=TMP)
    git("clone", "-q", BARE, seed)
    git("checkout", "-q", "-B", "main", cwd=seed)
    for rel, text in files.items():
        path = os.path.join(seed, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if text is None:
            os.remove(path)
        elif isinstance(text, tuple):
            os.symlink(text[1], path)
        else:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "by a person", cwd=seed)
    git("push", "-q", "origin", "main", cwd=seed)


def shown(rel):
    return git("--git-dir", BARE, "show", f"main:{rel}")


def files():
    return git("--git-dir", BARE, "ls-tree", "-r", "--name-only", "main").splitlines()


def log():
    return git("--git-dir", BARE, "log", "--format=%s", "main").splitlines()


def lesson(i="M1", statement="Use self.env._ for messages.", **more):
    return {"id": i, "statement": statement, "level": "client", "curator": "ana@example.com", **more}


def spec(text="# TS as built\n\nNo differences.", **more):
    return {"text": text, "module": "x_credit_limit", "module_version": "20.0.1.0.0", "commit": "a" * 40,
            "pull_request": "https://github.com/acme-co/acme-addons/pull/1", **more}


def request(run, entries=(), as_built=None, project="Customer credit limit", **more):
    return {"contract_version": "1", "request_id": f"{run}-remember-1", "run_id": run, "stage": "remember", "client": "acme",
            "project": project, "category": "enhancement", "base_branch": "main", "resume_url": "http://n8n/webhook-waiting/1",
            "client_profile": {"code_repo": "https://github.com/acme-co/acme-addons.git", "memory_repo": "https://github.com/our-co/memory-acme.git",
                               "system": "odoo", "version": "20.0", "edition": "community"},
            "input": {"entries": list(entries), **({"as_built": as_built} if as_built is not None else {})}, **more}


class Remember(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(REMOTES, ignore_errors=True)
        git("init", "-q", "--bare", "-b", "main", BARE)
        push({"client/conventions.md": "# Conventions\n\n- Module names start with x_.\n"})
        names = ("GIT_CREDENTIAL_HELPER", "StageError", "GitHubError", "GitHubNotSetUp", "failure", "repo_name", "base_env",
                 "stage_timeout_seconds", "db_password", "not_stopped", "keep")
        self.h = type("H", (), {n: (staticmethod(getattr(app, n)) if callable(getattr(app, n)) and not isinstance(getattr(app, n), type)
                                    else getattr(app, n)) for n in names})
        self.h.GITHUB_RETRY_DELAYS, self.h.WORK_DIR, self.h.JOBS_DIR = (0, 0), WORK, os.path.join(WORK, "jobs")
        self.events, self.before_push = [], None
        self.h.log = staticmethod(lambda event, **f: self.events.append(event))
        self.h.pause = staticmethod(lambda job, seconds: None)
        self.h.installation_for = staticmethod(lambda repo: 7)
        self.h.installation_token = staticmethod(lambda installation, repos, permissions: "ghs_test_token")
        self.h.secret_values = staticmethod(lambda: [])

        def run_process(job, argv, *more, **kw):
            if "push" in argv and self.before_push:
                self.before_push()
            return app.run_process(job, argv, *more, **kw)
        self.h.run_process = staticmethod(run_process)
        patch = mock.patch.object(stages, "GIT_BASE_URL", "file://" + REMOTES)
        patch.start()
        self.addCleanup(patch.stop)
        self.check_input, self.stage = stages.make(self.h)["remember"]

    def remember(self, *args, **kw):
        req = request(*args, **kw)
        self.assertEqual(self.check_input(req["input"]), [])
        job = {"request": req, "started_at": app.now_iso()}
        result = app.make_result(job, self.stage(job))
        self.assertNotEqual((result.get("error") or {}).get("code"), "invalid_output", result)
        return result

    def test_spec_and_lessons(self):
        r = self.remember("R-20261225-10", [lesson()], spec())
        path = "projects/customer-credit-limit/specs/R-20261225-10.md"
        self.assertEqual((r["status"], r["files_changed"]), ("done", ["client/lessons.md", path, LIST]))
        self.assertEqual((r["details"], r["cost_usd"]), ({"entries": 1, "spec": path}, None))
        self.assertEqual(r["commit"], git("--git-dir", BARE, "rev-parse", "main"))
        self.assertEqual(log()[0], "R-20261225-10: 1 lesson(s) kept at Gate 5 and the as-built spec (Customer credit limit)")
        self.assertEqual(len(log()), 2, "one commit for both")
        self.assertIn("1 lesson and the as-built spec committed to our-co/memory-acme", r["summary"])
        text = shown(path)
        head, body = text.split("\n---\n", 1)
        head = dict(line.split(": ", 1) for line in head.splitlines()[1:])
        written = json.loads(head.pop("written"))
        self.assertRegex(written, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        self.assertEqual({k: json.loads(v) for k, v in head.items()}, {
            "run": "R-20261225-10", "project": "Customer credit limit", "client": "acme", "module": "x_credit_limit",
            "module_version": "20.0.1.0.0", "odoo": "20.0 community", "category": "enhancement",
            "pull_request": "https://github.com/acme-co/acme-addons/pull/1", "commit": "a" * 40})
        self.assertEqual(body.strip(), "# TS as built\n\nNo differences.\n\n# Release notes\n\nnot recorded\n\n# Deployment\n\nnot recorded",
                         "a request from before the release notes were sent: the file says that they are missing")
        line, = [x for x in shown(LIST).splitlines() if x.startswith("- ")]
        for part in ("x_credit_limit", "20.0.1.0.0", "Customer credit limit", "enhancement", written[:10], "R-20261225-10",
                     "(customer-credit-limit/specs/R-20261225-10.md)"):
            self.assertIn(part, line)
        self.assertIn("client/conventions.md", files(), "earlier memory is kept")

    def test_the_release_notes_are_below_the_spec(self):
        """In the same file and commit. A retry files them once, and the same run's later notes take the place of the first."""
        more = {"release_notes": "## Release notes\n\n- A credit limit per customer.\r\n- Set it on the contact.", "deployment": "- **Module:** `x_credit_limit`, version 20.0.1.0.0"}
        path = "projects/customer-credit-limit/specs/R-20261225-50.md"
        first = self.remember("R-20261225-50", [], spec(**more))
        self.assertEqual((len(log()), first["files_changed"]), (2, [path, LIST]))
        text = shown(path)
        self.assertTrue(text.endswith("No differences.\n\n# Release notes\n\n- A credit limit per customer.\n- Set it on the contact.\n\n"
                                      "# Deployment\n\n- **Module:** `x_credit_limit`, version 20.0.1.0.0"), text)
        again = self.remember("R-20261225-50", [], spec(**more))
        self.assertEqual((again["commit"], again["files_changed"]), (first["commit"], []))
        self.assertEqual(self.remember("R-20261225-50", [], spec(**{**more, "release_notes": "- Corrected."}))["files_changed"], [path])
        self.assertIn("# Release notes\n\n- Corrected.\n\n# Deployment", shown(path))
        self.assertNotIn("Set it on the contact", shown(path))

    def test_a_file_of_before(self):
        """A spec filed before the release notes were kept stays as it is, and is still in the list."""
        old = '---\nrun: "R-20261225-51"\nwritten: "2026-12-25 10:00:00"\nproject: "Old"\nmodule: "x_old"\n---\n\n# Old spec\n'
        push({"projects/old/specs/R-20261225-51.md": old})
        self.remember("R-20261225-52", [], spec(release_notes=None, deployment=None))
        self.assertEqual(shown("projects/old/specs/R-20261225-51.md"), old.strip())
        self.assertIn("R-20261225-51.md", shown(LIST))
        self.assertEqual(shown("projects/customer-credit-limit/specs/R-20261225-52.md").count("not recorded"), 2)

    def test_no_lessons(self):
        r = self.remember("R-20261225-11", [], spec())
        self.assertEqual((r["status"], r["details"]["entries"]), ("done", 0))
        self.assertIn("The as-built spec was committed to our-co/memory-acme", r["summary"])
        self.assertEqual(log()[0], "R-20261225-11: the as-built spec (Customer credit limit)")
        self.assertNotIn("client/lessons.md", files())

    def test_a_request_of_before(self):
        """Lessons only, as n8n sent them before specs were kept: nothing about specs."""
        r = self.remember("R-20261225-12", [lesson(), lesson("M2", "Second.", level="project")])
        self.assertEqual(r["files_changed"], ["client/lessons.md", "projects/customer-credit-limit/lessons.md"])
        self.assertEqual(log()[0], "R-20261225-12: 2 lesson(s) kept at Gate 5 (Customer credit limit)")
        self.assertIn("2 lessons committed to our-co/memory-acme", r["summary"])
        self.assertFalse([f for f in files() if "specs" in f])

    def test_the_same_run_again(self):
        """A retry after the answer was lost files nothing twice. Another text of the same run takes the place of the first."""
        first = self.remember("R-20261225-13", [lesson(), lesson("", "No id."), lesson("", "No id either.")], spec())
        with mock.patch.object(stages, "datetime", wraps=stages.datetime) as clock:
            clock.now.return_value = stages.datetime(2031, 1, 2, 3, 4, 5)
            again = self.remember("R-20261225-13", [lesson()], spec())
            self.assertEqual((again["status"], again["commit"], again["files_changed"]), ("done", first["commit"], []))
            self.assertIn("already in our-co/memory-acme", again["summary"])
            self.assertEqual(len(log()), 2)
            self.remember("R-20261225-13", [], spec("# Corrected"))
        self.assertEqual(shown("client/lessons.md").count("Use self.env._"), 1)
        self.assertEqual([shown("client/lessons.md").count(x) for x in ("No id.", "No id either.")], [1, 1])
        text = shown("projects/customer-credit-limit/specs/R-20261225-13.md")
        self.assertIn("# Corrected", text)
        self.assertIn("2031-01-02", text)
        self.assertNotIn("No differences", text)
        self.assertEqual(shown(LIST).count("R-20261225-13.md"), 1)

    def test_line_ends(self):
        """Windows line ends, in the spec and in a list a person edited: a repository that normalizes them still takes a retry."""
        push({".gitattributes": "* text=auto\n", LIST: "# Our notes\r\n\r\nAsk Ana.\r\n"})
        first = self.remember("R-20261225-19", [lesson()], spec("# One\r\n\r\nTwo.\r\n"))
        again = self.remember("R-20261225-19", [lesson()], spec("# One\r\n\r\nTwo.\r\n"))
        self.assertEqual((first["status"], again["status"], again["commit"], again["files_changed"]), ("done", "done", first["commit"], []))
        with mock.patch.object(stages, "spec_list", lambda memory, real=stages.spec_list: real(memory).replace("\n", "\r\n")):
            again = self.remember("R-20261225-19", [lesson()], spec("# One\n\nTwo."))        # only line ends differ: nothing to commit
        self.assertEqual((again["status"], again["commit"], again["files_changed"]), ("done", first["commit"], []))

    def test_a_later_run_of_the_same_module(self):
        """Both specs stay, and the list says which one counts: also for another project, not for another module."""
        texts = {}
        for i, (run, project, module) in enumerate((("R-20261225-9", "Customer credit limit", "x_credit_limit"),
                                                    ("R-20261225-20", "Labels", "x_labels"),
                                                    ("R-20261225-100", "Credit limit, phase 2", "x_credit_limit"))):
            with mock.patch.object(stages, "datetime", wraps=stages.datetime) as clock:
                clock.now.return_value = stages.datetime(2026, 12, 25, 10, 0, 0)          # the same second: the run decides
                self.remember(run, [], spec(f"# Spec {i}", module=module), project=project)
            texts[run] = i
        lines = [x for x in shown(LIST).splitlines() if x.startswith("- ")]
        self.assertEqual([next(r for r in texts if f"/{r}.md)" in x) for x in lines], ["R-20261225-100", "R-20261225-20", "R-20261225-9"])
        self.assertIn("a later run changed this module: R-20261225-100", lines[2])
        self.assertFalse([x for x in lines[:2] if "a later run" in x])
        self.assertIn("# Spec 0", shown("projects/customer-credit-limit/specs/R-20261225-9.md"))

    def test_unknown_values(self):
        """An older retro result names no module version: the header says so, and the list still tells the project apart."""
        self.remember("R-20261225-14", [], {"text": "# A"})
        self.remember("R-20261225-15", [], {"text": "# B"}, project="Other")
        text = shown("projects/customer-credit-limit/specs/R-20261225-14.md")
        for name in ("module", "module_version", "pull_request", "commit"):
            self.assertIn(f'{name}: "not recorded"', text)
        self.assertNotIn("a later run", shown(LIST))

    def test_odd_texts(self):
        """Quotes, line breaks and Markdown in the project's name break neither the header nor the list."""
        name = 'Limits: "A"\n--- | [x](y) é'
        self.remember("R-20261225-16", [], spec("---\nnot a header\n---\n\n# Real title"), project=name)
        path, = [f for f in files() if f.endswith("R-20261225-16.md")]
        self.assertEqual(stages.spec_header_of(shown(path))["project"], name)
        self.assertIn("# Real title", shown(path))
        self.assertEqual(len([x for x in shown(LIST).splitlines() if x.startswith("- ")]), 1)

    def test_secrets_stay_out(self):
        r = self.remember("R-20261225-17", [lesson(statement=f"Key {TOKEN}.")], spec(f"# Spec\n\nUses {TOKEN} to sign in.", release_notes=f"- Enter {TOKEN}.",
                                                                                             deployment=f"- Group {TOKEN}"), project="Limits")
        self.assertIn("took 4 secrets out", r["summary"])
        everything = "".join(shown(f) for f in files())
        self.assertNotIn(TOKEN, everything)
        self.assertIn("Uses [removed by the secret scan] to sign in.", everything)
        with mock.patch.object(stages.secret_scan, "clean_texts", side_effect=stages.secret_scan.ScanFailed("no scanner")):
            with self.assertRaisesRegex(app.StageError, "nothing was sent"):
                self.stage({"request": request("R-20261225-18", [], spec()), "started_at": app.now_iso()})
        self.assertEqual(len(log()), 2)

    def test_somebody_else_pushes_first(self):
        """Another run or a person pushes between the clone and the push: nothing of either is lost."""
        def once():
            self.before_push = None
            push({"client/lessons.md": "# Lessons\n\n- Theirs.\n", "projects/other/specs/R-1.md": '---\nrun: "R-1"\nmodule: "x_other"\n---\n\nx\n'})
        self.before_push = once
        r = self.remember("R-20261225-30", [lesson()], spec())
        self.assertEqual(r["status"], "done")
        text = shown("client/lessons.md")
        self.assertEqual((text.count("- Theirs."), text.count("Use self.env._")), (1, 1))
        self.assertIn("R-1.md", shown(LIST), "the list is made from what is there after the other push")
        self.assertIn("memory_push_again", self.events)

    def test_many_runs_at_once(self):
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            out = list(pool.map(lambda i: self.remember(f"R-20261225-4{i}", [lesson(statement=f"Lesson {i}.")], spec()), range(4)))
        self.assertEqual([r["status"] for r in out], ["done"] * 4, out)
        self.assertEqual([shown("client/lessons.md").count(f"Lesson {i}.") for i in range(4)], [1] * 4)
        self.assertEqual(shown(LIST).count("\n- ") + shown(LIST).startswith("- "), 4)

    def test_the_others_never_stop(self):
        """Always too late: the stage fails, says so, and can be tried again."""
        n = iter(range(100))
        self.before_push = lambda: push({f"client/{next(n)}.md": "x"})
        r = self.remember("R-20261225-31", [lesson()], spec())
        self.assertEqual((r["status"], r["error"]["retryable"]), ("failed", True))
        self.assertIn("kept changing", r["summary"])
        self.assertNotIn("client/lessons.md", files())
        self.assertLessEqual(next(n), 8)

    def test_a_refused_push(self):
        """GitHub refuses (a protected branch, an archived repository): no second try, and the reason is shown."""
        hook = os.path.join(BARE, "hooks", "pre-receive")
        with open(hook, "w") as f:
            f.write("#!/bin/sh\necho 'protected branch' >&2\nexit 1\n")
        os.chmod(hook, 0o755)
        pushes = []
        self.before_push = lambda: pushes.append(1)
        with self.assertRaisesRegex(app.StageError, "protected branch"):
            self.remember("R-20261225-32", [lesson()], spec())
        self.assertEqual(len(pushes), 1)

    def test_what_people_wrote_stays(self):
        """Their own text above the list, a spec file without a header, and a link that leads out of the repository."""
        secret = os.path.join(TMP, "outside.md")
        with open(secret, "w") as f:
            f.write('---\nrun: "R-SECRET"\n---\n')
        push({LIST: "# Our own notes\n\nAsk Ana.\n", "projects/old/specs/by-hand.md": "# By hand\n",
              "projects/old/specs/edited.md": "---\nrun: R-7\nmodule: x_hand\n---\n\nx\n", "projects/old/specs/link.md": ("link", secret)})
        self.remember("R-20261225-33", [], spec())
        self.remember("R-20261225-34", [], spec())
        text = shown(LIST)
        self.assertEqual((text.count("# Our own notes"), text.count("Ask Ana.")), (1, 1))
        self.assertNotIn("R-SECRET", text)
        self.assertIn("x_hand", text, "a header a person wrote without quotes counts too")
        self.assertIn("projects/old/specs/by-hand.md", files())
        self.assertEqual(len([x for x in text.splitlines() if x.startswith("- ")]), 3)

    def test_never_outside_the_repository(self):
        outside = os.path.join(TMP, "victim")
        os.makedirs(outside, exist_ok=True)
        push({"projects/customer-credit-limit/specs": ("link", outside)})
        with self.assertRaisesRegex(app.StageError, "outside"):
            self.remember("R-20261225-35", [], spec())
        self.assertEqual(os.listdir(outside), [])

    def test_an_empty_repository(self):
        shutil.rmtree(BARE)
        git("init", "-q", "--bare", "-b", "main", BARE)
        self.assertEqual(self.remember("R-20261225-36", [], spec())["status"], "done")
        self.assertEqual(files(), ["projects/customer-credit-limit/specs/R-20261225-36.md", LIST])

    def test_what_the_stage_accepts(self):
        ok = lambda **data: self.check_input(data) == []
        self.assertTrue(ok(entries=[lesson()]))
        self.assertTrue(ok(entries=[], as_built=spec()) and ok(as_built=spec()) and ok(entries=[lesson()], as_built={"text": "x"}))
        for bad in ({}, {"entries": []}, {"entries": "x", "as_built": spec()}, {"entries": [{"statement": ""}], "as_built": spec()},
                    {"entries": [], "as_built": {}}, {"entries": [], "as_built": {"text": " "}}, {"entries": [], "as_built": "text"},
                    {"entries": [lesson()], "as_built": {"text": 5}}):
            self.assertFalse(ok(**bad), bad)

    def test_no_memory_repository(self):
        req = request("R-20261225-37", [], spec())
        req["client_profile"]["memory_repo"] = ""
        with self.assertRaisesRegex(app.StageError, "has no memory repository"):
            self.stage({"request": req, "started_at": app.now_iso()})


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
