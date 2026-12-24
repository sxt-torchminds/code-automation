"""
Fast tests of Gate 2 and of what keeps the code it runs away from everything else (seconds; no Odoo, no network, no cost).

    docker cp runner/tests/test_gate2.py code-automation-runner-1:/tmp/test_gate2.py
    docker exec -e RUNNER_DIR=/runner code-automation-runner-1 python3 /tmp/test_gate2.py

Covered: which tests count for an acceptance criterion; the test-first proof (which test shows that the change is missing); the copy of a run's files that the sandbox gets and how it is
unpacked; the check that needs Git; the agent's git (git_guard.py) and the runner's own Git settings
(stages.clean_git_settings). The checks on real Odoo, and the running sandboxes, are in test_stages.py.
"""
import base64
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(HERE)
ADAPTER = next(p for p in (os.path.join(RUNNER, "adapters"), os.path.join(os.path.dirname(RUNNER), "adapters"))
               if os.path.isdir(p))
CHECK = os.path.join(ADAPTER, "odoo", "check.py")
sys.path.insert(0, RUNNER)
import check_server  # noqa: E402
import stages        # noqa: E402

spec = importlib.util.spec_from_file_location("gate2_check", CHECK)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)
GIT_GUARD = next(p for p in (os.path.join(RUNNER, "git_guard.py"), "/usr/local/bin/git") if os.path.exists(p))
GIT = "/usr/bin/git"


