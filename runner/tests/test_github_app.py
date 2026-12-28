"""
Unit tests for the runner's GitHub App code, against a pretend GitHub served on 127.0.0.1.

    docker cp runner/tests/test_github_app.py code-automation-runner-1:/tmp/test_github_app.py
    docker exec -e RUNNER_DIR=/runner code-automation-runner-1 python3 /tmp/test_github_app.py

It runs inside the runner: the runner's code needs Linux.

The pretend GitHub checks what the real one checks: the app's JSON Web Token must be RS256-signed with the
app's key and carry the app id, an installation token must be asked for with the repositories and permissions it
is limited to, and a token works only on the repositories it was granted for. A test key pair is made for each
run; no real GitHub, key or secret is used. Needs the Python package "cryptography" (the runner image has it).
"""
import base64
import hashlib
import hmac
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(HERE)
# the image keeps the contract inside the runner's folder, the repository next to it
CONTRACT = next(p for p in (os.path.join(RUNNER, "contract"), os.path.join(os.path.dirname(RUNNER), "contract"))
                if os.path.isdir(p))
APP_ID = 424242
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeGitHub:
    """The parts of GitHub's REST API the runner uses, with GitHub's rules for tokens."""

    def __init__(self):
        self.installed = {"acme-co/acme-addons": 11, "our-co/memory-acme": 22}
        self.granted = {11: {"contents": "write", "pull_requests": "write", "metadata": "read"},
                        22: {"contents": "write", "metadata": "read"}}
        self.branches = {"acme-co/acme-addons": {"main", "develop"}, "our-co/memory-acme": {"main"}}
        self.archived = set()
        self.files = {}                   # (repo, path) -> text, or the HTTP status GitHub answers
        # pull requests: number -> (head branch, state, merged, merged_by); reviews of pull request 5
        self.pulls = {5: ("run/R-20261220-7", "open", False, None), 6: ("run/R-20261220-8", "closed", True, "dev-d"),
                      7: ("run/R-20261220-9", "closed", False, None), 8: ("feature/x", "open", False, None)}
        self.reviews = [{"id": 70, "state": "CHANGES_REQUESTED", "submitted_at": "2026-12-01T09:00:00Z", "body": "old",
                         "user": {"login": "dev-c"}},
                        {"id": 77, "state": "CHANGES_REQUESTED", "submitted_at": "2026-12-20T10:00:00Z",
                         "body": "Please fix the currency.", "user": {"login": "dev-c"}},
                        {"id": 78, "state": "COMMENTED", "submitted_at": "2026-12-20T11:00:00Z", "body": "nit",
                         "user": {"login": "dev-e"}}]
        # the commit each pull request ends on, the branch it goes into, and the reviews of pull request 6 (merged)
        self.heads = {6: "a" * 40}
        self.bases = {}
        self.merged_reviews = []
        self.tokens = {}                  # token -> (installation id, repo names)
        self.token_requests = []
        self.jwt_seen = []
        self.trouble = []                 # what goes wrong with the next calls: "drop" (no answer) or an HTTP status
        self.calls = []                   # every call that arrived: (method, path)

    def check_jwt(self, auth):
        head, body, sig = auth.split(".")
        pad = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
        KEY.public_key().verify(pad(sig), f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
        h, claims = json.loads(pad(head)), json.loads(pad(body))
        assert h == {"alg": "RS256", "typ": "JWT"}, h
        assert claims["iss"] == str(APP_ID), claims
        assert claims["exp"] - claims["iat"] <= 600 and claims["iat"] <= time.time() <= claims["exp"], claims
        self.jwt_seen.append(claims)

    def handle(self, method, path, auth, body):
        parts = path.split("?")[0].strip("/").split("/")
        if parts[0] == "app" or parts[-1] == "installation":
            try:
                self.check_jwt(auth)
            except (InvalidSignature, AssertionError, ValueError) as e:
                return 401, {"message": f"A JSON web token could not be decoded ({e})"}
        if parts == ["app"]:
            return 200, {"slug": "our-code-app", "owner": {"login": "our-co"}}
        if parts == ["app", "installations"]:
            return 200, [{"id": 22, "account": {"login": "our-co"}}, {"id": 11, "account": {"login": "acme-co"}}]
        if parts[0] == "repos" and parts[-1] == "installation":
            repo = f"{parts[1]}/{parts[2]}"
            return (200, {"id": self.installed[repo]}) if repo in self.installed else (404, {"message": "Not Found"})
        if parts[:2] == ["app", "installations"] and parts[-1] == "access_tokens" and method == "POST":
            inst = int(parts[2])
            self.token_requests.append((inst, body))
            owned = {r.split("/")[1] for r, i in self.installed.items() if i == inst}
            if not set(body["repositories"]) <= owned:
                return 422, {"message": "There is at least one repository that does not exist or is not accessible"}
            rank = {"read": 1, "write": 2}
            for k, v in body["permissions"].items():
                if rank.get(self.granted[inst].get(k), 0) < rank[v]:
                    return 422, {"message": f"The permissions requested are not granted to this installation: {k}"}
            token = f"ghs_test{len(self.tokens)}"
            self.tokens[token] = (inst, set(body["repositories"]))
            return 201, {"token": token, "permissions": body["permissions"],
                         "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        if parts[0] == "repos":
            repo = f"{parts[1]}/{parts[2]}"
            inst, names = self.tokens.get(auth, (None, set()))
            if parts[2] not in names or self.installed.get(repo) != inst:
                return 404, {"message": "Not Found"}
            if len(parts) == 3:
                return 200, {"full_name": repo, "private": True, "default_branch": "main", "archived": repo in self.archived}
            if parts[3] == "contents":
                text = self.files.get((repo, "/".join(parts[4:])), 404)
                if isinstance(text, int):
                    return text, {"message": "Not Found"}
                if text is None:                                     # over 1 MB: GitHub sends no text
                    return 200, {"type": "file", "encoding": "none", "content": ""}
                return 200, {"type": "file", "encoding": "base64", "content": base64.encodebytes(text.encode()).decode()}
            if parts[3] == "branches":
                return (200, {"name": parts[4]}) if parts[4] in self.branches[repo] else (404, {"message": "Branch not found"})
            if parts[3] == "pulls" and len(parts) == 5 and int(parts[4]) in self.pulls:
                ref, state, merged, by = self.pulls[int(parts[4])]
                return 200, {"number": int(parts[4]), "head": {"ref": ref, "sha": self.heads.get(int(parts[4]), "b" * 40)},
                             "base": {"ref": self.bases.get(int(parts[4]), "main")}, "state": state, "merged": merged,
                             "merged_by": {"login": by} if by else None, "merged_at": "2026-12-20T12:00:00Z" if merged else None,
                             "closed_at": "2026-12-20T12:00:00Z" if state == "closed" else None}
            if parts[3] == "pulls" and parts[5:] == ["reviews"] and parts[4] in ("5", "6"):
                reviews, query = self.reviews if parts[4] == "5" else self.merged_reviews, urllib.parse.parse_qs(path.split("?")[1])
                size, page = int(query["per_page"][0]), int(query.get("page", ["1"])[0])
                return 200, reviews[size * (page - 1):size * page]
            if parts[3] == "pulls" and parts[5:] == ["reviews", "77", "comments"]:
                return 200, [{"path": "x_sale/models/sale_order.py", "line": 12, "body": "Use the company currency.",
                              "user": {"login": "dev-c"}},
                             {"path": "x_sale/tests/test_limit.py", "line": None, "original_line": 3,
                              "body": "Missing test for no limit.", "user": {"login": "dev-c"}}]
        return 404, {"message": "Not Found"}


FAKE = FakeGitHub()


class Handler(BaseHTTPRequestHandler):
    def _go(self, method):
        auth = self.headers.get("Authorization", "").removeprefix("Bearer ")
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        assert self.headers.get("X-GitHub-Api-Version") == "2022-11-28"
        FAKE.calls.append((method, self.path))
        trouble = FAKE.trouble.pop(0) if FAKE.trouble else None
        if trouble == "drop":
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        status, data = (trouble, {"message": "Server trouble"}) if trouble else FAKE.handle(method, self.path, auth, body)
        raw = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._go("GET")

    def do_POST(self):
        self._go("POST")

    def log_message(self, *a):
        pass


SERVER = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=SERVER.serve_forever, daemon=True).start()
APP_DIR = tempfile.mkdtemp(prefix="ca-github-app-")
for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
    os.environ.pop(k, None)
os.environ.update(GITHUB_APP_DIR=APP_DIR, GITHUB_API_URL=f"http://127.0.0.1:{SERVER.server_address[1]}",
                  CONTRACT_DIR=CONTRACT, SECRETS_DIR=APP_DIR, WORK_DIR=os.path.join(APP_DIR, "work"))
sys.path.insert(0, RUNNER)
import app  # noqa: E402
import glossary  # noqa: E402
import stages  # noqa: E402

CODE, MEMORY = "https://github.com/acme-co/acme-addons.git", "https://github.com/our-co/memory-acme.git"


def write(name, text):
    with open(os.path.join(APP_DIR, name), "w", encoding="utf-8") as f:
        f.write(text)


def set_up_app():
    write("app.json", json.dumps({"app_id": APP_ID, "slug": "our-code-app", "owner": "our-co"}))
    write("private-key.pem", KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()).decode())
    write("webhook-secret", "test-webhook-secret")


