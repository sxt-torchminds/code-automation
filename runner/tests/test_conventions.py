"""
Tests of the Gate 2 conventions check (adapters/odoo/conventions.py), inside the runner (runner/README.md, "Tests").
Small modules, good and bad, per Odoo version; what counts as changed; and a selection of Odoo's own modules, which
must pass the version rules. No database, no agent, no network.
"""
import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADAPTER = os.path.join(RUNNER, "adapters", "odoo")
if not os.path.isdir(ADAPTER):                                      # running from the repository, not the image
    ADAPTER = os.path.join(os.path.dirname(RUNNER), "adapters", "odoo")
sys.dont_write_bytecode = True
sys.path.insert(0, ADAPTER)
import conventions  # noqa: E402

SOURCES = {"20.0": "/usr/lib/python3/dist-packages/odoo/addons", "16.0": "/opt/odoo/16.0/odoo/addons"}
MODEL = '''from odoo import api, fields, models
from odoo.exceptions import UserError


class Thing(models.Model):
    _name = "x.thing"
    _description = "Thing"

    partner_id = fields.Many2one("res.partner")
    %(field)s

    @api.model_create_multi
    def create(self, vals_list):
        return super().create(vals_list)


class ResPartner(models.Model):
    _inherit = "res.partner"

    def unlink(self):
        """Never self._cr or name_get() here; group_operator= is only mentioned."""
        raise UserError(%(message)s)

    def x_total(self):
        # cr.commit() would be wrong; so would attrs=
        self.env.cr.execute("SELECT count(*) FROM x_thing WHERE partner_id = %%s", (self.id,))
        return self.env.cr.fetchone()[0]
'''
GOOD = {
    "20.0": {
        "models/thing.py": MODEL % {"field": '_name_uniq = models.Constraint("UNIQUE(partner_id)", "Only one.")',
                                    "message": 'self.env._("Keep %s.", self.name)'},
        "security/ir.access.csv": "id,name,model_id,group_id/id,operation,domain\n"
                                  "a,a,x.thing,base.group_user,crud,\nb,b,x.thing,,crud,\"[('id', '!=', 0)]\"\n",
        "views/thing_views.xml": """<odoo>
  <record id="x_thing_view_list" model="ir.ui.view"><field name="name">x.thing.view.list</field>
    <field name="model">x.thing</field>
    <field name="arch" type="xml"><list><field name="partner_id" invisible="id == 3"/></list></field></record>
  <record id="x_thing_action" model="ir.actions.act_window"><field name="name">Things</field>
    <field name="res_model">x.thing</field><field name="view_mode">list,form</field></record>
</odoo>"""},
    "16.0": {
        "models/thing.py": ("from odoo import _\n" + MODEL) % {
            "field": '_sql_constraints = [("u", "unique(partner_id)", "Only one.")]',
            "message": '_("Keep %s.", self.name)'},
        "security/ir.model.access.csv": "id,name,model_id:id,group_id:id,perm_read,perm_write,perm_create,perm_unlink\n"
                                        "a,a,model_x_thing,base.group_user,1,1,1,1\n",
        "views/thing_views.xml": """<odoo>
  <record id="x_thing_view_tree" model="ir.ui.view"><field name="name">x.thing.view.tree</field>
    <field name="model">x.thing</field>
    <field name="arch" type="xml"><tree><field name="partner_id" attrs="{'readonly': [('id', '=', 3)]}"
      invisible="context.get('hide')"/></tree></field></record>
  <record id="x_thing_view_kanban" model="ir.ui.view"><field name="name">x.thing.view.kanban</field>
    <field name="model">x.thing</field><field name="arch" type="xml"><kanban><templates><t t-name="kanban-box">
      <div required="a == b"/></t></templates></kanban></field></record>
</odoo>"""}}
# The standard way an Odoo 16 report creates its view: names, not values, in the SQL
REPORT = '''from odoo import fields, models, tools


class Report(models.Model):
    _name = "x.thing"
    _description = "Report"
    _auto = False

    amount = fields.Float(readonly=True)

    def init(self):
        tools.drop_view_if_exists(self.env.cr, self._table)
        self.env.cr.execute("CREATE VIEW %s AS (%s)" % (self._table, self._query()))
'''


