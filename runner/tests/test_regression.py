"""
Tests of Gate 2's regression checks (adapters/odoo/regression.py, odoo_side.py): the upgrade of a module the client has, its dependent
modules, and chosen tests of standard Odoo. The class Rules needs no Odoo and takes a second. The class Upgrades installs and
upgrades small modules on real Odoo, through check.py and the sandbox, as a build does. Run in a container of the runner image:

    docker cp runner/tests/test_regression.py code-automation-runner-1:/tmp/test_regression.py
    docker exec -e RUNNER_DIR=/runner code-automation-runner-1 python3 /tmp/test_regression.py                      (Odoo 20.0)
    docker exec -e RUNNER_DIR=/runner -e SERIES=16.0 code-automation-runner-1 python3 /tmp/test_regression.py Upgrades

Each test can run alone, by its name, for example Upgrades.test_b_clean_upgrade; with several sandboxes they can run side by side.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADAPTER = next(p for p in (os.path.join(RUNNER, "adapters", "odoo"), os.path.join(os.path.dirname(RUNNER), "adapters", "odoo")) if os.path.isdir(p))
sys.path.insert(0, ADAPTER)
sys.dont_write_bytecode = True
import regression  # noqa: E402

SERIES = os.environ.get("SERIES", "20.0")
SOURCE = {"20.0": "/usr/lib/python3/dist-packages/odoo/addons", "16.0": "/opt/odoo/16.0/odoo/addons"}[SERIES]
URL = os.environ.get({"20.0": "ODOO_CHECK_URL", "16.0": "ODOO_CHECK_URL_16"}[SERIES], "")


class Rules(unittest.TestCase):
    """What is read and judged without Odoo."""

    def test_the_line_with_standard_tests(self):
        read = regression.named_standard_tests
        one, two = ("sale", "TestSaleOrder", ""), ("stock", "TestPacking", "test_pack")
        for text in ("- Standard tests: /sale:TestSaleOrder, /stock:TestPacking.test_pack",
                     "**Standard tests:** `/sale:TestSaleOrder` and `/stock:TestPacking.test_pack` (they confirm orders)",
                     "### Standard tests:\n\n- `/sale:TestSaleOrder`: confirms orders\n- `/stock:TestPacking.test_pack`\n\nMore text /x:TestNot",
                     "Standard tests:\n* /sale:TestSaleOrder\n* /stock:TestPacking.test_pack\n* /sale:TestSaleOrder\n## Next\n/y:TestNot",
                     # the label as code, as the prompt shows it: the live run of 27 December 2026 wrote it so, and Gate 2 said "names none"
                     "- `Standard tests:` /sale:TestSaleOrder, /stock:TestPacking.test_pack\n- `Data removed on purpose:` none",
                     "- `Standard tests`: `/sale:TestSaleOrder`, `/stock:TestPacking.test_pack`",
                     "+ **`Standard tests:`**\n  - `/sale:TestSaleOrder`\n  - `/stock:TestPacking.test_pack`\n+ **`Data removed on purpose:`** none"):
            with self.subTest(text=text):
                self.assertEqual(read(text), ([one, two], ""))
        for text in ("no such line, only /sale:TestSaleOrder in the text", "- Standard tests: none (a new screen of its own)",
                     "**Standard tests:** None.", "- Standard tests:\n- Data removed on purpose: none", "- `Standard tests:` none",
                     "- `Standard tests:`\n- `Data removed on purpose:` none", "| FS-01 | Standard tests: /base:TestPartner | AC-1 |"):
            with self.subTest(text=text):
                self.assertEqual(read(text), ([], ""))
        for text in ("- Standard tests: the usual ones of sale", "1. Standard tests: /sale:TestSaleOrder", "The standard tests: /sale:TestSaleOrder"):
            with self.subTest(text=text):
                self.assertIn("cannot be read", read(text)[1], "never taken for none")
        self.assertIn("at most 10", read("Standard tests: " + ", ".join(f"/sale:Test{n}" for n in range(11)))[1])

    def test_the_line_with_removed_data(self):
        read = regression.removed_on_purpose
        for text in ("- Data removed on purpose: `x.thing.x_old`, x_note", "- `Data removed on purpose:` `x.thing.x_old`, x_note"):
            self.assertEqual(read(text), {"x.thing.x_old", "x_note"})
        for text in ("", "- Data removed on purpose: none", "- `Data removed on purpose:` none", "x_old is removed"):
            self.assertEqual(read(text), set())

    @unittest.skipUnless(os.path.isdir(SOURCE), "Odoo's source is not here (scripts/ci.py on GitHub)")
    def test_standard_tests_in_the_source(self):
        there = lambda *item: regression.not_there([SOURCE], item)      # noqa: E731
        self.assertEqual(there("base", "TestPartner", ""), "")
        self.assertEqual(there("base", "TestPartnerCategory", ""), "") if SERIES == "20.0" else None
        self.assertIn("no standard module x_none", there("x_none", "TestX", ""))
        self.assertIn("no test class TestNone", there("base", "TestNone", ""))
        self.assertIn("has no test test_none", there("base", *(("TestPartnerCategory", "test_none") if SERIES == "20.0" else ("TestParentStore", "test_none"))))

    def test_browser_and_helper_classes_are_refused(self):
        with tempfile.TemporaryDirectory() as root:
            for name, text in {"__manifest__.py": "{'name': 'S'}", "tests/__init__.py": "", "tests/common.py": "class Common(TransactionCase):\n    def test_shared(self): pass\n",
                               "tests/test_s.py": "class TestTour(HttpCase):\n    def test_a(self): pass\n\nclass TestOf(TestTour):\n    pass\n\n"
                                                  "@tagged('-standard', 'external')\nclass TestExt(Common):\n    def test_a(self): pass\n\nclass TestIn(Common):\n    pass\n"}.items():
                os.makedirs(os.path.dirname(os.path.join(root, "s", name)), exist_ok=True)
                with open(os.path.join(root, "s", name), "w", encoding="utf-8") as f:
                    f.write(text)
            there = lambda cls, method="": regression.not_there([root], ("s", cls, method))        # noqa: E731
            for cls in ("TestTour", "TestOf", "TestExt"):
                self.assertIn("needs a browser", there(cls))
            self.assertIn("only helps other tests", there("Common"))
            self.assertEqual(there("TestIn", "test_shared"), "", "an inherited test")

    def test_dependents(self):
        manifests = {"a": {"depends": ["base"]}, "b": {"depends": ["a"]}, "c": {"depends": ["b"]}, "d": {"depends": ["base"]},
                     "e": {"depends": ["a"], "installable": False}}
        self.assertEqual(regression.dependents(manifests, "a"), ["b", "c"])
        self.assertEqual(regression.dependents(manifests, "c"), [])

    def test_a_version_that_cannot_be_read_is_no_new_module(self):
        """The base branch has the module, but its files did not come along: the check fails, it does not say "new"."""
        class Tools:
            Database = type("Database", (), {"__init__": lambda self, *a: None, "close": lambda self: None})
            modules_in = staticmethod(lambda folder: {"x_thing": {"depends": ["base"]}})
            read_manifest_dict = staticmethod(lambda path: None)
            check = staticmethod(lambda ok, summary: {"ok": ok, "summary": summary})
        checks, more = regression.run(Tools, "repo", "x_thing", {}, "base", True, "/tmp", {}, [], "", "", "", None)
        self.assertFalse(checks["upgrade"]["ok"])
        self.assertIn("could not be read", checks["upgrade"]["summary"])
        self.assertEqual(len(more["problems"]), 1)
        self.assertTrue(checks["dependents"]["ok"] and checks["standard_tests"]["ok"])

    def test_which_migration_scripts_run(self):
        with tempfile.TemporaryDirectory() as root:
            for name in ("20.0.1.0.0/pre-old.py", "20.0.1.1.0/pre-move.py", "1.2.0/post-short.py", "20.0.2.0.0/pre-later.py", "0.0.0/end-always.py",
                         "20.0.1.1.0/notes.txt"):
                os.makedirs(os.path.dirname(os.path.join(root, "migrations", name)), exist_ok=True)
                with open(os.path.join(root, "migrations", name), "w", encoding="utf-8") as f:
                    f.write(name)
            text = regression.migration_text(root, "20.0.1.0.0", "20.0.1.2.0", "20.0")
            for name, runs in {"pre-old": False, "pre-move": True, "post-short": True, "pre-later": False, "end-always": True, "notes": False}.items():
                self.assertEqual(name in text, runs, name)

    def judge(self, had, has, gone=(), removed=(), scripts="", computed=False, changed=False, rows=(3, 3), own=True, wrong=()):
        field = {"kind": "column", "table": "x_t", "column": "x_f", "definition": ["char"], "computed": computed}
        before = {"scope": {"x.t": {"table": "x_t", "own": own, "fields": {"x_f": field}}}, "refused": {},
                  "counts": {"x.t": {"rows": rows[0], "fields": {"x_f": had}}}}
        after = {"gone": [list(g) for g in gone], "wrong": list(wrong), "counts": {"x.t": {"rows": rows[1], "fields": {"x_f": has}}},
                 "scope": {"x.t": {"fields": {"x_f": {**field, "definition": ["integer" if changed else "char"]}}}}}
        return regression.judge_data(before, after, set(removed), scripts)

    def test_judging_the_data(self):
        field, model = [("x.t", "x_f")], [("x.t", "")]
        ok = {"nothing lost": self.judge(3, 3), "more than before": self.judge(3, 4), "a computed field": self.judge(3, 0, computed=True),
              "removed as the spec says": self.judge(3, None, field, removed=["x_f"]),
              "moved by a script": self.judge(3, None, field, scripts="ALTER TABLE x_t RENAME x_f TO x_g"),
              "a model removed as the spec says": self.judge(3, None, model, removed=["x.t"], rows=(3, None)),
              "no data for an unchanged field": self.judge(0, 0)}
        for name, (problems, notes) in ok.items():
            self.assertEqual(problems, [], name)
        self.assertIn("on purpose", ok["removed as the spec says"][1][0])
        self.assertIn("for the reviewer", ok["moved by a script"][1][0])
        self.assertIn("no test data for 1 unchanged", ok["no data for an unchanged field"][1][0])
        bad = {"is gone, and the data of 3": self.judge(3, None, field), "the model x.t is gone": self.judge(3, None, model, rows=(3, None)),
               "had a value in 3 record(s) and has one in 1": self.judge(3, 1), "had 3 record(s) and has 1": self.judge(3, 3, rows=(3, 1)),
               "no test record could be made for x.t": self.judge(0, 0, rows=(0, 0)), "was changed, but no test data": self.judge(0, 0, changed=True),
               "what it held is not known": self.judge(0, None, field), "cannot be read": self.judge(3, 3, wrong=["cannot be read"])}
        for text, (problems, _) in bad.items():
            self.assertTrue(problems and text in problems[0], (text, problems))
        self.assertTrue(self.judge(3, None, field, scripts="x_f_other = 1")[0], "another name that only begins the same")


# ---------------------------------------------------------------- real installs and upgrades

THING = """from odoo import fields, models