def write(path, text, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    if mode:
        os.chmod(path, mode)
    return path


def git(repo, *args):
    return subprocess.run([GIT, "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class Folder(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="gate2-test-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())

    def path(self, *parts):
        return os.path.join(self.dir, *parts)


class AcceptanceCriteria(Folder):
    """Every criterion needs a test function of its own that ran."""

    def judge(self, criteria, body, ran=None):
        write(self.path("ts.md"), "".join(f"- AC-{n} something\n" for n in criteria))
        write(self.path("x_mod", "tests", "test_it.py"), body)
        return check.ac_check(self.path("x_mod"), self.path("ts.md"), ran)

    @staticmethod
    def class_with(*names, cls="TestIt"):
        return f"from odoo.tests import TransactionCase\n\n\nclass {cls}(TransactionCase):\n" + "".join(f"    def {n}(self):\n        pass\n" for n in names)

    def test_ten_does_not_cover_one(self):
        r = self.judge(range(1, 11), self.class_with(*(f"test_ac{n}_x" for n in range(2, 11))))
        self.assertFalse(r["ok"], r)
        self.assertIn("no test function names AC-1 in", r["summary"])

    def test_all_covered(self):
        r = self.judge(range(1, 11), self.class_with(*(f"test_ac{n}_x" for n in range(1, 11))))
        self.assertEqual(r, {"ok": True, "summary": "AC-1 to AC-10 each have a test"})

    def test_text_that_is_no_test(self):
        for name, body in {
                "comment": "# AC-1 todo\n" + self.class_with("test_other"),
                "comment in a test": "class T(C):\n    def test_other(self):\n        # AC-1\n        pass\n",
                "string": "class T(C):\n    def test_other(self):\n        x = 'AC-1'\n",
                "helper": self.class_with("test_other", "_ac1_helper"),
                "class docstring": 'class T(C):\n    """AC-1"""\n    def test_other(self):\n        pass\n',
                "outside a class": "def test_ac1():\n    pass\n",
                "part of a word": self.class_with("test_mac1_address")}.items():
            with self.subTest(name):
                self.assertFalse(self.judge([1], body)["ok"])

    def test_every_way_to_name_one(self):
        for body in (self.class_with("test_ac1_x"), self.class_with("test_ac_1_x"), self.class_with("test_AC1"), self.class_with("test_x_ac1"),
                     'class T(C):\n    def test_x(self):\n        """AC-1: refused."""\n',
                     'class T(C):\n    async def test_x(self):\n        """Covers AC 1 and AC-2."""\n'):
            with self.subTest(body):
                self.assertTrue(self.judge([1], body)["ok"])

    def test_it_must_have_run(self):
        body = self.class_with("test_ac1_x", "test_ac2_x")
        self.assertTrue(self.judge([1, 2], body, {("TestIt", "test_ac1_x"), ("TestIt", "test_ac2_x")})["ok"])
        r = self.judge([1, 2], body, {("TestIt", "test_ac1_x")})
        self.assertFalse(r["ok"])
        self.assertIn("the tests of AC-2 did not run", r["summary"])

    def test_inherited_test_counts(self):
        body = self.class_with("test_ac1_x", cls="Common")
        self.assertTrue(self.judge([1], body, {("TestReal", "test_ac1_x")})["ok"])
        # the same function name in another class of its own says nothing about this one
        both = body + self.class_with("test_ac1_x", cls="TestOther").replace("pass", "'no'")
        self.assertTrue(self.judge([1], both, {("TestOther", "test_ac1_x")})["ok"])
        self.assertFalse(self.judge([1], self.class_with("test_ac1_x") + self.class_with("test_y", cls="B"), {("B", "test_y")})["ok"])

    def test_unreadable_test_file_and_no_criteria(self):
        self.assertFalse(self.judge([1], "class T(:\n  def test_ac1")["ok"])
        self.assertIn("lists no acceptance criteria", self.judge([], self.class_with("test_ac1_x"))["summary"])


class TestFirst(Folder):
    """What a test did without the change, and what that proves."""
    HEAD = "from odoo.tests import TransactionCase\n\n\nclass TestX(TransactionCase):\n"

    def files(self, body, head=None):
        return check.TestFiles([("tests/test_x.py", ((self.HEAD if head is None else head) + body).encode())])

    def judge(self, body, errors=None, before="", want="AC-1", started=True, skipped=(), classes=None, head=None):
        now = self.files(body, head)
        seen = {"started": set(now.all()) if started else set(), "skipped": set(skipped), "errors": errors or {}, "classes": classes or {}}
        return check.judge_tests(now, self.files(before, head) if before else check.TestFiles([]), seen, [want])[want]

    TEST = "    def test_ac1_x(self):\n        self.assertTrue(self.env['x.y'])\n"

    def test_reasons(self):
        right = ["AssertionError: 1 != 2", "AssertionError", "KeyError: 'x.bank'", "odoo.exceptions.UserError: No.",
                 "AttributeError: 'res.partner' object has no attribute 'x_limit'", "ValueError: Invalid field 'x' on model 'res.partner'",
                 "ValueError: External ID not found in the system: x.y", "psycopg2.errors.UndefinedColumn: column x does not exist",
                 "TypeError: ResPartner.check() got an unexpected keyword argument 'x'"]
        wrong = {"ImportError: cannot import name 'x'": "import", "ModuleNotFoundError: No module named 'x'": "import",
                 "NameError: name 'x' is not defined": "does not know", "AttributeError: 'TestX' object has no attribute 'asertTrue'": "mistake",
                 "AttributeError: 'NoneType' object has no attribute 'name'": "mistake", "IndexError: list index out of range": "mistake",
                 "KeyError: 1": "mistake", "ZeroDivisionError: division by zero": "mistake", "": "mistake",
                 "TypeError: 'NoneType' object is not iterable": "mistake"}
        for error in right:
            with self.subTest(error):
                self.assertEqual(check.wrong_reason(error), "")
        for error, why in wrong.items():
            with self.subTest(error):
                self.assertIn(why, check.wrong_reason(error))
                r = self.judge(self.TEST, {"TestX.test_ac1_x": [error]})
                self.assertEqual((r["ok"], r["tests"][0]["result"]), (False, "wrong"))
        self.assertIn("helper", check.wrong_reason("TypeError: TestX.make() takes 1 positional argument but 2 were given", {"make": []}))

    def test_results(self):
        bad = {"TestX.test_ac1_x": ["KeyError: 'x.y'"]}
        r = self.judge(self.TEST, bad)
        self.assertEqual(r, {"ok": True, "problem": "", "tests": [{"test": "TestX.test_ac1_x", "result": "failed", "how": "KeyError: 'x.y'"}]})
        for name, (out, result) in {
                "passes": (self.judge(self.TEST), "passed"),
                "skipped": (self.judge(self.TEST, skipped=["TestX.test_ac1_x"]), "skipped"),
                "not imported": (self.judge(self.TEST, started=False), "not run"),
                "no assert": (self.judge("    def test_ac1_x(self):\n        self.env['x.y']\n", bad), "empty")}.items():
            with self.subTest(name):
                self.assertEqual((out["ok"], out["tests"][0]["result"]), (False, result))
        with self.subTest("the class could not start"):
            self.assertTrue(self.judge(self.TEST, started=False, classes={"TestX": ["KeyError: 'x.y'"]})["ok"])
            self.assertFalse(self.judge(self.TEST, started=False, classes={"TestX": ["NameError: name 'q' is not defined"]})["ok"])
        with self.subTest("one good test is enough"):
            self.assertTrue(self.judge(self.TEST + self.TEST.replace("ac1_x", "ac1_other"), bad)["ok"])

    def test_only_new_or_changed_tests_count(self):
        bad = {"TestX.test_ac1_x": ["AssertionError"]}
        r = self.judge(self.TEST, bad, before=self.TEST)
        self.assertFalse(r["ok"])
        self.assertIn("(TestX.test_ac1_x was there before)", r["problem"])
        self.assertFalse(self.judge(self.TEST.replace("\n        self", "\n        # a comment\n        self"), bad, before=self.TEST)["ok"],
                         "a comment is no change")
        self.assertTrue(self.judge(self.TEST.replace("x.y", "x.z"), bad, before=self.TEST)["ok"])
        renamed = self.HEAD.replace("TestX", "TestRenamed")
        now, old = self.files(self.TEST, renamed), self.files(self.TEST)
        seen = {"started": set(), "skipped": set(), "errors": {"TestRenamed.test_ac1_x": ["AssertionError"]}, "classes": {}}
        self.assertFalse(check.judge_tests(now, old, seen, ["AC-1"])["AC-1"]["ok"], "nor is another class name")

    def test_criteria_and_change_requests_are_apart(self):
        node = lambda name: self.files(f"    def {name}(self):\n        pass\n").all()[f"TestX.{name}"]        # noqa: E731
        for name, found in {"test_ac1_x": {"AC-1"}, "test_cr1_x": {"CR-1"}, "test_cr_12_ac3": {"CR-12", "AC-3"},
                            "test_acr1_x": set(), "test_x": set()}.items():
            with self.subTest(name):
                self.assertEqual(check.names_criteria(f"TestX.{name}", node(name)), found)

    def test_asserts_through_helpers(self):
        for name, (body, found) in {
                "assert": ("assert self.x", True), "assertRaises": ("with self.assertRaises(KeyError):\n            self.x()", True),
                "helper with one": ("self.verify()", True), "helper without": ("self.prepare()", False),
                "helper that calls itself": ("self.around()", False), "nothing": ("pass", False), "fail": ("self.fail()", True)}.items():
            with self.subTest(name):
                files = self.files(f"    def test_x(self):\n        {body}\n\n    def verify(self):\n        self.assertTrue(1)\n\n"
                                   "    def prepare(self):\n        return 1\n\n    def around(self):\n        self.around()\n")
                self.assertEqual(files.checks_something(files.all()["TestX.test_x"]), found)

    def test_fingerprints(self):
        two = self.TEST + "\n    def test_ac2_x(self):\n        self.assertTrue(1)\n"
        first = self.files(two).index()
        self.assertEqual(self.files(two.replace("\n    def test_ac2", "\n    # layout\n\n    def test_ac2")).index(), first)
        other = self.files(two.replace("assertTrue(1)", "assertTrue(2)")).index()
        self.assertEqual([n for n in first["tests"] if first["tests"][n] != other["tests"][n]], ["TestX.test_ac2_x"])
        self.assertEqual(other["shared"], first["shared"], "a test is not shared code")
        for name, changed in {"setUp": self.files(two + "\n    def setUp(self):\n        self.x = 1\n"),
                              "import": self.files(two, "import os\n" + self.HEAD),
                              "data file": check.TestFiles([("tests/test_x.py", (self.HEAD + two).encode()), ("tests/a.csv", b"1")])}.items():
            with self.subTest(name):
                self.assertNotEqual(changed.index()["shared"], first["shared"])
        inherits = "\n\nclass TestY(TestX):\n    pass\n"
        self.assertEqual(set(self.files(two + inherits).all()), {"TestX.test_ac1_x", "TestX.test_ac2_x", "TestY.test_ac1_x", "TestY.test_ac2_x"})
        check.TestFiles([("tests/broken.py", b"def ("), ("tests/x.bin", b"\xff\x00")]).index()

    def test_log(self):
        at = "2026-12-24 10:00:00,000 1 "
        log = "\n".join((
            at + "INFO db odoo.addons.x_mod.tests.test_x: Starting TestX.test_ac1_x ... ",
            at + "ERROR db odoo.addons.x_mod.tests.test_x: ERROR: TestX.test_ac1_x",
            "Traceback (most recent call last):", '  File "a.py", line 1, in x', "    self.env['x.y']", "KeyError: 'x.y'", "",
            "During handling of the above exception, another exception occurred:", "",
            "Traceback (most recent call last):", '  File "a.py", line 1, in x', "ValueError: Invalid field 'q'", " more of it",
            at + "ERROR db odoo.addons.other.tests.test_x: ERROR: TestO.test_ac1_x", "Traceback (most recent call last):", "KeyError: 'no'",
            at + "ERROR db odoo.tests.suite: ERROR: setUpClass (odoo.addons.x_mod.tests.test_x.TestShared)",
            "Traceback (most recent call last):", '  File "a.py", line 1, in x', "KeyError: 'x.shared'",
            at + "ERROR db odoo.tests.suite: ERROR: setUpClass (odoo.addons.x_mod_two.tests.test_x.TestNotOurs)", "KeyError: 'no'"))
        seen = check.read_log(log, "x_mod")
        self.assertEqual(seen["errors"], {"TestX.test_ac1_x": ["ValueError: Invalid field 'q'"]}, "the last error, of this module")
        self.assertEqual(seen["classes"], {"TestShared": ["KeyError: 'x.shared'"]})
        self.assertEqual(seen["started"], {"TestX.test_ac1_x"})

    def test_the_module_without_the_change(self):
        repo = self.path("repo")
        manifest = {"name": "X", "version": "20.0.1.0.0", "license": "LGPL-3", "depends": ["base"], "data": ["old.xml"]}
        for name, text in {"__init__.py": "OLD = 1\n", "__manifest__.py": repr(manifest), "old.xml": "<odoo/>", "tests/__init__.py": "",
                           "tests/test_old.py": "OLD = 1\n"}.items():
            write(os.path.join(repo, "x_mod", name), text)
        git(self.dir, "init", "-q", "-b", "main", repo)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "s")
        commit = git(repo, "rev-parse", "HEAD")
        write(os.path.join(repo, "x_mod", "__manifest__.py"), repr({**manifest, "depends": ["base", "sale"], "data": ["old.xml", "new.xml"]}))
        write(os.path.join(repo, "x_mod", "__init__.py"), "NEW = 1\n")
        write(os.path.join(repo, "x_mod", "models.py"), "NEW = 1\n")
        write(os.path.join(repo, "x_mod", "tests", "test_new.py"), "NEW = 1\n")
        os.remove(os.path.join(repo, "x_mod", "tests", "test_old.py"))
        got = dict(check.without_change(repo, "x_mod", commit))
        self.assertEqual(sorted(got), sorted(f"x_mod/{n}" for n in ("__init__.py", "__manifest__.py", "old.xml", "tests/__init__.py", "tests/test_new.py")))
        self.assertEqual(got["x_mod/__init__.py"], b"OLD = 1\n")
        self.assertEqual(eval(got["x_mod/__manifest__.py"]), {**manifest, "depends": ["base", "sale"]}, "new dependencies, not new data files")
        write(os.path.join(repo, "x_new", "__manifest__.py"), repr({**manifest, "data": ["new.xml"]}))
        write(os.path.join(repo, "x_new", "models.py"), "NEW = 1\n")
        got = dict(check.without_change(repo, "x_new", commit))
        self.assertEqual(sorted(got), ["x_new/__init__.py", "x_new/__manifest__.py"], "an empty module")
        self.assertNotIn("data", eval(got["x_new/__manifest__.py"]))


class LeftRunning(unittest.TestCase):
    """A process that the module's code leaves running does not hold up the check."""

    def test_output_and_code(self):
        started = time.monotonic()
        text, code = check.run_logged(["sh", "-c", "echo hello; echo problem >&2; sleep 60 & setsid sleep 20 & exit 3"], 30, dict(os.environ))
        self.assertEqual((text, code), ("hello\nproblem\n", 3))
        self.assertLess(time.monotonic() - started, 10)

    def test_time_limit(self):
        started = time.monotonic()
        text, code = check.run_logged(["sh", "-c", "echo hello; sleep 60"], 1, dict(os.environ))
        self.assertEqual((text, code), ("hello\n", -1))
        self.assertLess(time.monotonic() - started, 10)

    def test_end_of_a_long_output(self):
        with tempfile.TemporaryFile() as f:
            f.write(b"x" * 100 + b"END")
            self.assertEqual(check_server.tail(f, 5), "xxEND")


class OutsideModule(Folder):
    def setUp(self):
        super().setUp()
        self.repo = self.path("repo")
        write(os.path.join(self.repo, "other", "models", "keep.py"), "x = 1\n" * 30)
        git(self.dir, "init", "-q", "-b", "main", self.repo)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "start")
        git(self.repo, "checkout", "-qb", "run/R-1")
        write(os.path.join(self.repo, "x_mod", "with space é.py"), "y = 1\n")

    def judge(self, base="main"):
        return check.outside_check(self.repo, "x_mod", base)

    def test_inside(self):
        result, files = self.judge()
        self.assertTrue(result["ok"], result)
        self.assertEqual(files, ["x_mod/with space é.py"])

    def test_moved_out_of_another_module(self):
        os.rename(os.path.join(self.repo, "other", "models", "keep.py"), os.path.join(self.repo, "x_mod", "keep.py"))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "moved")
        self.assertIn("other/models/keep.py", self.judge()[0]["summary"])

    def test_unknown_base_fails(self):
        self.assertFalse(self.judge("origin/nothing")[0]["ok"])


    def test_there_or_new(self):
        """Whether the base branch has the module already decides if an upgrade is checked."""
        write(os.path.join(self.repo, "x_mod", "__manifest__.py"), "{}")
        self.assertFalse(check.on_base(self.repo, "x_mod", "main"), "a file of the change does not count")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "new")
        self.assertFalse(check.on_base(self.repo, "x_mod", "main"))
        git(self.repo, "branch", "-f", "main")
        write(os.path.join(self.repo, "x_mod", "more.py"), "y = 1\n")
        self.assertTrue(check.on_base(self.repo, "x_mod", "main"))


