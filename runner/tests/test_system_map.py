"""
Unit tests for the map of a client's system (adapters/odoo/system_map.py): only the client's own map is used, the lookups work, and nothing but
lookups can be done with it. The map is made here by the tool that comes with a map (odoo_index.py build), from three small modules.
Needs no Odoo and no network (seconds):

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_system_map.py
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(HERE)
ADAPTER = next(p for p in (os.path.join(RUNNER, "adapters", "odoo"), os.path.join(os.path.dirname(RUNNER), "adapters", "odoo")) if os.path.isdir(p))
sys.path.insert(0, ADAPTER)
import system_map  # noqa: E402

SCRIPT = os.path.join(ADAPTER, "system_map.py")
TMP = tempfile.mkdtemp()
MAPS = os.path.join(TMP, "system-maps")
RELEASE = "acme.16.0.20260101v1"
SOURCE = {
    "core/odoo/addons/shop/__manifest__.py": "{'name': 'Shop', 'version': '1.0', 'depends': [], 'data': ['views/shop.xml']}\n",
    "core/odoo/addons/shop/__init__.py": "from . import models\n",
    "core/odoo/addons/shop/models.py": "from odoo import fields, models\n\n\nclass Order(models.Model):\n    _name = 'shop.order'\n\n"
                                       "    limit = fields.Float()\n\n    def confirm(self):\n        return 'plain'\n",
    "core/odoo/addons/shop/views/shop.xml": '<odoo>\n<record id="order_form" model="ir.ui.view">\n<field name="model">shop.order</field>\n</record>\n</odoo>\n',
    "addons/shop_exception/__manifest__.py": "{'name': 'Shop exception', 'version': '16.0.1.0.0', 'depends': ['shop']}\n",
    "addons/shop_exception/__init__.py": "from . import models\n",
    "addons/shop_exception/models.py": "from odoo import models\n\n\nclass Order(models.Model):\n    _inherit = 'shop.order'\n\n"
                                       "    def confirm(self):\n        # checked first\n        return super().confirm()\n",
    "addons/acme_secret_sauce/__manifest__.py": "{'name': 'Sauce', 'version': '16.0.1.0.0', 'depends': ['shop']}\n",
    "addons/acme_secret_sauce/__init__.py": "from . import models\n",
    "addons/acme_secret_sauce/models.py": "from odoo import models\n\n\nclass Order(models.Model):\n    _inherit = 'shop.order'\n\n"
                                          "    def confirm(self):\n        return 'own'\n",
}


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def sh(*argv, cwd=None):
    return subprocess.run(argv, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def put(client, name, data):
    write(os.path.join(MAPS, client, "odoo-map", name), data if isinstance(data, str) else json.dumps(data))


def setUpModule():
    """The map of client acme, as a package has it; the "GitHub" it names is a folder here, reached through a stand-in for git."""
    src = os.path.join(TMP, "src")
    for path, text in SOURCE.items():
        write(os.path.join(src, path), text)
    built = os.path.join(TMP, "built")
    sh(sys.executable, os.path.join(ADAPTER, "odoo_index.py"), "build", "--release-dir", built, "--core", os.path.join(src, "core"),
       "--addons", os.path.join(src, "addons"), "--workers", "1")
    with open(os.path.join(built, "odoo-index.json"), encoding="utf-8") as fh:
        index = json.load(fh)
    index["meta"].update(release=RELEASE, layout="package")
    where = {"shop": ("odoo", "https://github.com/odoo/odoo.git", "core/odoo/addons/"),
             "shop_exception": ("shop-tools", "https://github.com/OCA/shop-tools.git", "addons/"),
             "acme_secret_sauce": ("acme-modules", "git@github.com:acme/acme-modules.git", "")}
    for name, (repo, url, prefix) in where.items():
        commit = "a" * 40
        if url.startswith("https"):
            bare = os.path.join(TMP, "github", *url[len("https://github.com/"):].split("/"))
            if not os.path.isdir(bare):
                seed = os.path.join(TMP, "seed-" + repo)
                shutil.copytree(src, seed)
                sh("git", "init", "-q", "-b", "16.0", seed)
                sh("git", "add", "-A", cwd=seed)
                sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "start", cwd=seed)
                sh("git", "clone", "-q", "--bare", seed, bare)
                for setting in ("uploadpack.allowFilter", "uploadpack.allowAnySHA1InWant"):
                    sh("git", "--git-dir", bare, "config", setting, "true")
            commit = sh("git", "--git-dir", bare, "rev-parse", "HEAD")
        index["modules"][name].update(repo=repo, url=url, commit=commit, prefix=prefix)
    put("acme", "odoo-index.json", index)
    put("acme", "client.txt", "acme\n")
    put("acme", "installed.json", {"date": "2026-01-02", "modules": ["shop", "shop_exception", "acme_secret_sauce"]})
    write(os.path.join(TMP, "bin", "git"), f"""#!/bin/sh