class Conventions(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="conventions-")
        self.addCleanup(shutil.rmtree, self.repo)
        self.path = os.path.join(self.repo, "x_thing")

    def write(self, files):
        """Writes files into the module folder."""
        for rel, text in files.items():
            full = os.path.join(self.path, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write(text)

    def module(self, series, **changes):
        """The good module of that version, with files replaced, added, or (None) left out."""
        files = {"__init__.py": "from . import models\n", "models/__init__.py": "from . import thing\n",
                 "tests/__init__.py": "from . import test_thing\n", "tests/test_thing.py": "", **GOOD[series], **changes}
        files = {k: v for k, v in files.items() if v is not None}
        shutil.rmtree(self.path, ignore_errors=True)
        manifest = {"name": "Thing", "version": series + ".1.0.0", "license": "LGPL-3", "depends": ["base"],
                    "data": sorted(f for f in files if f.startswith(("security/", "views/")))}
        self.write({"__manifest__.py": repr(manifest), **files})
        return manifest

    def found(self, series, manifest, base=""):
        items = conventions.run(self.path, series, manifest, self.repo if base else "", "x_thing", base)
        self.items = items
        return sorted({i["rule"] for i in items if i["severity"] != "MINOR"})

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_good_modules_pass(self):
        for series in GOOD:
            with self.subTest(series):
                self.assertEqual(self.found(series, self.module(series)), [], self.items)
                self.assertTrue(conventions.summary(self.items)[0])

    def test_each_broken_rule_is_found(self):
        view = GOOD["20.0"]["views/thing_views.xml"]
        method = "\n    def x_bad(self):\n        "
        cases = [
            ("20.0", "models/thing.py", "\n    def name_get(self):\n        return []\n", "V20-01"),
            ("20.0", "models/thing.py", method + "return self.read_group([], fields=['id'], groupby=['id'])\n", "V20-02"),
            ("20.0", "models/thing.py", "\n    total = fields.Float(group_operator='sum')\n", "V20-03"),
            ("20.0", "models/thing.py", "\n    _sql_constraints = []\n", "V20-04"),
            ("20.0", "models/thing.py", method + "return self._context\n", "V20-05"),
            ("20.0", "models/thing.py", "\nfrom odoo.osv import expression\n", "V20-06"),
            ("20.0", "models/thing.py", method + "self.check_access_rights('read')\n", "V20-08"),
            ("20.0", "models/thing.py", method + "return {'view_mode': 'tree,form'}\n", "V20-11"),
            ("20.0", "models/thing.py", method + "return self.env.user.groups_id\n", "V20-12"),
            ("20.0", "models/thing.py", method + "self.env['ir.config_parameter'].sudo().get_param('a')\n", "V20-13"),
            ("20.0", "models/thing.py", method + "self.env.cr.commit()  # commit-justified: I say so\n", "P02"),
            ("20.0", "models/thing.py", "\n    api_key = 'sk4711abcdef'\n", "P03"),
            ("20.0", "models/thing.py", "\nURL = 'https://bob:hunter2@example.com/x'\n", "P03"),
            ("20.0", "models/thing.py", method + "raise UserError(self.env._(f'No {self.id}'))\n", "P04"),
            ("20.0", "models/thing.py", "\n    def create(self, vals):\n        return super().create(vals)\n", "P09"),
            ("20.0", "models/thing.py", "\n    def write(self, vals):\n        return True\n", "P10"),
            ("20.0", "models/thing.py", method + "self.env.cr.execute(\"SELECT 1 WHERE 'a' = '%s'\" % self.name)\n", "P12"),
            ("20.0", "models/thing.py", method + "self.env.cr.execute(f\"SELECT 1 WHERE 'a' = '{self.name}'\")\n", "P12"),
            ("16.0", "models/thing.py", method + "raise UserError(self.env._('No'))\n", "V16-01"),
            ("16.0", "models/thing.py", "\n    _u = models.Constraint('UNIQUE(id)', 'x')\n", "V16-02"),
            ("16.0", "models/thing.py", "\n    total = fields.Float(aggregator='sum')\n", "V16-03"),
            ("16.0", "models/thing.py", "\nfrom odoo.fields import Domain\n", "V16-06"),
            ("16.0", "models/thing.py", method + "self.check_access('read')\n", "V16-07"),
        ]
        for series, rel, extra, rule in cases:
            with self.subTest(rule=rule, extra=extra.strip()):
                self.assertEqual(self.found(series, self.module(series, **{rel: GOOD[series][rel] + extra})), [rule], self.items)
        replaced = [
            ("20.0", {"views/thing_views.xml": view.replace("<list>", "<tree>").replace("</list>", "</tree>")}, "X02"),
            ("20.0", {"views/thing_views.xml": view.replace('invisible="id == 3"', 'attrs="{}"')}, "X02"),
            ("20.0", {"views/thing_views.xml": view.replace("list,form", "tree,form")}, "X02"),
            ("16.0", {"views/thing_views.xml": GOOD["16.0"]["views/thing_views.xml"].replace("context.get('hide')", "id == 3")}, "X02"),
            ("16.0", {"views/thing_views.xml": view.replace(' invisible="id == 3"', "")}, "X02"),
            ("20.0", {"security/ir.access.csv": "id,name,model_id,group_id/id,operation,domain\na,a,x.thing,,crud,[]\n"}, "S01"),
            ("20.0", {"security/ir.access.csv": GOOD["20.0"]["security/ir.access.csv"].replace("crud", "rw")}, "S03"),
            ("16.0", {"security/ir.model.access.csv": None}, "S01"),
            ("20.0", {"tests/__init__.py": ""}, "T01"),
            ("20.0", {"models/other.py": ""}, "P13"),
        ]
        for series, files, rule in replaced:
            with self.subTest(rule=rule, files=list(files)):
                self.assertEqual(self.found(series, self.module(series, **files)), [rule], self.items)
        both = self.module("20.0", **{"security/ir.model.access.csv": GOOD["16.0"]["security/ir.model.access.csv"]})
        self.assertEqual(self.found("20.0", both), ["S02"])
        both["data"].remove("security/ir.model.access.csv")
        self.assertEqual(self.found("20.0", both), ["M04", "S02"])

    def test_correct_code_that_looks_wrong(self):
        self.assertEqual(self.found("16.0", self.module("16.0", **{"models/thing.py": REPORT})), [], self.items)
        ok = ("\n    password = fields.Char('Password')\n    token = 'access_token'\n"
              "\n    def x_ok(self):\n        self.env['ir.cron']._commit_progress(1)\n"
              "        self.message.get_param('charset')\n        return self._read_group([], ['id'], ['id:count'])\n")
        self.assertEqual(self.found("20.0", self.module("20.0", **{
            "models/thing.py": GOOD["20.0"]["models/thing.py"] + ok})), [], self.items)

    def test_only_the_change_counts(self):
        old = GOOD["20.0"]["models/thing.py"] + "\n    def write(self, vals):\n        x = 1\n        return super().write(vals)\n" \
            + "\n    def x_old(self):\n        self.env.cr.commit()\n        return 1\n"
        manifest = self.module("20.0", **{"models/thing.py": old})
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "start")
        base = self.git("rev-parse", "HEAD")
        self.assertEqual(self.found("20.0", manifest, base), [], "nothing changed")
        self.assertEqual(self.found("20.0", manifest), ["P02"], "without a base, the whole module counts")
        path = "models/thing.py"
        self.write({path: old + "        # a new last line\n"})
        self.assertEqual(self.found("20.0", manifest, base), [], "the old commit() is not this change's")
        self.write({path: old.replace("        self.env.cr.commit()", "        self.env.cr.commit()  # moved")})
        self.assertEqual(self.found("20.0", manifest, base), ["P02"], "the line was changed")
        self.write({path: old.replace("        return super().write(vals)\n", "")})
        self.assertEqual(self.found("20.0", manifest, base), ["P10"], "removing super() counts, though no line was added")
        self.write({path: old, "models/new.py": "x = 1\n"})
        self.assertEqual(self.found("20.0", manifest, base), ["P13"], "a new file, not yet known to git")
        os.remove(os.path.join(self.path, "models/new.py"))
        self.write({"security/ir.access.csv": "id,name,model_id,group_id/id,operation,domain\n"})
        self.assertEqual(self.found("20.0", manifest, base), ["S01"], "taking the access rights away counts for an old model")

    def test_summary_is_short_and_shows_no_secret(self):
        extra = "\n    api_key = 'sk4711abcdef'\n" + "".join(
            f"\n    def x_{n}(self):\n        self.env.cr.commit()\n" for n in range(40))
        self.found("20.0", self.module("20.0", **{"models/thing.py": GOOD["20.0"]["models/thing.py"] + extra}))
        ok, text = conventions.summary(self.items)
        self.assertFalse(ok)
        self.assertLess(len(text), 1000)
        self.assertIn("41 broken rule(s)", text)
        self.assertRegex(text, r"and \d+ more$")
        self.assertNotIn("sk4711abcdef", text + json.dumps(self.items))
        self.assertNotIn("|", text, "it goes into a Markdown table")

    def test_check_py_reports_it(self):
        """Through check.py itself, as the sandbox starts it (python3 -I), without installing."""
        self.module("20.0", **{"models/thing.py": GOOD["20.0"]["models/thing.py"] + "\n    api_key = 'sk4711abcdef'\n"})
        self.git("init", "-q", "-b", "main")
        env = {k: v for k, v in os.environ.items() if not k.startswith("ODOO_CHECK_URL")}
        p = subprocess.run([sys.executable, "-I", os.path.join(ADAPTER, "check.py"), "--repo", "repo", "--module", "x_thing",
                            "--skip-install"], cwd=self.linked(), env={**env, "ODOO_SERIES": "20.0"}, capture_output=True, text=True)
        out = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertEqual((p.returncode, out["ok"], out["checks"]["conventions"]["ok"]), (1, False, False))
        self.assertIn("[P03]", out["checks"]["conventions"]["summary"])
        self.assertEqual([i["rule"] for i in out["conventions"] if i["severity"] == "CRITICAL"], ["P03"])
        self.assertTrue(out["checks"]["lint"]["ok"])

    def linked(self):
        folder = tempfile.mkdtemp(prefix="conventions-ws-")
        self.addCleanup(shutil.rmtree, folder)
        os.symlink(self.repo, os.path.join(folder, "repo"))
        return folder

    def test_odoo_itself_passes_the_version_rules(self):
        for series, source in SOURCES.items():
            for name in ("sale", "purchase", "stock", "project", "crm", "hr_expense", "hr_timesheet", "fleet", "product", "mrp"):
                path = os.path.join(source, name)
                if not os.path.isdir(path):
                    continue
                with self.subTest(series=series, module=name):
                    with open(os.path.join(path, "__manifest__.py"), encoding="utf-8") as f:
                        manifest = ast.literal_eval(f.read())
                    wrong = [i for i in conventions.run(path, series, manifest)
                             if i["severity"] != "MINOR" and i["rule"][0] in "VXST"]
                    self.assertEqual(wrong, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