class Arguments(Folder):
    """The agent may start check.py with any arguments, so they may not lead it out of the workspace."""

    def run_check(self, *args):
        env = {k: v for k, v in os.environ.items() if k != "ODOO_CHECK_URL"}
        return subprocess.run([sys.executable, CHECK, *args], cwd=self.dir, env=env, capture_output=True, text=True)

    def test_refused(self):
        write(self.path("repo", "x_mod", "__manifest__.py"), "{}")
        os.symlink("/etc/passwd", self.path("link.md"))
        good = ("--repo", "repo", "--module", "x_mod")
        for extra, message in ((("--report", "/tmp/x.log"), "--report must stay"), (("--ts", "/etc/passwd"), "--ts must stay"),
                               (("--ts", "link.md"), "--ts must stay"), (("--report", "../x.log"), "--report must stay"),
                               (("--report", "CLAUDE.md"), "must be a .log file"),
                               (("--report", "repo/x.log"), "must be a .log file"),
                               (("--base=--output=/tmp/x",), "--base must be"),
                               (("--before=--output=/tmp/x",), "--before must be"), (("--before", "main"), "--before must be"),
                               (("--before", "0" * 40, "--criteria", "CR-1;x"), "--criteria must be"),
                               (("--before", "0" * 40), "needs the Gate 2 sandbox"), (("--repo", "/etc"), "--repo must stay")):
            with self.subTest(extra):
                p = self.run_check(*good, *extra)
                self.assertEqual(p.returncode, 2, p.stdout)
                self.assertIn(message, p.stderr)

    def test_quick_checks_here(self):
        write(self.path("repo", "x_mod", "__manifest__.py"), "{}")
        out = json.loads(self.run_check("--repo", "repo", "--module", "x_mod", "--skip-install").stdout)
        self.assertEqual(set(out["checks"]), {"manifest", "lint", "conventions", "dependencies", "outside_module", "secrets", "ac_tests"})
        out = json.loads(self.run_check("--repo", "repo", "--module", "../x").stdout)
        self.assertIn("not a valid Odoo module name", out["checks"]["manifest"]["summary"])