env | sort > "{TMP}/git-env"
exec "{shutil.which('git')}" -c url."file://{TMP}/github/".insteadOf=https://github.com/ -c safe.directory='*' "$@"
""")
    os.chmod(os.path.join(TMP, "bin", "git"), 0o755)


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def variant(client, **change):
    """A copy of acme's package under another client's key, with these changes to its files."""
    shutil.rmtree(os.path.join(MAPS, client), ignore_errors=True)
    shutil.copytree(os.path.join(MAPS, "acme"), os.path.join(MAPS, client))
    put(client, "client.txt", client)
    for name, data in change.items():
        name = {"index": "odoo-index.json", "installed": "installed.json", "owner": "client.txt"}[name]
        if data is None:
            os.remove(os.path.join(MAPS, client, "odoo-map", name))
        else:
            put(client, name, data)
    return system_map.find(MAPS, client, "16.0")


class Find(unittest.TestCase):
    def test_the_clients_own_map(self):
        m = system_map.find(MAPS, "acme", "16.0")
        self.assertEqual((m["state"], m["problem"], m["release"], m["series"], m["modules"], m["installed"], m["installed_on"], m["private"]),
                         ("there", "", RELEASE, "16.0", 3, 3, "2026-01-02", ["acme-modules"]))
        self.assertEqual(m["names"]["shop_exception"], "shop-tools")

    def test_a_package_unzipped_one_folder_higher(self):
        variant("flat")
        shutil.move(os.path.join(MAPS, "flat", "odoo-map"), os.path.join(TMP, "flat"))
        shutil.rmtree(os.path.join(MAPS, "flat"))
        shutil.move(os.path.join(TMP, "flat"), os.path.join(MAPS, "flat"))
        self.assertEqual(system_map.find(MAPS, "flat", "16.0")["state"], "there")

    def test_a_client_without_a_map(self):
        for client in ("nobody", "", None, "..", "acme/odoo-map", "../system-maps/acme", "ACME"):
            self.assertIsNone(system_map.find(MAPS, client, "16.0"), client)
        self.assertIsNone(system_map.find(os.path.join(TMP, "no-such-folder"), "acme", "16.0"))
        self.assertEqual(system_map.clients(os.path.join(TMP, "no-such-folder")), [])

    def test_a_map_that_is_wrong_is_never_used(self):
        with open(os.path.join(MAPS, "acme", "odoo-map", "odoo-index.json"), encoding="utf-8") as fh:
            good = json.load(fh)
        for change, why in (({"owner": "acme"}, "the map of another client"), ({"owner": None}, "client.txt"), ({"index": None}, "odoo-index.json is missing"),
                            ({"index": "{\"modules\": {"}, "cannot be read"), ({"index": []}, "not a map"), ({"index": {**good, "classes": []}}, "not a map"),
                            ({"index": {**good, "modules": {"x": []}}}, ""), ({"installed": "[]"}, "not a list of installed"), ({"installed": "x"}, "cannot be read")):
            with self.subTest(change=str(change)[:60]):
                m = variant("other", **change)
                self.assertEqual(m["state"], "unusable")
                self.assertTrue(m["problem"])
                self.assertIn(why, m["problem"])
                self.assertEqual(m["names"], {})
        self.assertNotIn("acme", variant("other", owner="acme")["problem"], "no other client is named")

    def test_the_odoo_version(self):
        self.assertIn("map of Odoo 16.0, and the client runs Odoo 20.0", system_map.find(MAPS, "acme", "20.0")["problem"])
        self.assertEqual(system_map.find(MAPS, "acme")["state"], "there", "the self-test does not know the client's version")
        with open(os.path.join(MAPS, "acme", "odoo-map", "odoo-index.json"), encoding="utf-8") as fh:
            index = json.load(fh)
        index["meta"]["release"] = "production"
        self.assertEqual(variant("unnamed", index=index)["series"], "16.0", "read from the modules' versions")

    def test_no_installed_list(self):
        m = variant("nolist", installed=None)
        self.assertEqual((m["state"], m["installed"], m["private"]), ("there", 0, ["acme-modules"]))
        self.assertIn("installed in production is not known", system_map.markdown(m, "X", "16.0"))

    def test_links_are_not_followed(self):
        os.symlink(os.path.join(MAPS, "acme"), os.path.join(MAPS, "linked"))
        self.addCleanup(os.unlink, os.path.join(MAPS, "linked"))
        self.assertEqual(system_map.find(MAPS, "linked", "16.0")["state"], "unusable")
        variant("inside")
        path = os.path.join(MAPS, "inside", "odoo-map", "odoo-index.json")
        os.remove(path)
        os.symlink(os.path.join(MAPS, "acme", "odoo-map", "odoo-index.json"), path)
        self.assertIn("is a link", system_map.find(MAPS, "inside", "16.0")["problem"])


class Section(unittest.TestCase):
    def test_what_the_agent_is_told(self):
        self.assertEqual(system_map.markdown(None, "X", "16.0"), "")
        text = system_map.markdown(system_map.find(MAPS, "acme", "16.0"), "python3 /r/system_map.py", "16.0")
        for command in system_map.COMMANDS:
            self.assertIn(f"    python3 /r/system_map.py {command} ", text)
        for part in (RELEASE, "3 of them were installed in production on 2026-01-02", "acme-modules is private"):
            self.assertIn(part, text)
        text = system_map.markdown(system_map.find(MAPS, "acme", "20.0"), "python3 /r/system_map.py", "20.0")
        self.assertIn("cannot be used", text)
        self.assertNotIn("system_map.py", text, "no lookup without a usable map")

    def test_every_example_is_a_command_that_can_be_read(self):
        text = system_map.markdown(system_map.find(MAPS, "acme", "16.0"), "RUN", "16.0")
        examples = [line.split("RUN ")[1].split("  ")[0].split() for line in text.splitlines() if line.startswith("    RUN ")]
        self.assertEqual(len(examples), 9)
        for argv in examples:
            system_map.arguments(argv)


class Lookup(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(dir=TMP)
        os.makedirs(os.path.join(self.ws, "repo", "x_mod"))
        system_map.write_facts(self.ws, system_map.find(MAPS, "acme", "16.0"))

    def look(self, *argv, cwd=None, **env):
        r = subprocess.run([sys.executable, SCRIPT, *argv], cwd=cwd or self.ws, capture_output=True, text=True, encoding="utf-8", timeout=60,
                           env={"PATH": os.path.join(TMP, "bin") + os.pathsep + os.environ["PATH"], "HOME": self.ws, **env})
        self.assertNotIn("Traceback", r.stderr)
        return r.returncode, r.stdout + r.stderr

    def test_the_lookups(self):
        for argv, parts in (
                (("model", "shop.order"), ("Defined in - installed: 1", "Extended by - installed: 2", "shop_exception")),
                (("method", "shop.order", "confirm"), ("shop_exception/models.py:7 [shop-tools]  calls super", "[acme-modules]  NO super call")),
                (("field", "shop.order", "limit"), ("Float",)), (("view", "shop.order_form"), ("shop/views/shop.xml:2",)),
                (("views", "shop.order"), ("shop.order_form",)), (("module", "acme_secret_sauce"), ("Depends on: shop", "extends shop.order")),
                (("find", "exception"), ("Modules: 1",))):
            with self.subTest(argv):
                code, out = self.look(*argv)
                self.assertEqual(code, 0, out)
                for part in parts:
                    self.assertIn(part, out)
        code, out = self.look("method", "shop.order", "confir")
        self.assertEqual(code, 4)
        self.assertIn("Close matches: confirm", out)

    def test_the_code_of_the_release(self):
        code, out = self.look("code", "shop.order", "confirm")
        self.assertEqual(code, 0, out)
        self.assertIn("return 'plain'", out)
        self.assertIn("# checked first", out)
        self.assertIn("The code of acme_secret_sauce cannot be read here: acme-modules is a private repository", out, "one private module hides no other")
        code, out = self.look("code", "shop.order", "confirm", "--module", "shop_exception")
        self.assertIn("# checked first", out)
        self.assertNotIn("return 'plain'", out)
        code, out = self.look("code", "shop.order", "confirm", "--module", "acme_secret_sauce")
        self.assertEqual(code, 1)
        code, out = self.look("file", "shop_exception/models.py", "--lines", "7-8")
        self.assertEqual((code, out.splitlines()[1:]), (0, ["    def confirm(self):", "        # checked first"]))

    def test_git_gets_no_secret(self):
        code, out = self.look("file", "shop/models.py", CLAUDE_CODE_OAUTH_TOKEN="made-up", GH_TOKEN="made-up", ODOO_MAP_URL_ODOO="file:///etc",
                              GIT_SSH_COMMAND="made-up", HTTPS_PROXY="http://egress:3128")
        self.assertEqual(code, 0, out)
        with open(os.path.join(TMP, "git-env"), encoding="utf-8") as fh:
            env = fh.read()
        self.assertNotIn("made-up", env)
        self.assertNotIn("ODOO_MAP_URL", env)
        self.assertIn("HTTPS_PROXY=http://egress:3128", env, "the way out is the egress proxy")
        self.assertIn("GIT_CONFIG_GLOBAL=/dev/null", env)

    def test_only_lookups(self):
        """Everything else the tool of a package can do does not exist here."""
        secret = os.path.join(self.ws, "secret")
        write(secret, "made-up-secret\n")
        for argv in (("installed", "--file", secret, "--date", "x"), ("build", "--core", "/", "--addons", "/"), ("fetch", "--out", self.ws), ("stats",),
                     ("model", "shop.order", "--release-dir", MAPS), ("model", "shop.order", "--rel", MAPS), ("model", "--release-dir=" + MAPS, "shop.order"),
                     ("code", "shop.order", "confirm", "--latest"), ("model", "shop.order", "--json"), ("model", "shop.order", "--limit", "0"),
                     ("file", "shop/models.py", "--lines", "9-2"), ("file", "shop/models.py", "--lines", "x"), ()):
            with self.subTest(argv):
                code, out = self.look(*argv)
                self.assertEqual(code, 2, out)
                self.assertNotIn("made-up-secret", out)

    def test_no_file_outside_the_release(self):
        for path in ("/etc/hostname", "../secret", "shop/../../../../etc/hostname", "nothing/x.py", ""):
            code, out = self.look("file", path)
            self.assertNotEqual(code, 0, path)
            self.assertNotIn("### ", out)

    def test_only_this_runs_map(self):
        """The agent can write below repo/: a file it makes there never chooses another map."""
        variant("rival", owner="rival")
        own = os.path.join(self.ws, "repo", "x_mod")
        write(os.path.join(own, system_map.FACTS), json.dumps({"client": "rival", "folder": os.path.join(MAPS, "rival", "odoo-map"), "release": "x"}))
        self.assertEqual(system_map.workspace_facts(own)["client"], "acme")
        self.assertEqual(self.look("find", "shop", cwd=own)[0], 0)

    def test_a_run_without_a_map(self):
        system_map.write_facts(self.ws, None)
        self.assertEqual(os.listdir(self.ws), ["repo"], "a map that is gone leaves nothing behind")
        code, out = self.look("model", "shop.order")
        self.assertEqual((code, out.strip()), (1, "There is no map of the client's system for this run."))
        system_map.write_facts(self.ws, system_map.find(MAPS, "acme", "20.0"))
        self.assertEqual(os.listdir(self.ws), ["repo"], "nor does one that cannot be used")

    def test_what_counts_as_public(self):
        good = {"url": "https://github.com/OCA/web.git", "commit": "a" * 40, "repo": "web", "prefix": ""}
        self.assertTrue(system_map.public(good))
        for change in ({"url": "https://example.com/OCA/web.git"}, {"url": "https://github.com.example.com/a/b"}, {"url": "file:///etc"}, {"url": "ext::sh -c x"},
                       {"url": "git@github.com:a/b.git"}, {"commit": "main"}, {"commit": "--upload-pack=x"}, {"repo": "../x"}, {"repo": "-x"}, {"prefix": "../"}, {"url": None}):
            self.assertFalse(system_map.public({**good, **change}), change)


if __name__ == "__main__":
    unittest.main(verbosity=1)
