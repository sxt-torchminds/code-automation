"""
Tests of the licence warning (adapters/odoo/licences.py): which combinations it names, through which modules, and that Gate 2 only
reports it (check.py, with small libraries in a temporary folder). No Odoo, no network. How the stages use it is in test_stages.py (9j, 9k).

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_licences.py
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(HERE)
ADAPTER = next(p for p in (os.path.join(RUNNER, "adapters", "odoo"), os.path.join(os.path.dirname(RUNNER), "adapters", "odoo")) if os.path.isdir(p))
sys.path.insert(0, ADAPTER)
import licences  # noqa: E402

NAMES = ["GPL-2", "GPL-2 or any later version", "GPL-3", "GPL-3 or any later version", "AGPL-3", "LGPL-3", "Other OSI approved licence",
         "OEEL-1", "OPL-1", "Other proprietary"]                       # Odoo's own list (base/models/ir_module.py), 16.0 and 20.0


def index(**modules):
    """partner_firstname=("oca", "AGPL-3", ["base"]) ..."""
    out = {"base": {"source": "odoo", "data": {"license": "LGPL-3"}}, "sale": {"source": "odoo", "data": {"license": "LGPL-3", "depends": ["base"]}}}
    for name, (source, licence, depends) in modules.items():
        out[name] = {"source": source, "data": {"depends": depends, **({} if licence is None else {"license": licence})},
                     **({"repo": "partner-contact"} if source == "oca" else {})}
    return out


def judge(own, depends, modules, before=None):
    return licences.judge("x_mod", {"license": own, "depends": depends}, index(**modules), before)


class Table(unittest.TestCase):
    def test_every_licence_on_agpl(self):
        fine = {"AGPL-3", "GPL-3", "GPL-3 or any later version", "GPL-2 or any later version"}
        for own in NAMES:
            with self.subTest(own=own):
                found = judge(own, ["a"], {"a": ("oca", "AGPL-3", ["base"])})
                self.assertEqual([f["module"] for f in found], [] if own in fine else ["a"])

    def test_nothing_to_say(self):
        """No warning without such a dependency: otherwise nobody would read it."""
        for own in NAMES:
            for dep in ("LGPL-3", "GPL-2", "GPL-2 or any later version", "Other OSI approved licence", "OEEL-1", "OPL-1", "Other proprietary"):
                with self.subTest(own=own, dep=dep):
                    self.assertEqual(judge(own, ["a", "sale"], {"a": ("oca", dep, [])}), [])

    def test_gpl_dependency(self):
        for dep in ("GPL-3", "GPL-3 or any later version", "GPL-3 or later"):
            self.assertIn("under GPL-3 too", judge("LGPL-3", ["a"], {"a": ("oca", dep, [])})[0]["text"])
            self.assertEqual(judge("AGPL-3", ["a"], {"a": ("oca", dep, [])}), [])

    def test_odoos_names_are_known(self):
        self.assertFalse(set(NAMES) - licences.KNOWN)


class Walk(unittest.TestCase):
    def test_directly(self):
        found = judge("LGPL-3", ["sale", "partner_firstname"], {"partner_firstname": ("oca", "AGPL-3", ["base"])})
        self.assertEqual(found, [{
            "module": "partner_firstname", "license": "AGPL-3", "from": "OCA/partner-contact", "via": [], "own": "LGPL-3", "problem": "copyleft", "before": False,
            "text": "x_mod is under LGPL-3 and depends on partner_firstname (AGPL-3, OCA/partner-contact), so it may have to be under AGPL-3 too."}])

    def test_through_other_modules(self):
        """The client's own module, an OCA module and an Enterprise module in between; the shortest way is named."""
        for source, licence in (("repo", "LGPL-3"), ("oca", "LGPL-3"), ("enterprise", "OEEL-1")):
            with self.subTest(source=source):
                found = judge("OPL-1", ["x_base"], {"x_base": (source, licence, ["sale", "a"]), "a": ("oca", "AGPL-3", ["b"]), "b": ("oca", "AGPL-3", [])})
                self.assertEqual([(f["module"], f["via"]) for f in found], [("a", ["x_base"])], "only the nearest one: b belongs to a")
                self.assertIn("x_mod is under OPL-1 and depends, through x_base, on a (AGPL-3,", found[0]["text"])

    def test_two_ways_and_a_circle(self):
        found = judge("LGPL-3", ["x_one", "x_two"], {"x_one": ("repo", "LGPL-3", ["x_two"]), "x_two": ("repo", "LGPL-3", ["x_one", "a", "x_mod"]), "a": ("oca", "AGPL-3", [])})
        self.assertEqual([(f["module"], f["via"]) for f in found], [("a", ["x_two"])])

    def test_an_agpl_module_of_the_client(self):
        found = judge("LGPL-3", ["x_old"], {"x_old": ("repo", "AGPL-3", [])})
        self.assertIn("x_old (AGPL-3, the client's repository)", found[0]["text"])

    def test_missing_and_unknown_licences_are_named_not_guessed(self):
        found = judge("LGPL-3", ["x_old", "x_mit"], {"x_old": ("repo", None, []), "x_mit": ("repo", "MIT", [])})
        self.assertEqual([(f["module"], f["problem"]) for f in found], [("x_mit", "unknown"), ("x_old", "unknown")])
        self.assertIn('names the licence "MIT", which is not one of Odoo\'s', found[0]["text"])
        self.assertIn("x_old (the client's repository) states no licence", found[1]["text"])
        self.assertEqual(judge("LGPL-3", ["x_old"], {"x_old": ("repo", ["AGPL-3"], [])})[0]["problem"], "unknown", "a list is no licence")

    def test_modules_that_are_not_there(self):
        """Gate 2's dependency check names them; here they are passed over."""
        self.assertEqual(judge("LGPL-3", ["gone", 7, "sale"], {}), [])
        self.assertEqual(licences.judge("x_mod", {}, {}), [])
        self.assertEqual(licences.judge("x_mod", {"license": "LGPL-3", "depends": None}, {}), [])

    def test_the_modules_own_licence_is_not_known(self):
        text = judge("", ["a"], {"a": ("oca", "AGPL-3", [])})[0]["text"]
        self.assertIn("The licence of x_mod is not stated. It depends on a (AGPL-3, OCA/partner-contact), so it may have to be under AGPL-3 too.", text)

    def test_what_was_so_before_the_change(self):
        """An existing module that gets a new dependency: the new one counts, the old one is marked."""
        modules = {"a": ("oca", "AGPL-3", []), "b": ("oca", "AGPL-3", [])}
        found = judge("LGPL-3", ["a", "b"], modules, {"license": "LGPL-3", "depends": ["a"]})
        self.assertEqual({f["module"]: f["before"] for f in found}, {"a": True, "b": False})
        self.assertEqual([f["module"] for f in found], ["b", "a"], "the new one first")
        self.assertIn("This was so before the change.", found[1]["text"])
        # its licence was changed: then it is new
        self.assertFalse(judge("LGPL-3", ["a"], modules, {"license": "AGPL-3", "depends": ["a"]})[0]["before"])

    def test_many(self):
        found = judge("LGPL-3", [f"m{n:03d}" for n in range(300)], {f"m{n:03d}": ("oca", "AGPL-3", []) for n in range(300)})
        self.assertEqual(len(found), licences.MAX_FINDINGS)

    def test_odd_texts_stay_plain(self):
        text = judge("LGPL-3", ["x_old"], {"x_old": ("repo", "<b>|`\n" + "x" * 500, [])})[0]["text"]
        self.assertNotIn("\n", text)
        self.assertLess(len(text), 400)