class Copy(Folder):
    """What the sandbox gets of a run, and how it unpacks it."""

    def bundle(self, fill):
        body = io.BytesIO()
        b = check.Bundle(body)
        fill(b)
        b.close()
        body.seek(0)
        return body

    def test_only_what_the_check_needs(self):
        repo, secret = self.path("repo"), write(self.path("secret.txt"), "SECRET")
        write(os.path.join(repo, "x_mod", "a.py"), "a = 1\n")
        write(os.path.join(repo, "tool.sh"), "#!/bin/sh\n", 0o755)
        write(os.path.join(repo, ".git", "config"), "[core]\n")
        write(os.path.join(repo, "x_mod", "sub", ".git", "config"), "[core]\n")
        write(os.path.join(repo, "x_mod", "__pycache__", "a.pyc"), "x")
        os.symlink("a.py", os.path.join(repo, "x_mod", "inside.py"))
        os.symlink(secret, os.path.join(repo, "x_mod", "absolute.txt"))
        os.symlink("../../secret.txt", os.path.join(repo, "x_mod", "relative.txt"))
        os.symlink(self.dir, os.path.join(repo, "x_mod", "folder"))
        os.mkfifo(os.path.join(repo, "x_mod", "pipe"))
        out = self.path("out")
        os.makedirs(out)
        check_server.unpack(self.bundle(lambda b: b.tree(repo, "repo")), out)
        got = sorted(os.path.relpath(os.path.join(r, f), out) for r, _, fs in os.walk(out) for f in fs)
        self.assertEqual(got, ["repo/tool.sh", "repo/x_mod/a.py", "repo/x_mod/inside.py"])
        self.assertEqual(os.readlink(os.path.join(out, "repo/x_mod/inside.py")), "a.py")
        self.assertTrue(os.access(os.path.join(out, "repo/tool.sh"), os.X_OK))

    def test_too_large(self):
        write(self.path("repo", "big"), "x" * 5000)
        with mock.patch.object(check, "MAX_BUNDLE_BYTES", 1000), self.assertRaises(check.BundleProblem):
            self.bundle(lambda b: b.tree(self.path("repo"), "repo"))

    def test_hostile_uploads_are_refused(self):
        def member(name, kind=tarfile.REGTYPE, link="", data=b"x"):
            info = tarfile.TarInfo(name)
            info.type, info.linkname, info.size = kind, link, len(data) if kind == tarfile.REGTYPE else 0
            return info, data
        cases = {"parent": [member("../x")], "absolute": [member("/tmp/x")], "git": [member("repo/.git/config")],
                 "device": [member("dev", tarfile.CHRTYPE)], "hard link": [member("h", tarfile.LNKTYPE, "/etc/passwd")],
                 "link out": [member("l", tarfile.SYMTYPE, "../../etc")], "absolute link": [member("l", tarfile.SYMTYPE, "/etc")],
                 "through a link": [member("l", tarfile.SYMTYPE, "d"), member("d/x"), member("l", tarfile.SYMTYPE, "d")]}
        for name, members in cases.items():
            with self.subTest(name):
                body = io.BytesIO()
                with tarfile.open(fileobj=body, mode="w:gz") as tar:
                    for info, data in members:
                        tar.addfile(info, io.BytesIO(data) if info.isreg() else None)
                body.seek(0)
                with self.assertRaises(check_server.BadRequest):
                    check_server.unpack(body, tempfile.mkdtemp(dir=self.dir))
        with self.assertRaises(check_server.BadRequest):
            check_server.unpack(io.BytesIO(b"not a tar"), tempfile.mkdtemp(dir=self.dir))

    def test_log_replaced_by_a_link(self):
        os.symlink("/etc/passwd", self.path("check.log"))
        self.assertIsNone(check_server.read_log(self.path("check.log")))
        with mock.patch.object(check_server, "MAX_LOG_BYTES", 100):
            text = check_server.read_log(write(self.path("long.log"), "a" * 500 + "END"))
        self.assertIn("bytes left out", text)
        self.assertTrue(text.endswith("END"))


