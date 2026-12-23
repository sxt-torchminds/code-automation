"""
Tests of the secret scan (runner/secret_scan.py) with the real scanner (seconds; no Odoo, no network, no cost).

    docker cp runner/tests/test_secret_scan.py code-automation-runner-1:/tmp/test_secret_scan.py
    docker exec -e RUNNER_DIR=/runner code-automation-runner-1 python3 /tmp/test_secret_scan.py

Every secret here is made up while the test runs, so this file holds none. What the stages do with a finding (nothing
is pushed, texts are cleaned) is in test_stages.py.
"""
import base64
import io
import os
import random
import shutil
import string
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(HERE)
sys.path.insert(0, RUNNER)
import secret_scan as scan  # noqa: E402

GIT = "/usr/bin/git"
RND = random.Random(20261223)
ALNUM = string.ascii_letters + string.digits


def rnd(n, letters=ALNUM):
    return "".join(RND.choice(letters) for _ in range(n))


def github():
    return "ghp_" + rnd(36)


def private_key():
    return "-----BEGIN RSA PRIVATE KEY-----\n" + "\n".join(rnd(64) for _ in range(12)) + "\n-----END RSA PRIVATE KEY-----"


def git(repo, *args):
    return subprocess.run([GIT, "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def where(found):
    return [x["path"] for x in found]


class Rules(unittest.TestCase):
    """What stops a push, what is only mentioned, what is nothing."""

    def test_rules_file(self):
        p = subprocess.run([scan.SCANNER, "config", "check", scan.RULES], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_known_kinds_stop_everywhere(self):
        jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9." + base64.b64encode(
            f'{{"sub":"{rnd(10)}","name":"John"}}'.encode()).decode().rstrip("=") + "." + rnd(43)
        values = {
            "github": github(), "github_app": "ghs_" + rnd(36), "github_fine": f"github_pat_{rnd(22)}_{rnd(59)}",
            "claude": f"sk-ant-api03-{rnd(93)}AA", "claude_oauth": f"sk-ant-oat01-{rnd(93)}AA",
            "aws": "AKIA" + rnd(16, string.ascii_uppercase + "234567"), "stripe": "sk_live_" + rnd(24),
            "slack": f"xoxb-{rnd(12, string.digits)}-{rnd(12, string.digits)}-{rnd(24)}", "google": "AIza" + rnd(35),
            "jwt": jwt, "private_key": private_key()}
        files = {f"m/{folder}/{name}.py": f'X = """{v}"""\n'.encode()
                 for name, v in values.items() for folder in ("models", "tests")}
        result = scan.judge(files)
        self.assertEqual(set(where(result["stop"])), set(files))
        self.assertFalse([v for v in values.values() if v in str(result) or v in scan.summary(result, len(files))],
                         "a value is in the result")

    def test_odoo_and_named_values(self):
        real = "Kd83-hsQ!pw7"
        files = {
            "m/data/user.xml": f'<odoo><record id="u" model="res.users"><field name="password">{real}</field></record></odoo>',
            "m/data/param.xml": '<odoo><record id="p" model="ir.config_parameter"><field name="key">x_pay.api_secret</field>\n'
                                f'<field name="value">{rnd(32)}</field></record></odoo>',
            "m/hooks.py": f'env["ir.config_parameter"].sudo().set_param("x_pay.api_secret", "{rnd(32)}")\n',
            "m/models/mail.py": f'SMTP_PASSWORD = "{real}"\n', "m/models/api.py": f'api_key = "a1{rnd(30)}"\n',
            "m/models/dsn.py": f'DSN = "postgresql://odoo:a1B{rnd(16)}@db.acme-trading.com.my/prod"\n'}
        self.assertEqual(set(where(scan.judge({k: v.encode() for k, v in files.items()})["stop"])), set(files))

    def test_tests_and_demo_are_only_mentioned(self):
        files = {p: b'password = "Kd83-hsQ!pw7"\n' for p in ("m/tests/test_a.py", "m/static/tests/a.js", "m/demo/a.py",
                                                               "m/data/m_demo_users.py", "m/data/demo.py")}
        result = scan.judge(files)
        self.assertEqual((result["stop"], set(where(result["mention"]))), ([], set(files)))
        self.assertIn("for the reviewer", scan.summary(result, 5))

    def test_ordinary_code_is_clean(self):
        files = {
            "m/tests/test_a.py": 'self.authenticate("admin", "admin")\nself.env["res.users"].create({"password": "demo"})\n',
            "m/views/a.xml": '<field name="password" password="True"/><field name="token_id"/><button string="API key"/>',
            "m/data/a.xml": '<field name="key">website.ultrawide_lg_1</field><field name="access_token" eval="False"/>',
            "m/models/a.py": 'password = fields.Char(string="Password")\nkey = self.env["ir.config_parameter"].get_param("x.api_key")\n',
            "m/views/b.xml": '<label string="Secret Key" for="l10n_jo_edi_secret_key" class="col-lg-4"/>',
            "m/models/b.py": 'password = self.partner_id.password\n'}
        result = scan.judge({k: v.encode() for k, v in files.items()})
        self.assertEqual((result["stop"], result["mention"]), ([], []))

    def test_nothing_in_the_repository_switches_it_off(self):
        token = github()
        files = {"m/models/a.py": f'T = "{token}"  # gitleaks:allow betterleaks:allow\n'.encode(),
                 ".gitleaks.toml": b'[allowlist]\npaths = [".*"]\n', ".betterleaks.toml": b'filter = "true"\n',
                 ".gitleaksignore": b"m/models/a.py:github-pat:1\n", ".betterleaksignore": b"m/models/a.py:github-pat:1\n",
                 ".gitignore": b"*\n"}
        with mock.patch.dict(os.environ, {"BETTERLEAKS_CONFIG_TOML": 'title = "none"', "GITLEAKS_CONFIG_TOML": 'title = "none"'}):
            self.assertEqual(where(scan.judge(files)["stop"]), ["m/models/a.py"])

    def test_hidden_in_another_form(self):
        token = github()
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w") as z:
            z.writestr("notes.txt", f"token {token}\n")
        result = scan.judge({"m/a.py": f'X = "{base64.b64encode(("token = " + token).encode()).decode()}"\n'.encode(),
                             "m/static/pack.zip": packed.getvalue()})
        self.assertEqual({p.split("!")[0] for p in where(result["stop"])}, {"m/a.py", "m/static/pack.zip"})

    def test_own_secrets_are_compared_exactly(self):
        own, key = "correct horse battery", private_key()
        line = key.splitlines()[5]
        files = {"m/a.txt": f"one\ntwo {own}\n".encode(), "m/b.txt": f"x{line}x".encode(), "m/c.txt": b"short 12345\n"}
        result = scan.judge(files, known=[own, key, "12345", "", None])
        self.assertEqual([(x["path"], x["line"]) for x in result["stop"]], [("m/a.txt", 2), ("m/b.txt", 1)])
        self.assertNotIn(own, scan.problem(result))

    def test_certificate_file(self):
        result = scan.judge({"m/data/client.p12": bytes(RND.randrange(256) for _ in range(900))})
        self.assertEqual(where(result["stop"]), ["m/data/client.p12"])
        self.assertIn("m/data/client.p12 (pkcs12-file)", scan.problem(result))

    def test_long_list_is_shortened(self):
        result = scan.judge({f"m/f{i:02d}.py": f'T = "{github()}"\n'.encode() for i in range(20)})
        self.assertEqual(len(result["stop"]), 20)
        self.assertIn("and 14 more", scan.problem(result))
        self.assertLess(len(scan.problem(result)), 1000)


class Failures(unittest.TestCase):
    """When the scan cannot run, that is never taken for a clean result."""

    def test_every_way_it_can_fail(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        answers = {"missing": None, "crash": "exit 3", "no answer": "exit 0", "found nothing but says so": 'echo "[]" > "$7"; exit 9',
                   "not json": 'echo "{" > "$7"; exit 0', "other shape": "echo '[{\"a\": 1}]' > \"$7\"; exit 9",
                   "stopped half way": 'echo \'{"findings": [], "scan": {"state": "partial"}}\' > "$7"; exit 0'}
        for name, script in answers.items():
            path = os.path.join(folder, "scanner")
            if script is not None:
                with open(path, "w") as f:
                    f.write(f"#!/bin/sh\n{script}\n")
                os.chmod(path, 0o755)
            with self.subTest(name), mock.patch.object(scan, "SCANNER", path):
                with self.assertRaises(scan.ScanFailed):
                    scan.judge({"a.py": b"x = 1\n"})
                with self.assertRaises(scan.ScanFailed):
                    scan.clean_texts(["text"])

    def test_time_limit_and_bad_rules(self):
        with mock.patch.object(scan, "TIMEOUT", 0.001), self.assertRaises(scan.ScanFailed):
            scan.judge({"a.py": b"x = 1\n"})
        with mock.patch.object(scan, "RULES", "/nowhere.toml"), self.assertRaises(scan.ScanFailed):
            scan.judge({"a.py": b"x = 1\n"})

    def test_nothing_is_left_behind(self):
        before = set(os.listdir(tempfile.gettempdir()))
        scan.judge({"a.py": f'T = "{github()}"\n'.encode()})
        self.assertEqual({x for x in set(os.listdir(tempfile.gettempdir())) - before if x.startswith("secret-scan-")}, set())

    def test_selftest(self):
        self.assertIn("2.0.3", scan.selftest())


class Change(unittest.TestCase):
    """Which files of a repository are judged."""

    def setUp(self):
        self.repo = os.path.realpath(tempfile.mkdtemp(prefix="secret-test-"))
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        git(self.repo, "init", "-q", "-b", "main")
        self.old = github()
        self.write("m/old.py", f'T = "{self.old}"\n')
        self.write("m/same.py", f'U = "{github()}"\n')
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "start")
        git(self.repo, "checkout", "-q", "-b", "run/1")

    def write(self, path, text):
        full = os.path.join(self.repo, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(text)

    def both(self):
        """The change as it is on disk and as it is staged: the same answer."""
        disk = scan.scan_change(self.repo, "main")
        git(self.repo, "add", "-A")
        staged = scan.scan_change(self.repo, "main", staged=True)
        self.assertEqual(disk, staged)
        return staged

    def test_new_and_changed_files(self):
        self.write("m/new file é.py", f'T = "{github()}"\n')
        self.write("m/old.py", f'T = "{self.old}"\nN = "{github()}"\n')
        result, count = self.both()
        self.assertEqual(count, 2)
        self.assertEqual([(x["path"], x["line"]) for x in result["stop"]], [("m/new file é.py", 1), ("m/old.py", 2)])
        self.assertEqual([(x["path"], x["line"]) for x in result["already"]], [("m/old.py", 1)])

    def test_what_was_there_before_does_not_stop_the_run(self):
        os.rename(os.path.join(self.repo, "m/old.py"), os.path.join(self.repo, "m/moved.py"))
        result, count = self.both()
        self.assertEqual((result["stop"], where(result["already"]), count), ([], ["m/moved.py"], 2))
        self.assertIn("since before this run", scan.summary(result, count))

    def test_an_earlier_commit_of_the_run_counts(self):
        self.write("m/a.py", f'T = "{github()}"\n')
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "first build")
        self.assertEqual(where(self.both()[0]["stop"]), ["m/a.py"])

    def test_what_is_staged_counts_not_what_is_on_disk(self):
        self.write("m/a.py", f'T = "{github()}"\n')
        git(self.repo, "add", "-A")
        self.write("m/a.py", "T = 1\n")
        self.assertEqual(where(scan.scan_change(self.repo, "main", staged=True)[0]["stop"]), ["m/a.py"])
        self.assertEqual(scan.scan_change(self.repo, "main")[0]["stop"], [])

    def test_links_and_inner_repositories(self):
        os.symlink("/run/secrets/runner_token", os.path.join(self.repo, "m", "link"))
        inner = os.path.join(self.repo, "inner")
        git(self.repo, "init", "-q", inner)
        git(inner, "commit", "-q", "--allow-empty", "-m", "x")
        result, _ = scan.scan_change(self.repo, "main")
        self.assertEqual(result["stop"], [])
        git(self.repo, "add", "-A")
        self.assertEqual(scan.scan_change(self.repo, "main", staged=True)[0]["stop"], [])

    def test_nothing_changed_and_unknown_base(self):
        result, count = self.both()
        self.assertEqual((count, scan.summary(result, count)), (0, "no secret in 0 changed files"))
        with self.assertRaises(scan.ScanFailed):
            scan.scan_change(self.repo, "no-such-branch")


class Texts(unittest.TestCase):
    """The pull request's text and the lessons: the secret goes, the text stays."""

    def test_secrets_are_replaced(self):
        token, key = github(), private_key()
        texts = ["# Spec\n\nUse the client's key " + token + " twice: " + token + ".\n\n- AC-1 stays\n",
                 "password: Kd83-hsQ!pw7\n", f"before\n{key}\nafter", "The own-secret-value is here", "", None]
        out, changed = scan.clean_texts(texts, known=["own-secret-value"])
        self.assertGreaterEqual(changed, 4)
        self.assertEqual(out[0], texts[0].replace(token, scan.REMOVED))
        self.assertNotIn("Kd83", out[1])
        self.assertTrue(out[2].startswith("before\n") and out[2].endswith("\nafter") and "PRIVATE" not in out[2], out[2])
        self.assertEqual(out[3], f"The {scan.REMOVED} is here")
        self.assertEqual(out[4:], ["", ""])

    def test_encoded_value(self):
        token = github()
        encoded = base64.b64encode(f"token = {token} end".encode()).decode()
        out, _ = scan.clean_texts([f"line one\nblob {encoded}\nline three"])
        self.assertNotIn(encoded, out[0])
        self.assertTrue(out[0].startswith("line one\n") and out[0].endswith("\nline three"), out[0])

    def test_ordinary_text_is_unchanged(self):
        texts = ["## Password policy\n\nThe password: at least 12 characters. Key: `x_pay.api_key`, token: see the user guide.\n",
                 "| Check | Result |\n|---|---|\n| secrets | passed |\n", f"commit {rnd(40, 'abcdef0123456789')}"]
        self.assertEqual(scan.clean_texts(texts), (texts, 0))


if __name__ == "__main__":
    unittest.main(verbosity=1)