def remove_app():
    for name in ("app.json", "private-key.pem", "webhook-secret"):
        try:
            os.remove(os.path.join(APP_DIR, name))
        except FileNotFoundError:
            pass


class NotSetUp(unittest.TestCase):
    def setUp(self):
        remove_app()

    def test_check_says_not_set_up(self):
        status, body = app.check_client({"code_repo": CODE, "memory_repo": MEMORY})
        self.assertEqual(status, 503)
        self.assertIn("not set up", body["error"])

    def test_selftest_says_not_set_up(self):
        result = app.check_github()
        self.assertFalse(result["ok"])
        self.assertIn("github_app_setup.py", result["error"])

    def test_webhook_check_says_not_set_up(self):
        status, _ = app.verify_webhook({"signature": "sha256=00", "body_base64": ""})
        self.assertEqual(status, 503)

    def test_simulation_still_works(self):
        status, body = app.check_client({"code_repo": CODE, "memory_repo": MEMORY, "simulate": "ok"})
        self.assertEqual((status, body["ok"], body["simulated"]), (200, True, True))


class WithApp(unittest.TestCase):
    def setUp(self):
        set_up_app()
        app.TOKENS.clear()
        FAKE.token_requests.clear()
        FAKE.archived.clear()
        FAKE.files.clear()

    def test_selftest(self):
        result = app.check_github()
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["app"], result["installed_on"]), ("our-code-app", ["acme-co", "our-co"]))

    def test_client_ok_with_tokens_limited_to_each_repo(self):
        status, body = app.check_client({"code_repo": CODE, "memory_repo": MEMORY, "default_branch": "develop"})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"], body["problems"])
        self.assertEqual(body["code_repo"]["branch_exists"], True)
        self.assertEqual(FAKE.token_requests, [
            (11, {"repositories": ["acme-addons"], "permissions": {"contents": "write", "pull_requests": "write"}}),
            (22, {"repositories": ["memory-acme"], "permissions": {"contents": "write"}})])

    def test_tokens_are_reused_until_near_expiry(self):
        app.check_client({"code_repo": CODE, "memory_repo": MEMORY})
        app.check_client({"code_repo": CODE, "memory_repo": MEMORY})
        self.assertEqual(len(FAKE.token_requests), 2)
        for key in list(app.TOKENS):
            app.TOKENS[key] = (app.TOKENS[key][0], datetime.now(timezone.utc) + timedelta(minutes=4))
        app.check_client({"code_repo": CODE, "memory_repo": MEMORY})
        self.assertEqual(len(FAKE.token_requests), 4)

    def test_app_not_installed(self):
        status, body = app.check_client({"code_repo": CODE, "memory_repo": "https://github.com/our-co/other.git"})
        self.assertEqual((status, body["ok"]), (200, False))
        self.assertIn("not installed on our-co/other", body["problems"][0])

    def test_missing_branch(self):
        _, body = app.check_client({"code_repo": CODE, "memory_repo": MEMORY, "default_branch": "release/1"})
        self.assertFalse(body["ok"])
        self.assertIn("Branch release/1 does not exist in acme-co/acme-addons", body["problems"][0])

    def test_missing_permission(self):
        FAKE.granted[11] = {"contents": "write", "metadata": "read"}
        try:
            _, body = app.check_client({"code_repo": CODE, "memory_repo": MEMORY})
        finally:
            FAKE.granted[11]["pull_requests"] = "write"
        self.assertFalse(body["ok"])
        self.assertIn("pull_requests: write", body["problems"][0])

    def test_archived_repo(self):
        FAKE.archived.add("our-co/memory-acme")
        _, body = app.check_client({"code_repo": CODE, "memory_repo": MEMORY})
        self.assertIn("archived", body["problems"][0])

    def test_the_clients_glossary(self):
        """A client without a glossary, or whose glossary cannot be read, is still a good client."""
        place, own = ("our-co/memory-acme", "client/glossary.md"), "| Voucher | A paid order | `sale.order` | A discount |"
        for text, state, examples in ((404, "missing", []), (glossary.STARTER, "empty", ["Job", "Site"]), (own, "there", []),
                                      (glossary.STARTER + own, "there", ["Job", "Site"])):
            FAKE.files[place] = text
            status, body = app.check_client({"code_repo": CODE, "memory_repo": MEMORY})
            self.assertEqual((status, body["ok"], body["problems"]), (200, True, []))
            self.assertEqual((body["glossary"]["state"], body["glossary"]["examples"]), (state, examples))
            self.assertEqual("starter" in body["glossary"], state in ("missing", "empty"), "the text to fill in, when it is needed")
            self.assertIn("/our-co/memory-acme/" + ("new/main?" if state == "missing" else "edit/main/client/"), body["glossary"]["url"])
        for trouble in (500, 403, None):
            FAKE.files[place] = trouble
            _, body = app.check_client({"code_repo": CODE, "memory_repo": MEMORY})
            self.assertEqual((body["ok"], body["glossary"]["state"]), (True, "unknown"))
            self.assertTrue(body["glossary"]["problem"])
        self.assertEqual({m for m, path in FAKE.calls if "/contents/" in path}, {"GET"}, "nothing is written")
        _, body = app.check_client({"code_repo": CODE, "memory_repo": "https://github.com/our-co/other.git"})
        self.assertNotIn("glossary", body, "the repository itself cannot be reached: that is what is said")

    def test_the_simulated_glossary(self):
        for name, state in (("memory-x", "there"), ("memory-x-no-glossary", "missing"), ("memory-x-starter-glossary", "empty"), ("memory-x-unread-glossary", "unknown")):
            _, body = app.check_client({"code_repo": CODE, "memory_repo": f"https://github.com/our-co/{name}.git", "simulate": "ok"})
            self.assertEqual((body["ok"], body["glossary"]["state"]), (True, state))

    def test_bad_input_is_refused_before_github(self):
        status, body = app.check_client({"code_repo": "https://gitlab.com/a/b.git", "memory_repo": CODE,
                                         "default_branch": "../x"})
        self.assertEqual(status, 400)
        self.assertEqual(len(body["details"]), 2)
        self.assertEqual(FAKE.token_requests, [])
        status, body = app.check_client({"code_repo": CODE, "memory_repo": CODE})
        self.assertIn("different repository", body["details"][0])

    def test_simulated_not_installed(self):
        status, body = app.check_client({"code_repo": CODE, "memory_repo": MEMORY, "simulate": "not_installed"})
        self.assertEqual((status, body["ok"]), (200, False))
        self.assertIn("(simulated)", body["problems"][0])

    def test_github_unreachable(self):
        url = app.GITHUB_API_URL
        app.GITHUB_API_URL = "http://127.0.0.1:9"
        try:
            status, body = app.check_client({"code_repo": CODE, "memory_repo": MEMORY})
        finally:
            app.GITHUB_API_URL = url
        self.assertEqual(status, 502)
        self.assertIn("could not be reached", body["error"])

    def test_wrong_key_is_refused_by_github(self):
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        write("private-key.pem", other.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                     serialization.NoEncryption()).decode())
        result = app.check_github()
        self.assertFalse(result["ok"])
        self.assertIn("HTTP 401", result["error"])

    def test_review_comments(self):
        status, body = app.review_comments({"repo": "acme-co/acme-addons", "pull_number": 5, "review_id": 77})
        self.assertEqual(status, 200, body)
        self.assertEqual([(c["path"], c["line"], c["user"]) for c in body["comments"]],
                         [("x_sale/models/sale_order.py", 12, "dev-c"), ("x_sale/tests/test_limit.py", 3, "dev-c")])
        self.assertEqual(FAKE.token_requests[-1],
                         (11, {"repositories": ["acme-addons"], "permissions": {"pull_requests": "read"}}))

    def test_review_comments_refusals(self):
        status, body = app.review_comments({"repo": "../x", "pull_number": 0, "review_id": "7"})
        self.assertEqual((status, len(body["details"])), (400, 3))
        self.assertEqual(app.review_comments({"repo": "our-co/other", "pull_number": 1, "review_id": 77})[0], 422)
        status, body = app.review_comments({"repo": "acme-co/acme-addons", "pull_number": 5, "review_id": 78})
        self.assertEqual(status, 502)
        self.assertIn("HTTP 404", body["error"])
        status, body = app.review_comments({"repo": "x/y", "pull_number": 1, "review_id": 9, "simulate": True})
        self.assertEqual((status, body["simulated"], len(body["comments"])), (200, True, 2))
        remove_app()
        self.assertEqual(app.review_comments({"repo": "acme-co/acme-addons", "pull_number": 5, "review_id": 77})[0], 503)

    def test_pr_status(self):
        ask = lambda n, branch, since="2026-12-20T08:00:00+00:00", **k: app.pr_status(
            {"repo": "acme-co/acme-addons", "pull_number": n, "branch": branch, "since": since, **k})
        status, body = ask(5, "run/R-20261220-7")
        self.assertEqual((status, body["state"], body["review"]["id"], body["review"]["user"]), (200, "open", 77, "dev-c"))
        self.assertEqual([c["line"] for c in body["review"]["comments"]], [12, 3])
        # a change request from before the gate opened does not count; a later approval cancels one
        self.assertIsNone(ask(5, "run/R-20261220-7", since="2026-12-20T10:30:00Z")[1]["review"])
        FAKE.reviews.append({"id": 79, "state": "APPROVED", "submitted_at": "2026-12-20T11:30:00Z", "body": "",
                             "user": {"login": "dev-c"}})
        self.assertIsNone(ask(5, "run/R-20261220-7")[1]["review"])
        FAKE.reviews.pop()
        merged = ask(6, "run/R-20261220-8")[1]
        self.assertIn("merge_check", merged)
        self.assertEqual({k: v for k, v in merged.items() if k not in ("at", "merge_check")},
                         {"simulated": False, "state": "merged", "by": "dev-d", "review": None})
        self.assertEqual(ask(7, "run/R-20261220-9")[1]["state"], "closed")
        status, body = ask(8, "run/R-20261220-7")
        self.assertEqual(status, 409)
        self.assertIn("feature/x", body["error"])
        self.assertEqual(FAKE.token_requests[-1][1]["permissions"], {"pull_requests": "read"})

    def test_merge_check(self):
        """A merge counts as verified only when a person approved the very commit Gate 2 checked, on the right branch."""
        checked, other = "a" * 40, "c" * 40
        review = lambda state, user="dev-c", commit=checked, **u: {      # noqa: E731
            "state": state, "commit_id": commit, "user": {"login": user, "type": "User", **u}}
        cases = [
            ("approved", [review("APPROVED")], checked, "main", []),
            ("approved, then a remark", [review("APPROVED"), review("COMMENTED")], checked, "main", []),
            ("asked for changes, then approved", [review("CHANGES_REQUESTED"), review("APPROVED")], checked, "main", []),
            ("nobody", [], checked, "main", ["nobody approved it"]),
            ("only a remark", [review("COMMENTED")], checked, "main", ["nobody approved it"]),
            ("only a bot", [review("APPROVED", "helper[bot]", type="Bot")], checked, "main", ["nobody approved it"]),
            ("approval withdrawn", [review("DISMISSED")], checked, "main", ["nobody approved it"]),
            ("an earlier commit", [review("APPROVED", commit=other)], checked, "main", ["dev-c approved an earlier commit"]),
            ("another commit merged", [review("APPROVED")], other, "main", ["is not the commit Gate 2 checked"]),
            ("against a change request", [review("APPROVED"), review("CHANGES_REQUESTED", "dev-e")], checked, "main",
             ["although dev-e had requested changes"]),
            ("another branch", [review("APPROVED")], checked, "develop", ["into main, not into the run's base branch develop"]),
            ("no commit known", [review("APPROVED")], "", "main", ["no record of the commit"]),
            ("many reviews", [review("COMMENTED")] * 150 + [review("APPROVED")], checked, "main", []),
        ]
        self.addCleanup(setattr, FAKE, "merged_reviews", [])
        for name, reviews, commit, base, problems in cases:
            with self.subTest(name):
                FAKE.merged_reviews = reviews
                status, body = app.pr_status({"repo": "acme-co/acme-addons", "pull_number": 6, "branch": "run/R-20261220-8",
                                              "since": "2026-12-20T08:00:00Z", "commit": commit, "base": base})
                self.assertEqual(status, 200, body)
                got = body["merge_check"]
                self.assertEqual((got["ok"], len(got["problems"])), (not problems, len(problems)), got)
                for text, problem in zip(problems, got["problems"]):
                    self.assertIn(text, problem)
        self.assertEqual(FAKE.token_requests[-1][1]["permissions"], {"pull_requests": "read"}, "no new permission is needed")
        for simulate, ok in (("merged", True), ("merged_unverified", False)):
            body = app.pr_status({"repo": "x/y", "pull_number": 1, "branch": "run/R-20261220-8", "base": "main",
                                  "commit": checked, "since": "2026-12-20T08:00:00Z", "simulate": simulate})[1]
            self.assertEqual((body["state"], body["merge_check"]["ok"]), ("merged", ok))

    def test_pr_status_refusals(self):
        status, body = app.pr_status({"repo": "x", "pull_number": -1, "branch": "main", "since": "yesterday", "simulate": "maybe"})
        self.assertEqual((status, len(body["details"])), (400, 5))
        good = {"repo": "acme-co/acme-addons", "pull_number": 5, "branch": "run/R-20261220-7", "since": "2026-12-20T08:00:00Z"}
        self.assertEqual(app.pr_status({**good, "since": "2026-12-20T08:00:00"})[0], 400)       # no time zone
        self.assertEqual(app.pr_status({**good, "commit": "HEAD"})[0], 400)
        self.assertEqual(app.pr_status({**good, "base": "../x"})[0], 400)
        self.assertEqual(app.pr_status({**good, "repo": "our-co/other"})[0], 422)
        self.assertEqual(app.pr_status({**good, "pull_number": 99})[0], 502)
        for state, review in (("open", False), ("merged", False), ("closed", False), ("changes_requested", True)):
            status, body = app.pr_status({**good, "repo": "x/y", "simulate": state})
            self.assertEqual((status, body["simulated"], bool(body["review"])), (200, True, review))
        remove_app()
        self.assertEqual(app.pr_status(good)[0], 503)

    def test_webhook_signature(self):
        raw = json.dumps({"action": "closed"}).encode()
        good = "sha256=" + hmac.new(b"test-webhook-secret", raw, hashlib.sha256).hexdigest()
        b64 = base64.b64encode(raw).decode()
        self.assertEqual(app.verify_webhook({"signature": good, "body_base64": b64}), (200, {"valid": True, "reason": ""}))
        status, body = app.verify_webhook({"signature": good, "body_base64": base64.b64encode(raw + b" ").decode()})
        self.assertEqual((status, body["valid"]), (200, False))
        self.assertEqual(app.verify_webhook({"signature": "", "body_base64": b64})[1]["reason"], "no signature")
        self.assertEqual(app.verify_webhook({"signature": good, "body_base64": "%%%"})[0], 400)