class ThroughTheServer(Folder):
    """check.py and check_server.py together, on one machine: quick checks, so no Odoo is needed."""

    def setUp(self):
        super().setUp()
        self.assertFalse(check_server.DEDICATED, "never kill processes in a test")
        patch = mock.patch.object(check_server, "CHECK_SCRIPT", CHECK)
        patch.start()
        self.addCleanup(patch.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), check_server.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        repo = self.path("repo")
        write(os.path.join(repo, "x_mod", "__init__.py"), "")
        write(os.path.join(repo, "x_mod", "__manifest__.py"), repr({
            "name": "X", "version": check.ODOO_SERIES + ".1.0.0", "license": "LGPL-3", "depends": []}))
        write(os.path.join(repo, "x_mod", "tests", "__init__.py"), "from . import test_x\n")
        write(os.path.join(repo, "x_mod", "tests", "test_x.py"), AcceptanceCriteria.class_with("test_ac1_x"))
        git(self.dir, "init", "-q", "-b", "main", repo)
        git(repo, "commit", "-q", "--allow-empty", "-m", "start")
        write(self.path("ts.md"), "- AC-1 x\n")

    def ask(self, *extra, url=None):
        env = {**os.environ, "ODOO_CHECK_URL": url or self.url}
        return subprocess.run([sys.executable, CHECK, "--repo", "repo", "--module", "x_mod", "--ts", "ts.md", "--base",
                               "main", "--skip-install", *extra], cwd=self.dir, env=env, capture_output=True, text=True)

    def test_quick_checks(self):
        out = json.loads(self.ask().stdout)
        self.assertTrue(out["ok"], out)
        self.assertEqual(list(out["checks"]), ["manifest", "lint", "conventions", "dependencies", "outside_module", "secrets", "ac_tests"])
        self.assertEqual(len(out["files_changed"]), 4)

    def test_git_part_is_judged_here(self):
        write(self.path("repo", "README.md"), "outside\n")
        out = json.loads(self.ask().stdout)
        self.assertFalse(out["ok"])
        self.assertIn("README.md", out["checks"]["outside_module"]["summary"])

    def test_secret_is_judged_here(self):
        token = re.sub("[^A-Za-z0-9]", "", base64.b64encode(hashlib.sha512(b"made up").digest()).decode())[:36]
        write(self.path("repo", "x_mod", "api.py"), f'TOKEN = "ghp_{token}"\n')
        p = self.ask()
        out = json.loads(p.stdout)
        self.assertEqual([n for n, c in out["checks"].items() if not c["ok"]], ["conventions", "secrets"])
        self.assertIn("x_mod/api.py line 1", out["checks"]["secrets"]["summary"])
        self.assertNotIn(token, p.stdout + p.stderr)

    def test_lint_counts_what_the_change_adds(self):
        """The sandbox gets the module as it is on the base branch, and judges only what the change brings in."""
        repo, old = self.path("repo"), "def f(name):\n    print(name)\n"
        write(os.path.join(repo, "x_mod", "old.py"), old)
        out = json.loads(self.ask().stdout)
        self.assertEqual([n for n, c in out["checks"].items() if not c["ok"]], ["lint"])
        self.assertIn("old.py line 2: Print used", out["checks"]["lint"]["summary"])
        self.assertEqual(len(out["lint"]["problems"]), 1, out["lint"])
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "the module, as it is at the client")
        git(repo, "checkout", "-q", "-b", "run/x")
        write(os.path.join(repo, "x_mod", "old.py"), "A = 1\n\n\n" + old)            # the same problem, three lines lower
        out = json.loads(self.ask().stdout)
        self.assertTrue(out["checks"]["lint"]["ok"], out)
        self.assertIn("1 older problem(s)", out["checks"]["lint"]["summary"])
        write(os.path.join(repo, "x_mod", "new.py"), old)
        out = json.loads(self.ask().stdout)
        self.assertEqual(out["lint"]["problems"], ["new.py line 2: Print used. Use `logger` instead (print-used)"])

    def test_conventions_count_what_the_change_touches(self):
        """Compared with the same copy of the base branch; the findings come back in full."""
        repo, old = self.path("repo"), "def f(env):\n    env.cr.rollback()\n"
        write(os.path.join(repo, "x_mod", "old.py"), old)
        out = json.loads(self.ask().stdout)
        self.assertEqual([n for n, c in out["checks"].items() if not c["ok"]], ["conventions"])
        self.assertEqual([(i["file"], i["line"], i["rule"]) for i in out["conventions"]], [("old.py", 2, "P02")])
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "the module, as it is at the client")
        git(repo, "checkout", "-q", "-b", "run/x")
        write(os.path.join(repo, "x_mod", "old.py"), "A = 1\n\n\n" + old)
        out = json.loads(self.ask().stdout)
        self.assertTrue(out["ok"], out)
        write(os.path.join(repo, "x_mod", "old.py"), old.replace("rollback()", "rollback()  # needed"))
        out = json.loads(self.ask().stdout)
        self.assertIn("old.py:2 never rollback() yourself", out["checks"]["conventions"]["summary"])

    def test_old_files_are_read_from_git_itself(self):
        """Any name and content, no link, and no program that a setting of the repository names."""
        repo = self.path("repo")
        with open(os.path.join(repo, "x_mod", "sp ace \u00e9.bin"), "wb") as f:
            f.write(b"\x00\n\xff" * 100)
        write(os.path.join(repo, "x_mod", "empty.txt"), "")
        write(os.path.join(repo, "x_mod", ".gitattributes"), "* filter=bad diff=bad\n")
        os.symlink("__init__.py", os.path.join(repo, "x_mod", "link.py"))
        write(os.path.join(repo, "x_other", "a.py"), "a = 1\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "x")
        git(repo, "config", "filter.bad.smudge", f"touch {self.path('ran')}")
        git(repo, "config", "diff.bad.textconv", f"touch {self.path('ran')}")
        got = dict(check.base_files(repo, "x_mod", "main"))
        self.assertEqual(sorted(got), sorted(f"x_mod/{n}" for n in (
            ".gitattributes", "__init__.py", "__manifest__.py", "empty.txt", "sp ace \u00e9.bin", "tests/__init__.py",
            "tests/test_x.py")))
        self.assertEqual(got["x_mod/sp ace \u00e9.bin"], b"\x00\n\xff" * 100)
        self.assertEqual(got["x_mod/empty.txt"], b"")
        self.assertFalse(os.path.exists(self.path("ran")))
        for module, base in (("x_mod", "nowhere"), ("x_new", "main"), ("x_mod", "")):
            self.assertEqual(check.base_files(repo, module, base), [])

    def test_no_scanner_is_no_pass(self):
        with mock.patch.dict(os.environ, {"SECRET_SCANNER": "/nowhere"}):
            out = json.loads(self.ask().stdout)
        self.assertFalse(out["checks"]["secrets"]["ok"])
        self.assertIn("could not run", out["checks"]["secrets"]["summary"])

    def test_sandbox_answer_is_only_data(self):
        """A sandbox answer without a check, or with something that is not a plain True, never passes."""
        answers = [{"checks": {}}, {"checks": {"manifest": {"ok": "yes", "summary": 5}, "lint": 1}}, {"checks": []}, {}]
        for answer in answers:
            with self.subTest(answer), mock.patch.object(check_server, "run_check", return_value={
                    "code": 0, "stdout": json.dumps(answer), "stderr": "", "log": None}):
                p = self.ask()
                self.assertNotEqual(p.returncode, 0)
                if p.stdout.strip():
                    out = json.loads(p.stdout)
                    self.assertFalse(out["ok"])
                    self.assertFalse([n for n, c in out["checks"].items() if n not in check.GIT_CHECKS and c["ok"]])

    def test_proof_is_judged_here(self):
        """The sandbox only says what each test did. A wrong or strange answer proves nothing."""
        commit = git(self.path("repo"), "rev-parse", "HEAD")
        fine = {"started": ["TestX.test_ac1_x"], "skipped": [], "errors": {"TestX.test_ac1_x": ["AssertionError: no"]}, "classes": {}, "unknown_names": []}

        def ask(answer, *extra, before=commit):
            sent = {}

            def run(archive, gone=None):
                with tarfile.open(fileobj=archive, mode="r|gz") as tar:
                    sent.update({m.name: tar.extractfile(m).read() for m in tar if m.isfile()})
                return {"code": 0, "stdout": json.dumps(answer), "stderr": "", "log": None}
            with mock.patch.object(check_server, "run_check", side_effect=run):
                p = self.ask("--before", before, *extra)
            return p, sent
        write(self.path("repo", "x_mod", "tests", "test_x.py"),
              "class TestX(C):\n    def test_ac1_x(self):\n        self.assertTrue(0)\n")
        write(self.path("repo", "x_mod", "models.py"), "NEW = 1\n")
        p, sent = ask({"before_code": fine})
        self.assertTrue(json.loads(p.stdout)["checks"]["test_first"]["ok"], p.stdout)
        self.assertNotIn("tests_index", p.stdout, "facts for the runner only")
        self.assertIs(json.loads(sent["request.json"])["before_code"], True)
        self.assertNotIn("repo/x_mod/models.py", sent, "the change itself is not sent")
        self.assertIn("tests_index", ask({"before_code": fine}, "--facts")[0].stdout)
        self.assertIn("CR-1: no new or changed test names CR-1", ask({"before_code": fine}, "--criteria", "CR-1")[0].stdout)
        self.assertIn("Git does not know the commit", ask({"before_code": fine}, before="0" * 40)[0].stdout)
        for name, answer in {"a problem": {"problem": "broken"}, "a name nobody knows": {**fine, "unknown_names": [["tests/test_x.py", "q"]]},
                             "nothing": None, "a list": [], "only claims": {"ok": True}, "wrong types": {**fine, "errors": 5},
                             "error is no list": {**fine, "errors": {"TestX.test_ac1_x": "AssertionError"}}}.items():
            with self.subTest(name):
                p, _ = ask({"before_code": answer, "checks": {"test_first": {"ok": True, "summary": "trust me"}}})
                self.assertFalse(json.loads(p.stdout)["checks"]["test_first"]["ok"], p.stdout)

    def test_refusals(self):
        def post(path, data, headers=None):
            try:
                with urllib.request.urlopen(urllib.request.Request(self.url + path, data=data, headers=headers or {}), timeout=20) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code
        self.assertEqual(post("/check", b"junk"), 400)
        self.assertEqual(post("/check", b""), 400)
        self.assertEqual(post("/other", b"x"), 404)
        with mock.patch.object(check_server, "MAX_UPLOAD_BYTES", 10):
            self.assertEqual(post("/check", b"x" * 100), 413)
        self.assertEqual(self.ask(url="http://127.0.0.1:9").returncode, 2)


class GitGuard(Folder):
    """The agent's git: it reads the repository, and nothing else."""

    def setUp(self):
        super().setUp()
        self.repo = self.path("repo")
        write(os.path.join(self.repo, "a.txt"), "one\n")
        git(self.dir, "init", "-q", "-b", "main", self.repo)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "start")
        write(os.path.join(self.repo, "a.txt"), "two\n")
        self.secret = write(self.path("secret.txt"), "SECRET\n")

    def guard(self, *args):
        return subprocess.run([sys.executable, "-IS", GIT_GUARD, *args], cwd=self.dir, capture_output=True, text=True)

    def test_refused(self):
        target = self.path("written")
        for args in (["log", f"--output={target}", "--format=%H"], ["log", "--output", target], ["log", f"--outp={target}"],
                     ["show", f"--output={target}"], ["diff", f"--output={target}"], ["diff", "--no-index", "a.txt", self.secret],
                     ["diff", "/dev/null", self.secret], ["diff", "--", "/dev/null", self.secret], ["diff", "a.txt", "../secret.txt"],
                     ["diff", self.repo + "/../secret.txt", "a.txt"], ["log", "--stdin"], ["blame", "--contents", self.secret, "a.txt"],
                     ["status", f"--pathspec-from-file={self.secret}"]):
            with self.subTest(args):
                p = self.guard("-C", "repo", *args)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("refused by the code-automation runner", p.stderr)
                self.assertNotIn("SECRET", p.stdout + p.stderr)
                self.assertFalse(os.path.exists(target))

    def test_allowed(self):
        for args, expected in ((["status", "--short"], " M a.txt"), (["diff"], "+two"), (["diff", "HEAD", "--", "a.txt"], "+two"),
                               (["diff", "main..HEAD"], ""), (["diff", "--text", "--stat"], "a.txt"),
                               (["diff", self.repo + "/a.txt"], "+two"), (["log", "--oneline"], "start"),
                               (["log", "--format=%s", "-n", "1"], "start"), (["show", "--stat", "HEAD"], "a.txt"),
                               (["show", "HEAD:a.txt"], "one")):
            for where in ("repo", self.repo):
                with self.subTest(args=args, where=where):
                    p = self.guard("-C", where, *args)
                    self.assertEqual(p.returncode, 0, p.stderr)
                    self.assertIn(expected, p.stdout)

    def test_is_the_git_of_the_image(self):
        if not os.path.exists("/usr/local/bin/git"):
            self.skipTest("not in the runner image")
        self.assertEqual(shutil.which("git", path="/usr/local/bin:/usr/bin:/bin"), "/usr/local/bin/git")
        p = subprocess.run(["bash", "-lc", f"cd {self.dir} && git -C repo log --out'put'={self.path('w')}"], capture_output=True, text=True)
        self.assertIn("refused", p.stderr)
        self.assertFalse(os.access("/usr/local/bin/git", os.W_OK), "the agent cannot change it")


