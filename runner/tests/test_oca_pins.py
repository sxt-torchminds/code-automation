"""
Unit tests for the fixed commits of a client's OCA repositories (refs_sync.py, and the runner's /refs and /clients/check):
local git repositories stand in for GitHub, in a temporary folder. No Odoo, no internet.

    docker cp runner/tests/test_oca_pins.py code-automation-runner-1:/tmp/test_oca_pins.py
    docker exec -e RUNNER_DIR=/runner code-automation-runner-1 python3 /tmp/test_oca_pins.py

It never looks at the runner's own /work or /refs: both are set to the temporary folder before the runner's code loads.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="oca-pins-")
WORK, REFS, REMOTES = (os.path.join(TMP, x) for x in ("work", "refs", "remotes"))
os.environ.setdefault("CONTRACT_DIR", next(p for p in (os.path.join(RUNNER, "contract"), os.path.join(os.path.dirname(RUNNER), "contract"))
                                              if os.path.isdir(p)))
os.environ.update(WORK_DIR=WORK, JOBS_DIR=os.path.join(WORK, "jobs"), REFS_DIR=REFS, OCA_REFERENCE_REPOS="", REFS_SYNC_URL="",
                  REFS_PRUNE_WAIT="1", OCA_GIT_URL="file://" + REMOTES + "/{repo}.git", ODOO_ENTERPRISE_TOKEN_FILE=TMP + "/none")
sys.path.insert(0, RUNNER)
import app  # noqa: E402
import refs_sync as rs  # noqa: E402

LIB = os.path.join(REFS, "oca-20.0")
ZERO = "0" * 40


def sh(*argv, cwd=None):
    p = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *argv], cwd=cwd, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def commit(repo, modules, branch="20.0", push=True):
    """The next commit of a repository: exactly these modules. push=False: the bare repository has the commit, but no
    branch (as GitHub has the commits of forks)."""
    bare, seed = os.path.join(REMOTES, repo + ".git"), os.path.join(TMP, "seed", repo, branch)
    if not os.path.isdir(bare):
        sh("init", "-q", "--bare", "-b", branch, bare)
    if not os.path.isdir(seed):
        sh("init", "-q", "-b", branch, seed)
    for name in os.listdir(seed):
        if name != ".git":
            shutil.rmtree(os.path.join(seed, name))
    for name, version in modules.items():
        os.makedirs(os.path.join(seed, name))
        with open(os.path.join(seed, name, "__manifest__.py"), "w") as f:
            f.write(repr({"name": name, "version": version, "license": "AGPL-3", "depends": ["base"]}))
    sh("add", "-A", cwd=seed)
    sh("commit", "-q", "--allow-empty", "-m", "x", cwd=seed)
    sh("push", "-q", bare, f"HEAD:refs/heads/{branch}" if push else "HEAD:refs/hidden/fork", cwd=seed)
    head = sh("rev-parse", "HEAD", cwd=seed)
    if not push:
        sh("reset", "-q", "--hard", "HEAD~1", cwd=seed)
    return head


def modules(repo, sha, lib=LIB):
    path = os.path.join(lib, "pinned", repo, sha)
    return sorted(os.listdir(path)) if os.path.isdir(path) else None


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


class Entries(unittest.TestCase):
    A, B = "a" * 40, "b" * 40

    def test_names_and_commits(self):
        self.assertEqual(rs.entries(f"OCA/web@{self.A}, https://github.com/OCA/server-tools.git web"),
                         [("web", self.A), ("server-tools", ""), ("web", "")])
        self.assertEqual(rs.entries([f"web@{self.A.upper()}", f"web@{self.B}"]), [("web", self.A), ("web", self.B)], "two clients")
        self.assertEqual(rs.repo_list(f"web@{self.A}, web@{self.B}, sale-workflow"), ["web", "sale-workflow"])
        self.assertEqual(rs.entries(""), [])

    def test_wrong_ones_are_refused_with_the_reason(self):
        for text, reason in (("web@9c28e78", "web: 9c28e78 is not a full commit"), ("web@", "web: nothing is not a full commit"),
                             ("web@main", "is not a full commit"), ("../etc", "not an OCA repository name"),
                             ("@" + self.A, "not an OCA repository name"), ("pinned", "not an OCA repository name")):
            with self.assertRaises(ValueError, msg=text) as e:
                rs.entries(text)
            self.assertIn(reason, str(e.exception))

    def test_one_client_has_one_commit_per_repository(self):
        self.assertEqual(rs.client_entries(f"web, web@{self.A}"), {"web": self.A})
        with self.assertRaises(ValueError):
            rs.client_entries(f"web@{self.B}, web@{self.A}")


class Library(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(REFS, ignore_errors=True)
        shutil.rmtree(REMOTES, ignore_errors=True)
        shutil.rmtree(os.path.join(TMP, "seed"), ignore_errors=True)
        self.old = commit("partner-contact", {"partner_a": "20.0.1.0.0"})
        self.mid = commit("partner-contact", {"partner_a": "20.0.1.1.0", "partner_b": "20.0.1.0.0"})
        self.new = commit("partner-contact", {"partner_b": "20.0.2.0.0"})

    def pin(self, *commits, repo="partner-contact", **kw):
        return rs.sync([], pins=[f"{repo}@{c}" for c in commits], **kw)

    def test_a_copy_per_commit_and_no_sync_moves_it(self):
        r = self.pin(self.old, self.mid)
        self.assertEqual(sorted(r["pinned"]), sorted(f"partner-contact@{c}" for c in (self.old, self.mid)))
        self.assertEqual(r["pin_problems"], {})
        self.assertEqual(modules("partner-contact", self.old), ["partner_a"])
        self.assertEqual(modules("partner-contact", self.mid), ["partner_a", "partner_b"], "complete, and without Git data")
        entry = rs.read_pin(LIB, "partner-contact", self.old)
        self.assertEqual((entry["commit"], list(entry["modules"])), (self.old, ["partner_a"]), "the module list of that commit")
        before = os.stat(rs.pin_path(LIB, "partner-contact", self.old)).st_mtime_ns
        rs.sync(["partner-contact"])
        latest = commit("partner-contact", {"partner_c": "20.0.1.0.0"})
        r = rs.sync(["partner-contact"], all_present=True, prune=True, pins=[f"partner-contact@{self.old}"])          # the weekly sync
        self.assertEqual(rs.read_manifest(LIB)["repos"]["partner-contact"]["commit"], latest, "the moving copy moved")
        self.assertFalse(r["pinned"][f"partner-contact@{self.old}"]["new"])
        self.assertEqual(modules("partner-contact", self.old), ["partner_a"])
        self.assertEqual(os.stat(rs.pin_path(LIB, "partner-contact", self.old)).st_mtime_ns, before)

    def test_a_commit_the_library_already_has_needs_no_github(self):
        rs.sync(["partner-contact"])
        with mock.patch.object(rs, "OCA_GIT_URL", "file:///nowhere/{repo}.git"):
            r = self.pin(self.new)
            self.assertEqual(r["pin_problems"], {})
            self.assertEqual(modules("partner-contact", self.new), ["partner_b"])
            r = self.pin(self.old)
        self.assertIn(f"partner-contact@{self.old}", r["pin_problems"], "another commit is never taken instead")
        self.assertIsNone(modules("partner-contact", self.old))

    def test_wrong_commits_leave_nothing_behind(self):
        other = commit("partner-contact", {"partner_a": "16.0.1.0.0"}, branch="16.0")
        fork = commit("partner-contact", {"evil": "20.0.1.0.0"}, push=False)
        for sha in (ZERO, other, fork):
            r = self.pin(sha)
            self.assertIn(f"has no commit {sha} on its 20.0 branch", r["pin_problems"].get(f"partner-contact@{sha}", ""))
            self.assertIsNone(modules("partner-contact", sha))
        self.assertEqual([x for x in os.listdir(os.path.join(LIB, "pinned")) if x.startswith(".")] if
                         os.path.isdir(os.path.join(LIB, "pinned")) else [], [], "no half-made copy")
        self.assertEqual(self.pin(other, series="16.0")["pin_problems"], {}, "that commit is right for 16.0")

    def test_a_commit_github_no_longer_serves(self):
        real = rs.git

        def gone(args, **kw):
            if args[0] == "fetch" and "--depth" in args:
                return 128, "fatal: remote error: upload-pack: not our ref " + args[-1]
            return real(args, **kw)
        rs.sync(["partner-contact"])
        with mock.patch.object(rs, "git", gone):
            r = self.pin(self.old)
        self.assertIn("GitHub does not serve it any more", r["pin_problems"][f"partner-contact@{self.old}"])
        self.assertIsNone(modules("partner-contact", self.old))

    def test_the_cleanup_keeps_what_is_used_and_waits_for_checks(self):
        self.pin(self.old, self.mid, self.new)
        with rs.file_lock(os.path.join(LIB, ".lock"), exclusive=False):             # a Gate 2 check reads the library
            r = rs.prune_pins([("partner-contact", self.old)])
            self.assertEqual((r["removed"], r["busy"]), ([], True))
            self.assertEqual(len(rs.list_pins(LIB)), 3)
        r = rs.prune_pins([("partner-contact", self.old), ("partner-contact", self.new)])
        self.assertEqual((r["removed"], r["kept"]), ([f"partner-contact@{self.mid}"], 2))
        self.assertIsNone(modules("partner-contact", self.mid))
        self.assertEqual(modules("partner-contact", self.old), ["partner_a"])
        self.assertEqual(sorted(os.listdir(os.path.join(LIB, "pinned", "partner-contact"))),
                         sorted(x for c in (self.old, self.new) for x in (c, c + ".json")))
        self.assertEqual(self.pin(self.mid)["pin_problems"], {}, "needed again after all: fetched again")

    def test_two_at_once_make_one_copy(self):
        out = []
        ts = [threading.Thread(target=lambda: out.append(self.pin(self.old))) for _ in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sum(r["pinned"][f"partner-contact@{self.old}"]["new"] for r in out), 1)
        self.assertEqual([r["pin_problems"] for r in out], [{}] * 4)


class Service(unittest.TestCase):
    """The runner's endpoints, with the real oca-sync service behind them."""

    @classmethod
    def setUpClass(cls):
        for path in (REFS, REMOTES, os.path.join(TMP, "seed"), WORK):
            shutil.rmtree(path, ignore_errors=True)
        cls.old = commit("partner-contact", {"partner_a": "20.0.1.0.0"})
        cls.new = commit("partner-contact", {"partner_b": "20.0.2.0.0"})
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), rs.Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        app.REFS_SYNC_URL = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_check(self):
        code, a = app.refs_check({"repos": [f"partner-contact@{self.old}"]})
        self.assertEqual((code, a["ok"], a["repos"][0]["commit"], a["repos"][0]["latest"]), (200, True, self.old, self.new))
        code, a = app.refs_check({"repos": "partner-contact"})
        self.assertEqual((a["ok"], a["repos"][0]["commit"]), (True, self.new), "without a commit: the current one")
        code, a = app.refs_check({"repos": [f"partner-contact@{ZERO}"]})
        self.assertFalse(a["ok"])
        self.assertIn("has no commit", a["problems"][0])
        code, a = app.refs_check({"repos": ["partner-contact@9c28e78"]})
        self.assertEqual(code, 400)
        self.assertIn("is not a full commit", a["details"][0])
        self.assertEqual(app.refs_check({"repos": [f"partner-contact@{self.old}", f"partner-contact@{self.new}"]})[0], 400)
        self.assertFalse(os.path.isdir(os.path.join(LIB, "pinned", "partner-contact", self.old)), "a check saves nothing")

    def test_check_client(self):
        body = {"code_repo": "https://github.com/a/b.git", "memory_repo": "https://github.com/a/c.git", "simulate": "ok"}
        code, a = app.check_client({**body, "oca_repos": f"web@{self.old}, server-ux"})
        self.assertEqual((code, a["ok"], a["oca_repos"][0]["commit"], len(a["oca_repos"][1]["commit"])), (200, True, self.old, 40))
        code, a = app.check_client({**body, "oca_repos": f"web@{ZERO}"})
        self.assertFalse(a["ok"])
        self.assertIn("has no commit", " ".join(a["problems"]))
        self.assertEqual(app.check_client({**body, "oca_repos": "web@123"})[0], 400)

    def test_sync_status_and_cleanup(self):
        both = [f"partner-contact@{self.old}", f"partner-contact@{self.new}"]
        code, a = app.refs_sync_request({"repos": both})
        self.assertEqual((code, sorted(a["pinned"]), sorted(a["synced"])), (200, sorted(both), ["partner-contact"]))
        self.assertNotIn("pruned", a, "only the weekly sync cleans up")
        code, a = app.refs_status({"repos": [*both, f"partner-contact@{ZERO}", "web"]})
        self.assertEqual(a["requested_missing"], [f"partner-contact@{ZERO}", "web"])
        self.assertEqual(sorted(a["pinned"]["partner-contact"]), sorted([self.old, self.new]))
        # a run that is fixed at the old commit: its workspace alone keeps the copy
        ws = os.path.join(WORK, "R-20261225-00001")
        os.makedirs(ws)
        with open(os.path.join(ws, "run.json"), "w") as f:
            json.dump({"module": "x", "oca_pins": {"partner-contact": self.old}}, f)
        os.makedirs(os.path.join(WORK, "R-20261225-00002"))              # a workspace without run.json, and one with a broken one
        os.makedirs(os.path.join(WORK, "R-20261225-00003"))
        with open(os.path.join(WORK, "R-20261225-00003", "run.json"), "w") as f:
            f.write("{")
        code, a = app.refs_sync_request({"repos": ["partner-contact"], "all": True, "prune": True})
        self.assertEqual(a["pruned"]["removed"], [f"partner-contact@{self.new}"])
        shutil.rmtree(ws)
        code, a = app.refs_sync_request({"repos": [both[1]], "all": True, "prune": True})
        self.assertEqual(a["pruned"]["removed"], [f"partner-contact@{self.old}"])
        self.assertEqual(rs.list_pins(LIB), [("partner-contact", self.new)], "a client's own commit was fetched and kept")

    def test_a_cleanup_without_a_list_removes_nothing(self):
        req = urllib.request.Request(app.REFS_SYNC_URL + "/prune", data=b"{}", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(e.exception.code, 400)

    def test_simulated_sync(self):
        code, a = app.refs_sync_request({"repos": [f"web@{self.old}", f"web@{ZERO}", "x-unported"], "simulate": True, "prune": True})
        self.assertEqual((sorted(a["pinned"]), sorted(a["pin_problems"]), sorted(a["problems"])),
                         ([f"web@{self.old}"], [f"web@{ZERO}"], ["x-unported"]))

    def test_the_contract(self):
        profile = {"code_repo": "https://github.com/a/b.git", "memory_repo": "https://github.com/a/c.git", "system": "odoo",
                   "version": "20.0", "edition": "community"}
        schema = app.REQUEST_SCHEMA["properties"]["client_profile"]
        for repos, ok in ((["web"], True), ([f"web@{self.old}"], True), (["web@9c28e78"], False), (["web@"], False), ([], True)):
            self.assertEqual(not app.schema_errors({**profile, "oca_repos": repos}, schema), ok, repos)


if __name__ == "__main__":
    unittest.main(verbosity=2)