class Approved(unittest.TestCase):
    def test_another_licence_than_the_approved_one(self):
        self.assertEqual(licences.changed("x_mod", "LGPL-3", "LGPL-3"), [])
        self.assertEqual(licences.changed("x_mod", "", "LGPL-3"), [], "nothing was approved: an older run")
        found = licences.changed("x_mod", "LGPL-3", "AGPL-3")
        self.assertEqual(found[0]["problem"], "changed")
        self.assertIn("The manifest of x_mod says AGPL-3, but the specification approved at Gate 1 says LGPL-3.", found[0]["text"])


class Gate2(unittest.TestCase):
    """Through check.py as the runner calls it, without installing."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.realpath(tmp.name)

    def module(self, where, name, licence, depends, version="20.0.1.0.0"):
        folder = os.path.join(self.dir, where, name)
        os.makedirs(folder)
        with open(os.path.join(folder, "__init__.py"), "w"):
            pass
        with open(os.path.join(folder, "__manifest__.py"), "w") as f:
            f.write(repr({"name": name, "version": version, "depends": depends, "author": "T", **({"license": licence} if licence else {})}) + "\n")

    def git(self, *args):
        subprocess.run(["git", "-C", os.path.join(self.dir, "repo"), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True)

    def check(self, series, *more, edition="community"):
        with open(os.path.join(self.dir, "oca.json"), "w") as f:
            json.dump({"library": os.path.join(self.dir, "lib", f"oca-{series}"), "repos": ["partner-contact"], "edition": edition,
                       "enterprise": os.path.join(self.dir, "lib", "ent", "enterprise") if edition == "enterprise" else ""}, f)
        env = {k: v for k, v in os.environ.items() if not k.startswith("ODOO_CHECK_URL")}
        p = subprocess.run([sys.executable, os.path.join(ADAPTER, "check.py"), "--repo", "repo", "--module", "x_mod", "--base", "main", "--skip-install", *more],
                           cwd=self.dir, capture_output=True, text=True, env={**env, "ODOO_SERIES": series, "ODOO_ADDONS": os.path.join(self.dir, "odoo"),
                                                                             "CHECK_LIBRARY_ROOT": os.path.join(self.dir, "lib")})
        self.assertTrue(p.stdout.strip(), p.stderr)
        return json.loads(p.stdout.strip().splitlines()[-1])

    def client(self, series, licence, before=None):
        version = f"{series}.1.0.0"
        os.makedirs(os.path.join(self.dir, "repo"))
        self.git("init", "-q", "-b", "main")
        self.module("odoo", "base", "LGPL-3", [], version)
        self.module(f"lib/oca-{series}/partner-contact", "partner_firstname", "AGPL-3", ["base"], version)
        self.module("lib/ent/enterprise", "sign", "OEEL-1", ["base"], version)
        self.module("repo", "x_base", "LGPL-3", ["partner_firstname"], version)
        if before:
            self.module("repo", "x_mod", licence, before, version)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")

    def test_reported_on_both_versions_and_no_reason_to_fail(self):
        for series in ("20.0", "16.0"):
            with self.subTest(series=series):
                self.setUp()
                self.client(series, "LGPL-3")
                self.module("repo", "x_mod", "LGPL-3", ["x_base"], f"{series}.1.0.0")
                out = self.check(series, "--facts")
                self.assertTrue(out["checks"]["dependencies"]["ok"], out["checks"]["dependencies"])
                self.assertEqual([(f["module"], f["via"], f["before"]) for f in out["licenses"]["found"]], [("partner_firstname", ["x_base"], False)])
                self.assertEqual(out["licenses"]["own"], "LGPL-3")
                self.assertNotIn("licenses", self.check(series), "the agent's own run does not say it: the licence is a person's decision")

    def test_an_existing_module(self):
        self.client("20.0", "LGPL-3", before=["base"])
        with open(os.path.join(self.dir, "repo", "x_mod", "__manifest__.py"), "w") as f:
            f.write(repr({"name": "x", "version": "20.0.1.1.0", "depends": ["base", "partner_firstname"], "license": "LGPL-3"}))
        self.assertFalse(self.check("20.0", "--facts")["licenses"]["found"][0]["before"])
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "it is on the base branch now")
        self.assertTrue(self.check("20.0", "--facts")["licenses"]["found"][0]["before"])

    def test_enterprise_and_no_finding(self):
        self.client("20.0", "OPL-1")
        self.module("repo", "x_mod", "OPL-1", ["sign"])
        out = self.check("20.0", "--facts", edition="enterprise")
        self.assertTrue(out["checks"]["dependencies"]["ok"], out["checks"]["dependencies"])
        self.assertEqual(out["licenses"], {"own": "OPL-1", "found": []})

    def test_every_licence_odoo_knows_passes_the_manifest_check(self):
        self.client("20.0", "LGPL-3")
        self.module("repo", "x_mod", "LGPL-3", ["base"])
        path = os.path.join(self.dir, "repo", "x_mod", "__manifest__.py")
        for licence in [*NAMES, "GPL-3 or later", "MIT"]:
            with self.subTest(licence=licence):
                with open(path, "w") as f:
                    f.write(repr({"name": "x", "version": "20.0.1.0.0", "depends": ["base"], "license": licence}))
                self.assertEqual(self.check("20.0")["checks"]["manifest"]["ok"], licence != "MIT")


class Words(unittest.TestCase):
    def test_no_verdict(self):
        """It says what may be, never what the law is, and who decides."""
        self.assertRegex(licences.INTRO, "person responsible for licences")
        self.assertIsNone(re.search(r"\b(illegal|violat|must be under|forbidden)", licences.INTRO + judge("LGPL-3", ["a"], {"a": ("oca", "AGPL-3", [])})[0]["text"]))

    def test_markdown(self):
        self.assertEqual(licences.markdown([]), "")
        text = licences.markdown(judge("LGPL-3", ["a"], {"a": ("oca", "AGPL-3", [])}))
        self.assertTrue(text.startswith("## Licences to check\n\n"))
        self.assertIn("- x_mod is under LGPL-3 and depends on a (AGPL-3", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