class LostConnections(unittest.TestCase):
    """A stage tries GitHub again after a lost connection or a server error; a refusal is an answer. What n8n waits for
    is asked once, as n8n has its own time limit and retries."""

    def setUp(self):
        set_up_app()
        app.TOKENS.clear()
        FAKE.trouble, FAKE.calls = [], []
        self.waits = []
        real = app.time.sleep                    # Python itself waits with it too, a few milliseconds, for a program to end
        patch = mock.patch.object(app.time, "sleep", lambda s: self.waits.append(s) if s >= 1 else real(s))      # also in stages.py
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(FAKE.trouble.clear)

    def patient(self, repo="acme-co/acme-addons"):
        return app.installation_for(repo, delays=app.GITHUB_RETRY_DELAYS)

    def test_tried_again_until_github_answers(self):
        FAKE.trouble = ["drop", 503, "drop"]
        self.assertEqual(self.patient(), 11)
        self.assertEqual(self.waits, [2, 10, 30])
        self.assertEqual(len(FAKE.calls), 4)

    def test_gives_up_with_a_plain_message(self):
        for trouble, words in (("drop", "could not be reached"), (502, "GitHub answered HTTP 502: Server trouble")):
            with self.subTest(trouble):
                FAKE.trouble, FAKE.calls = [trouble] * 9, []
                with self.assertRaises(app.GitHubError) as e:
                    self.patient()
                self.assertIn(words, str(e.exception))
                self.assertIn("(tried 4 times)", str(e.exception))
                self.assertEqual(len(FAKE.calls), 4)

    def test_a_refusal_is_not_tried_again(self):
        self.assertIsNone(self.patient("our-co/other"))                         # 404: not installed
        FAKE.trouble = [403]
        with self.assertRaises(app.GitHubError):
            self.patient()
        self.assertEqual((len(FAKE.calls), self.waits), (2, []))

    def test_n8n_gets_its_answer_at_once(self):
        FAKE.trouble = ["drop"]
        status, body = app.pr_status({"repo": "acme-co/acme-addons", "pull_number": 6, "branch": "run/R-20261220-8",
                                      "since": "2026-12-20T09:00:00Z"})
        self.assertEqual((status, len(FAKE.calls), self.waits), (502, 1, []))
        self.assertNotIn("tried", body["error"])

    def test_the_stages_are_the_patient_ones(self):
        """The real stage table: remember gets its token and files the lesson although GitHub drops calls on the way."""
        bare = os.path.join(APP_DIR, "remotes", "our-co", "memory-acme.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", bare], check=True)
        self.addCleanup(shutil.rmtree, os.path.join(APP_DIR, "remotes"))
        FAKE.trouble = ["drop", None, "drop"]                                   # the installation, then its token
        job = {"request": {"run_id": "R-20261220-0001", "request_id": "R-20261220-0001-remember-1", "stage": "remember",
                           "client": "acme", "project": "Limits", "client_profile": {"memory_repo": MEMORY},
                           "input": {"entries": [{"id": "M1", "statement": "Keep it short.", "level": "client"}]}}}
        with mock.patch.object(stages, "GIT_BASE_URL", "file://" + os.path.join(APP_DIR, "remotes")):
            result = app.STAGES["remember"][1](job)
        self.assertEqual(result["status"], "done", result)
        self.assertEqual(self.waits, [2, 2])

    def test_a_token_that_ends_during_a_stage(self):
        """The real stage table with the runner's real store of tokens: the token is used again while it is valid, and its end between the
        clone and the push brings a new one, also when the stage began with a token of an earlier stage."""
        bare = os.path.join(APP_DIR, "remotes", "our-co", "memory-acme.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", bare], check=True)
        self.addCleanup(shutil.rmtree, os.path.join(APP_DIR, "remotes"))
        earlier = app.installation_token(22, ["memory-acme"], {"contents": "write"})
        FAKE.token_requests.clear()
        used, real = [], app.subprocess.Popen

        def start(argv, *a, **k):
            if "GH_TOKEN" in (k.get("env") or {}):
                used.append((next(x for x in argv if x in ("clone", "push")), k["env"]["GH_TOKEN"]))
            if "commit" in argv:                                                # an hour later
                for key, (token, _) in list(app.TOKENS.items()):
                    app.TOKENS[key] = (token, datetime.now(timezone.utc) - timedelta(minutes=2))
            return real(argv, *a, **k)
        job = {"request": {"run_id": "R-20261220-0002", "request_id": "R-20261220-0002-remember-1", "stage": "remember",
                           "client": "acme", "project": "Limits", "client_profile": {"memory_repo": MEMORY},
                           "input": {"entries": [{"id": "M1", "statement": "Keep it valid.", "level": "client"}]}}}
        with mock.patch.object(stages, "GIT_BASE_URL", "file://" + os.path.join(APP_DIR, "remotes")), mock.patch.object(app.subprocess, "Popen", start):
            result = app.STAGES["remember"][1](job)
        self.assertEqual(result["status"], "done", result)
        self.assertEqual([what for what, _ in used], ["clone", "push"])
        self.assertEqual(used[0][1], earlier, "still valid, so it is used again")
        self.assertNotEqual(used[1][1], earlier, "the push had the expired token")
        self.assertEqual(len(FAKE.token_requests), 1)

    def test_git_messages(self):
        """What the installed git really says: a lost connection and a server error are worth another try, a refusal is not."""
        answers = {"empty": b"", "503": b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n",
                   "cut": b"HTTP/1.1 200 OK\r\nContent-Type: application/x-git-upload-pack-advertisement\r\n"
                          b"Content-Length: 5000\r\n\r\n001e# service=git-upload-pack\n",
                   "silent": None, "403": b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n",
                   "404": b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n"}
        for name, answer in answers.items():
            with self.subTest(name), socket.create_server(("127.0.0.1", 0)) as server:
                kept = []

                def serve():
                    while True:
                        try:
                            conn, _ = server.accept()
                        except OSError:
                            return
                        conn.recv(65536)
                        if answer is None:
                            kept.append(conn)                                    # never answers
                            continue
                        conn.sendall(answer)
                        conn.close()
                threading.Thread(target=serve, daemon=True).start()
                r = subprocess.run(["git", "-c", "http.lowSpeedLimit=1", "-c", "http.lowSpeedTime=2", "ls-remote",
                                    f"http://127.0.0.1:{server.getsockname()[1]}/x.git"], capture_output=True, text=True,
                                   env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, timeout=30)
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(stages.connection_lost(r.stderr), name not in ("403", "404"), r.stderr)
        for text in ("fatal: unable to access 'https://github.com/a/b.git/': CONNECT tunnel failed, response 503",
                     "fatal: unable to access 'https://github.com/a/b.git/': Could not resolve proxy: egress",
                     "error: RPC failed; curl 56 Recv failure: Connection reset by peer\nfatal: early EOF"):
            self.assertTrue(stages.connection_lost(text), text)
        for text in ("fatal: unable to access 'https://example.com/': CONNECT tunnel failed, response 403",
                     "error: RPC failed; HTTP 403 curl 22 The requested URL returned error: 403\n"
                     "fatal: the remote end hung up unexpectedly",
                     " ! [rejected] main -> main (fetch first)", "fatal: Authentication failed for 'https://github.com/a/b.git/'"):
            self.assertFalse(stages.connection_lost(text), text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