class GitSettings(Folder):
    """A program named in a clone's Git settings never runs when the runner uses the clone."""

    def test_planted_settings_are_replaced(self):
        repo, ran = self.path("repo"), self.path("ran")
        write(os.path.join(repo, "a.txt"), "one\n")
        git(self.dir, "init", "-q", "-b", "main", repo)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "start")
        program = write(self.path("program.sh"), f"#!/bin/sh\ntouch {ran}\n", 0o755)
        git(repo, "config", "core.fsmonitor", program)
        git(repo, "status")
        self.assertTrue(os.path.exists(ran), "without the protection, git starts the program")
        os.remove(ran)
        write(self.path("other", "config"), f"[core]\n\tfsmonitor = {program}\n")
        for name, text in (("config.worktree", f"[core]\n\tfsmonitor = {program}\n"), ("commondir", self.path("other"))):
            write(os.path.join(repo, ".git", name), text)
        stages.clean_git_settings(repo, "https://github.com/a/b.git")
        self.assertEqual(git(repo, "status", "--porcelain"), "")
        self.assertFalse(os.path.exists(ran))
        self.assertEqual(git(repo, "remote", "get-url", "origin"), "https://github.com/a/b.git")
        self.assertNotIn("fsmonitor", git(repo, "config", "--list"))

    def test_settings_file_that_is_a_link(self):
        repo, outside = self.path("repo"), write(self.path("outside"), "keep\n")
        git(self.dir, "init", "-q", repo)
        os.remove(os.path.join(repo, ".git", "config"))
        os.symlink(outside, os.path.join(repo, ".git", "config"))
        stages.clean_git_settings(repo, "https://github.com/a/b.git")
        with open(outside) as f:
            self.assertEqual(f.read(), "keep\n")
        self.assertFalse(os.path.islink(os.path.join(repo, ".git", "config")))


class Emptying(Folder):
    def test_whatever_the_permissions(self):
        write(self.path("a", "b", "c"), "x")
        os.symlink("/etc", self.path("a", "etc"))
        os.chmod(self.path("a", "b"), 0)
        os.chmod(self.path("a"), stat.S_IRUSR)
        self.assertEqual(check_server.empty(self.dir), [])
        self.assertTrue(os.path.exists("/etc/passwd"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