class Thing(models.Model):
    _name = "x.thing"
    _description = "Thing"

    name = fields.Char(required=True)
    x_note = fields.Text()
    x_amount = fields.Char()
    x_state = fields.Selection([("new", "New"), ("done", "Done")])
    x_partner_id = fields.Many2one("res.partner")
{more}
    def x_label(self):
        return f"{{self.name}}!"


class Partner(models.Model):
    _inherit = "res.partner"

    x_level = fields.Char()
{partner}"""
TEST = """from odoo.tests import TransactionCase


class TestThing(TransactionCase):
    def test_ac1_label(self):
        \"\"\"AC-1\"\"\"
        self.assertEqual(self.env["x.thing"].create({"name": "a"%s}).%s(), "a!")
"""
DEP = """from odoo import models


class Thing(models.Model):
    _inherit = "x.thing"

    def x_shout(self):
        return self.x_label().upper()
"""
DEP_TEST = """from odoo.tests import TransactionCase


class TestShout(TransactionCase):
    def test_shout(self):
        self.assertEqual(self.env["x.thing"].create({"name": "a"}).x_shout(), "A!")
"""


def module(name, version, depends, model, test, **files):
    return {f"{name}/{k}": v for k, v in {
        "__manifest__.py": repr({"name": name, "version": f"{SERIES}.{version}", "license": "LGPL-3", "author": "T", "depends": depends}) + "\n",
        "__init__.py": "from . import models\n", "models/__init__.py": "from . import main\n", "models/main.py": model,
        "tests/__init__.py": "from . import test_main\n", "tests/test_main.py": test, **files}.items()}


def thing(version="1.0.0", more="", partner="", change=lambda t: t, test=TEST % ("", "x_label"), **files):
    return module("x_thing", version, ["base"], change(THING.format(more=more, partner=partner)), test, **files)


class Upgrades(unittest.TestCase):
    """main has these files; the run branch changes them; check.py judges."""

    def setUp(self):
        self.ws = os.path.realpath(tempfile.mkdtemp(prefix="regression-"))
        self.addCleanup(shutil.rmtree, self.ws, True)

    def git(self, *args):
        subprocess.run(["git", "-C", os.path.join(self.ws, "repo"), "-c", "user.name=t", "-c", "user.email=t@t.test", *args], check=True, capture_output=True)

    def put(self, files):
        repo = os.path.join(self.ws, "repo")
        for name in os.listdir(repo):
            if name != ".git":
                shutil.rmtree(os.path.join(repo, name))
        for name, text in files.items():
            full = os.path.join(repo, name)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write(text)

    def judge(self, main, change, spec="", here=False, **env):
        """The checks of the change, and how long they took."""
        os.makedirs(os.path.join(self.ws, "repo"))
        self.git("init", "-q", "-b", "main")
        self.put(main)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "main")
        self.git("checkout", "-q", "-b", "run")
        self.put({**main, **change})
        with open(os.path.join(self.ws, "ts.md"), "w", encoding="utf-8") as f:
            f.write(f"AC-1 it works\n\n{spec}\n")
        where = {} if here else {"ODOO_CHECK_URL": URL}
        started = time.monotonic()
        base = {k: v for k, v in os.environ.items() if not k.startswith("ODOO_CHECK_URL")}
        if here:                                             # in this container, so that a limit can be set for one test
            with open("/run/secrets/odoo_test_db_password", encoding="utf-8-sig") as f:
                base["PGPASSWORD"] = f.read().strip()
        p = subprocess.run([sys.executable, os.path.join(ADAPTER, "check.py"), "--repo", "repo", "--module", "x_thing", "--ts", "ts.md", "--base", "main",
                            "--report", "check.log"], cwd=self.ws, env={**base, **where, **env}, capture_output=True, text=True)
        self.assertTrue(p.stdout.strip(), p.stderr[-1500:])
        self.answer = json.loads(p.stdout.strip().splitlines()[-1])
        checks = self.answer["checks"]
        self.assertTrue(checks["install"]["ok"] and checks["tests"]["ok"], checks)
        with open(os.path.join(self.ws, "check.log"), encoding="utf-8") as f:
            self.log = f.read()
        print(f"  {self._testMethodName} {SERIES} {time.monotonic() - started:.0f}s", {k: checks.get(k) for k in regression.CHECKS}, file=sys.stderr, flush=True)
        return checks

    def fails(self, check, *parts):
        self.assertFalse(check["ok"], check)
        for part in parts:
            self.assertIn(part, check["summary"])

    def passes(self, check, *parts):
        self.assertTrue(check["ok"], check)
        for part in parts:
            self.assertIn(part, check["summary"])

    def test_a_new_module(self):
        c = self.judge({"docs/x.md": "x"}, thing(), "- Standard tests: none")
        self.passes(c["upgrade"], "a new module: nothing to upgrade")
        self.passes(c["dependents"], "a new module")
        self.passes(c["standard_tests"], "names none")
        self.assertNotIn("==========", self.log, "nothing more was installed for it")

    def test_b_clean_upgrade(self):
        c = self.judge(thing(), thing("1.1.0", more='    x_extra = fields.Integer(default=5, required=True)\n'))
        self.passes(c["upgrade"], "1.0.0 upgraded to", "1 test(s) pass on an upgraded database")
        self.assertNotIn("no test data", c["upgrade"]["summary"], "every field had a value, also the one on the standard model")
        self.passes(c["dependents"], "nothing of the client depends")
        for title in ("main's version", "test records in main's version", "the upgrade", "the data after the upgrade", "the upgrade, with tests"):
            self.assertIn(f"========== {title} ==========", self.log)

    def test_b2_tests_do_not_meet_the_test_records(self):
        """A right module whose test counts on an empty table is not blamed for the records the check made."""
        empty = TEST % ("", "x_label") + "\n    def test_empty(self):\n        self.assertFalse(self.env[\"x.thing\"].search([]))\n"
        c = self.judge(thing(test=empty), thing("1.1.0", test=empty))
        self.passes(c["upgrade"], "2 test(s) pass on an upgraded database")

    def test_b3_tests_that_need_a_new_database(self):
        """Something only a new installation gets: records marked noupdate stay as they were in an upgrade."""
        def record(text):
            return {"data/thing.xml": f'<odoo noupdate="1"><record id="x_one" model="x.thing"><field name="name">{text}</field></record></odoo>\n'}

        def files(version, text):
            test = TEST % ("", "x_label") + f"\n    def test_one(self):\n        self.assertEqual(self.env.ref(\"x_thing.x_one\").name, \"{text}\")\n"
            out = thing(version, test=test, **record(text))
            return {k: v.replace("'depends'", "'data': ['data/thing.xml'], 'depends'") if k.endswith("__manifest__.py") else v for k, v in out.items()}
        c = self.judge(files("1.0.0", "old"), files("1.1.0", "new"))
        self.fails(c["upgrade"], "pass on a new database and fail on the upgraded one", "TestThing.test_one")

    def test_c_a_type_the_data_does_not_fit(self):
        c = self.judge(thing(), thing("1.1.0", change=lambda t: t.replace("x_amount = fields.Char()", "x_amount = fields.Integer()")))
        self.fails(c["upgrade"], "the upgrade of main's version, with data in it, failed")
        self.passes(c["dependents"])

    def test_d_rules_the_old_data_breaks(self):
        unique = ('    _name_uniq = models.Constraint("unique(name)", "Once.")\n' if SERIES == "20.0" else
                  '    _sql_constraints = [("name_uniq", "unique(name)", "Once.")]\n')
        c = self.judge(thing(), thing("1.1.0", more='    x_must = fields.Char(required=True)\n' + unique, test=TEST % (', "x_must": "y"', "x_label"),
                                      change=lambda t: t.replace(', ("done", "Done")', "")))
        self.fails(c["upgrade"], "x.thing.x_must is required now", "x.thing.x_state", "'done'", "name_uniq")

    def test_e_a_field_that_disappears(self):
        without = lambda t: t.replace("    x_note = fields.Text()\n", "")       # noqa: E731
        c = self.judge(thing(), thing("1.1.0", change=without))
        self.fails(c["upgrade"], "x.thing.x_note is gone, and the data of")

    def test_f_a_field_removed_on_purpose(self):
        c = self.judge(thing(), thing("1.1.0", change=lambda t: t.replace("    x_note = fields.Text()\n", "")), "- Data removed on purpose: x.thing.x_note")
        self.passes(c["upgrade"], "removed on purpose, as the specification says: x.thing.x_note")

    def test_g_a_field_moved_by_a_script(self):
        script = "def migrate(cr, version):\n    cr.execute('ALTER TABLE x_thing RENAME COLUMN x_note TO x_remark')\n"
        c = self.judge(thing(), thing("1.1.0", change=lambda t: t.replace("x_note", "x_remark"), **{f"migrations/{SERIES}.1.1.0/pre-rename.py": script}))
        self.passes(c["upgrade"], "for the reviewer, a migration script takes care of: x.thing.x_note")

    def test_h_a_dependent_module_breaks(self):
        dep = module("x_dep", "1.0.0", ["x_thing"], DEP, DEP_TEST)
        rename = lambda t: t.replace("def x_label", "def x_text")      # noqa: E731
        c = self.judge({**thing(), **dep}, thing("1.1.0", change=rename, test=TEST % ("", "x_text")))
        self.passes(c["upgrade"])
        self.fails(c["dependents"], "x_dep", "TestShout.test_shout", "x_label")

    def test_i_a_dependent_that_failed_before(self):
        broken = DEP_TEST + "\n    def test_broken(self):\n        self.assertEqual(1, 2)\n"
        c = self.judge({**thing(), **module("x_dep", "1.0.0", ["x_thing"], DEP, broken)}, thing("1.1.0"))
        self.passes(c["dependents"], "1 test(s) pass after the upgrade", "failed before the change too, in x_dep: TestShout.test_broken")

    def test_j_standard_tests(self):
        break_it = ("\n    def _x_noop(self):\n        return None\n\n    def write(self, vals):\n        if vals.get(\"name\"):\n"
                    "            vals = dict(vals, name=vals[\"name\"] + \" x\")\n        return super().write(vals)\n"
                    "\n    def name_create(self, name):\n        return super().name_create(name + \" x\")\n")
        c = self.judge(thing(), thing("1.1.0", partner=break_it), "- Standard tests: /base:TestPartner")
        self.passes(c["upgrade"])
        self.fails(c["standard_tests"], "fail with the change and not without it", "TestPartner.")

    def test_k_standard_tests_pass(self):
        c = self.judge({"docs/x.md": "x"}, thing(), "- `Standard tests:` `/base:TestPartner`")
        self.passes(c["standard_tests"], "of standard Odoo pass with the change: /base:TestPartner")

    def test_l_a_standard_test_that_does_not_exist(self):
        c = self.judge({"docs/x.md": "x"}, thing(), "- Standard tests: /base:TestPartner, /base:TestNoSuch, /x_none:TestX")
        self.fails(c["standard_tests"], "2 of 3", "no test class TestNoSuch", "no standard module x_none")

    REFUSES = ("\n    def create(self, vals_list):\n        for vals in vals_list:\n            if not str(vals.get(\"name\")).startswith(\"OK\"):\n"
               "                raise ValueError(\"names start with OK\")\n        return super().create(vals_list)\n")

    def refusing(self, version, **files):
        change = lambda t: t.replace("    def x_label", self.REFUSES.replace("def create", "@api.model_create_multi\n    def create") + "\n    def x_label").replace(        # noqa: E731
            "from odoo import fields", "from odoo import api, fields")
        test = (TEST % ("", "x_label")).replace('{"name": "a"}', '{"name": "OK"}').replace('"a!"', '"OK!"')
        return thing(version, change=change, test=test, **files)

    def test_m_no_test_record_is_no_pass(self):
        c = self.judge(self.refusing("1.0.0"), self.refusing("1.1.0"))
        self.fails(c["upgrade"], "no test record could be made for x.thing", "names start with OK", "tests/upgrade_data.py")

    def test_n_the_module_brings_its_own_records(self):
        data = 'def prepare(env):\n    env["x.thing"].create({"name": "OK 1", "x_note": "n", "x_amount": "1", "x_state": "new"})\n'
        c = self.judge(self.refusing("1.0.0"), self.refusing("1.1.0", **{"tests/upgrade_data.py": data}))
        self.passes(c["upgrade"])

    def test_o_its_own_records_that_fail(self):
        c = self.judge(thing(), thing("1.1.0", **{"tests/upgrade_data.py": 'def prepare(env):\n    env["x.none"].create({})\n'}))
        self.fails(c["upgrade"], "tests/upgrade_data.py failed in the old version", "x.none")

    @unittest.skipIf(SERIES != "20.0", "the limits are set for one check, which needs an Odoo in this container")
    def test_p_time_limits(self):
        slow = "import time\n\n\ndef migrate(cr, version):\n    time.sleep(600)\n"
        c = self.judge(thing(), thing("1.1.0", **{f"migrations/{SERIES}.1.1.0/post-slow.py": slow}), "- Standard tests: /base:TestPartner", here=True,
                       CHECK_UPGRADE_TIMEOUT="50", CHECK_STANDARD_TIMEOUT="5")
        self.fails(c["upgrade"], "the upgrade check took longer than 50 seconds and was stopped")
        self.fails(c["standard_tests"], "the standard tests took longer than 5 seconds and was stopped")

    def test_q_main_does_not_install(self):
        c = self.judge(thing(change=lambda t: t + "\n    x_bad = fields.Many2one('x.no.such')\n    _order = 'nope('\n") | {
            "x_thing/__init__.py": "from . import models\nfrom . import nothing\n"}, thing("1.1.0"))
        self.fails(c["upgrade"], "main's version does not install, so the upgrade could not be tried")


if __name__ == "__main__":
    unittest.main(verbosity=2)
