"""
Fast tests of the Gate 2 lint (adapters/odoo/lint/lint.py), with the real tools of the image (seconds; no Odoo, no network, no cost).
They run once per Odoo version, each in its own sandbox image:

    docker run --rm --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_lint.py
    docker run --rm --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/odoo-check-16:dev /t/test_lint.py
"""
import hashlib
import importlib.util
import os
import re
import shutil
import sys
import tempfile
import unittest
from unittest import mock

RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADAPTER = next(p for p in (os.path.join(RUNNER, "adapters", "odoo"), os.path.join(os.path.dirname(RUNNER), "adapters", "odoo"))
               if os.path.isdir(p))


def load(name, *path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ADAPTER, *path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


lint = load("lint", "lint", "lint.py")               # check.py imports this same one, so a patch here holds there too
check = load("gate2_check", "check.py")
SERIES = check.ODOO_SERIES
NEW = SERIES != "16.0"
TRANSLATE = "self.env._" if NEW else "_"
CLEAN = f'''import logging

from odoo import {"" if NEW else "_, "}api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class Thing(models.Model):
    _name = "x.thing"
    _description = "Thing"

    name = fields.Char(required=True)
    total = fields.Float(compute="_compute_total")

    @api.depends("name")
    def _compute_total(self):
        for thing in self:
            thing.total = len(thing.name or "")

    def find(self, name):
        if not name:
            raise UserError({TRANSLATE}("Give a name"))
        self.env.cr.execute("SELECT id FROM x_thing WHERE name = %s", (name,))
        return self.env.cr.fetchall()
'''
VIEW = '''<?xml version="1.0" encoding="UTF-8" ?>
<odoo>
    <record id="x_thing_view_form" model="ir.ui.view">
        <field name="name">x.thing.form</field>
        <field name="model">x.thing</field>
        <field name="arch" type="xml">
            <form><field name="name" /></form>
        </field>
    </record>
</odoo>
'''


class Lint(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="lint-test-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.repo = self.module("repo")

    def write(self, *path, text):
        path = os.path.join(self.dir, *path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def module(self, root):
        self.write(root, "x_mod", "__manifest__.py", text=(
            f'{{\n    "name": "Thing",\n    "version": "{SERIES}.1.0.0",\n    "license": "LGPL-3",\n    "author": "Us",\n'
            '    "description": "What it is for",\n    "depends": ["base"],\n    "data": ["views/thing.xml"],\n}\n'))
        self.write(root, "x_mod", "__init__.py", text="from . import models\n")
        self.write(root, "x_mod", "models", "__init__.py", text="from . import thing\n")
        self.write(root, "x_mod", "models", "thing.py", text=CLEAN)
        self.write(root, "x_mod", "views", "thing.xml", text=VIEW)
        return os.path.join(self.dir, root)

    def judge(self, base=""):
        return lint.judge(self.repo, "x_mod", SERIES, base)

    def method(self, body, root="repo"):
        """The clean model with one more method."""
        self.write(root, "x_mod", "models", "thing.py", text=CLEAN + "\n    def more(self, name):\n" + "".join(
            f"        {line}\n" for line in body.splitlines()))

    def check(self, **manifest):
        return check.lint_check(os.path.join(self.repo, "x_mod"), {"data": ["views/thing.xml"], **manifest})

    def test_good_module(self):
        self.assertEqual(self.judge(), {"problems": [], "suggestions": [], "switched_off": [], "older": 0})
        result, installable, facts = self.check()
        self.assertTrue(result["ok"] and installable, result)
        self.assertIn(f"no rule of OCA for Odoo {SERIES} broken", result["summary"])
        self.assertEqual(facts["problems"], [])

    def test_each_kind_of_mistake(self):
        cases = {"sql-injection": "self.env.cr.execute(\"SELECT id FROM x_thing WHERE name = '%s'\" % name)",
                 "F821": "return undefined_thing", "F841": "unused = name", "print-used": "print(name)",
                 "eval-used": "return eval(name)", "S602": "import subprocess\nsubprocess.run(name, shell=True)",
                 "S501": "import requests\nrequests.get(name, verify=False, timeout=5)", "S301": "import pickle\nreturn pickle.loads(name)",
                 "external-request-timeout": "import requests\nrequests.get(name)", "translation-required": "raise UserError('No')",
                 "except-pass": "try:\n    self.find(name)\nexcept Exception:\n    pass", "E722": "try:\n    return self.find(name)\nexcept:\n    return 1",
                 "C901": "\n".join(f"if name == '{i}':\n    return {i}" for i in range(20)),
                 "invalid-commit": "self.env.cr.commit()"}
        text, lines = CLEAN, {}
        for n, (rule, body) in enumerate(cases.items()):
            first = text.count("\n") + 2
            text += f"\n    def case_{n}(self, name):\n" + "".join(f"        {line}\n" for line in body.splitlines())
            lines[rule] = range(first, text.count("\n") + 1)
        self.write("repo", "x_mod", "models", "thing.py", text=text)
        found = self.judge()["problems"]
        for rule, where in lines.items():
            with self.subTest(rule):
                self.assertTrue([n for n in where if any(p.startswith(f"models/thing.py line {n}: ") and p.endswith(f"({rule})") for p in found)],
                                found)

    def test_xml_and_translations(self):
        record = '<record id="a" model="res.partner"><field name="name">a</field></record>'
        self.write("repo", "x_mod", "views", "thing.xml", text=VIEW.replace("</odoo>", record + "\n" + record + "\n</odoo>"))
        found = self.judge()["problems"]
        self.assertTrue([p for p in found if p.startswith("views/thing.xml line 10: ") and p.endswith("(xml-duplicate-record-id)")], found)
        self.assertNotIn(self.dir.strip("/"), "".join(found))
        self.write("repo", "x_mod", "views", "thing.xml", text=VIEW)
        self.write("repo", "x_mod", "i18n", "de.po", text=(
            'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\n#. module: x_mod\n#. odoo-python\n'
            '#: code:addons/x_mod/models/thing.py:0\nmsgid "Hello %s"\nmsgstr "Hallo %s"\n\n#. module: x_mod\n#. odoo-python\n'
            '#: code:addons/x_mod/models/thing.py:0\nmsgid "Hello %s"\nmsgstr "Hallo"\n'))
        self.assertIn("(po-", "".join(self.judge()["problems"]))

    def test_style_never_fails(self):
        self.method("return {'a': '%s' % name, 'b': '" + "x" * 90 + "'}")
        found = self.judge()
        self.assertEqual(found["problems"], [])
        self.assertTrue(found["suggestions"])
        result, _, facts = self.check()
        self.assertTrue(result["ok"])
        self.assertIn("style suggestion(s)", result["summary"])
        self.assertEqual(facts["style_suggestions"], len(found["suggestions"]))

    def test_rules_newer_than_the_version(self):
        self.method("for x in name:\n    self.filtered(lambda t: t.name == x)")
        self.assertEqual(any("(B023)" in p for p in self.judge()["problems"]), NEW)
        self.assertEqual(any("(B023)" in p for p in self.judge()["suggestions"]), not NEW)

    def test_only_what_the_change_adds(self):
        base = self.module("base")
        self.method("print(name)", root="base")
        self.method("x = 1\nprint(name, x)")
        self.assertEqual(self.judge(base)["problems"], [])
        self.assertEqual(self.judge(base)["older"], 1)
        self.method("print(name)\nprint(name)")
        self.assertEqual(len(self.judge(base)["problems"]), 1)
        self.write("base", "x_mod", "models", "thing.py", text="def broken(:\n")        # nothing to compare with: everything counts
        self.assertEqual(len(self.judge(base)["problems"]), 2)

    def test_one_rule_switched_off_is_shown(self):
        for comment, rule in (("# pylint: disable=print-used", "print-used"), ("# pylint:disable=W8116", "W8116"),
                              ("# pylint: disable=print-used, eval-used", "print-used, eval-used"),
                              ("# noqa: B006 all of them on purpose", "B006"), ("# noqa: S602, S605 the command is fixed", "S602, S605"),
                              ("# ruff: noqa: F401", "F401"), ("# ruff: disable[F401]", "F401")):
            with self.subTest(comment):
                self.method(f"return name  {comment}")
                self.assertEqual([(f.kind, f.rule) for f in lint.switched_off(self.repo, "x_mod")], [("off", rule)])
        self.method("print(name)  # pylint: disable=print-used")
        result, _, facts = self.check()
        self.assertTrue(result["ok"])
        self.assertIn("switched off by a comment: print-used (models/thing.py line 28)", result["summary"])
        self.assertEqual(len(facts["switched_off"]), 1)

    def test_all_rules_switched_off_is_a_problem(self):
        for comment in ("# noqa", "# NOQA", "# ruff: noqa", "# flake8: noqa", "# pylint: disable=all", "# pylint: skip-file", "# pylint: disable=W",
                        "# pylint: disable=print-used,all", "# pylint: disable=odoolint", "# noqa: E", "# because # noqa"):
            with self.subTest(comment):
                self.method(f"return name  {comment}")
                self.assertIn(("problem", "all-rules-off"), [(f.kind, f.rule) for f in lint.switched_off(self.repo, "x_mod")])
        self.assertIn("(all-rules-off)", "".join(self.judge()["problems"]))
        self.method('return "# noqa"')                                        # a text is not a comment
        self.assertEqual(self.judge()["problems"], [])
        self.write("repo", "x_mod", "views", "thing.xml", text=VIEW.replace("<odoo>", "<odoo>\n<!-- oca-hooks:disable=all -->"))
        self.assertIn("views/thing.xml line 3: This comment turns off many", "".join(self.judge()["problems"]))

    def test_settings_of_the_repository_do_not_count(self):
        """A pylintrc can even start a program (init-hook)."""
        ran = os.path.join(self.dir, "ran")
        for folder in (("repo",), ("repo", "x_mod")):
            for name in (".pylintrc", "pylintrc"):
                self.write(*folder, name, text=f"[MASTER]\ninit-hook=open({ran!r}, 'w')\ndisable=all\n")
            self.write(*folder, "ruff.toml", text='lint.select = []\nexclude = ["*"]\n')
            self.write(*folder, "pyproject.toml", text='[tool.ruff]\nexclude = ["*"]\n[tool.pylint.main]\ndisable = ["all"]\n')
            self.write(*folder, "setup.cfg", text="[pylint]\ndisable=all\n")
            self.write(*folder, ".oca_hooks.cfg", text="[MESSAGES_CONTROL]\ndisable=xml-duplicate-record-id\n")
        self.method("print(undefined_thing)")
        record = '<record id="a" model="res.partner"><field name="name">a</field></record>'
        self.write("repo", "x_mod", "views", "thing.xml", text=VIEW.replace("</odoo>", record + "\n" + record + "\n</odoo>"))
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.repo)
        found = "".join(self.judge()["problems"])
        for rule in ("(F821)", "(print-used)", "(xml-duplicate-record-id)"):
            self.assertIn(rule, found)
        self.assertFalse(os.path.exists(ran))

    def test_no_file_is_left_out(self):
        """Upgrade scripts are in folders without __init__.py; ignore files and the tools' own exceptions hide nothing."""
        body = 'def migrate(cr, version):\n    print(undefined_thing)\n'
        places = (f"migrations/{SERIES}.1.0.0/pre-migrate.py", f"migrations/{SERIES}.1.0.0/post-migrate.py", "build/__init__.py", "CVS/__init__.py",
                  "ignored.py", "tests/__init__.py", ".hidden/a.py")
        for place in places:
            self.write("repo", "x_mod", *place.split("/"), text=body)
        for name in (".gitignore", ".ignore", ".ruffignore"):
            self.write("repo", name, text="*\n")
            self.write("repo", "x_mod", name, text="*\n")
        found = self.judge()["problems"]
        for place in places:
            for rule in ("F821", "print-used"):
                self.assertEqual(len([p for p in found if p.startswith(f"{place} line 2: ") and p.endswith(f"({rule})")]), 1, (place, rule, found))

    def test_every_rule_is_known_to_the_tool(self):
        """A name the tool does not know would be left out in silence."""
        rules = set(lint.MANDATORY[SERIES].split()) | set(lint.BROKEN.split(","))
        _, out, _ = lint.run("pylint", [f"--rcfile={os.devnull}", "--load-plugins=pylint_odoo", "--disable=all", f"--enable={','.join(rules)}",
                                        "--list-msgs-enabled"], self.dir, self.dir)
        self.assertEqual(rules - set(re.findall(r"^  ([\w-]+) \(", out.split("Disabled messages")[0], re.M)), set())

    def test_nothing_is_changed(self):
        self.method("import os, sys\nprint('%s' % name)")
        def state():
            return {os.path.join(r, n): hashlib.sha256(open(os.path.join(r, n), "rb").read()).hexdigest()
                    for r, _, ns in os.walk(self.repo) for n in ns}
        before = state()
        self.assertTrue(self.judge()["problems"])
        self.assertEqual(state(), before)

    def test_a_tool_that_does_not_work_never_passes(self):
        real = lint.run
        answers = {"no tools": None, "pylint crashed": ("pylint", (32, "", "Traceback")), "pylint said nothing": ("pylint", (0, "", "")),
                   "ruff crashed": ("ruff", (2, "", "panic")), "hooks crashed": ("module", (1, "", "Traceback")),
                   "hooks warned": ("module", (0, "", "Traceback")), "hooks killed": ("module", (-9, "", ""))}
        for name, answer in answers.items():
            fake = lambda tool, *a, an=answer: an[1] if tool == an[0] else real(tool, *a)      # noqa: E731
            patch = mock.patch.object(lint, "run", fake) if answer else mock.patch.object(lint, "TOOLS", "/nowhere")
            with self.subTest(name), patch:
                result, installable, _ = self.check()
                self.assertFalse(result["ok"])
                self.assertTrue(installable)
                self.assertIn("the lint could not run", result["summary"])
        with mock.patch.object(lint, "TIMEOUT", 0.01):
            self.assertIn("ran past", self.check()[0]["summary"])
        with self.assertRaises(lint.LintFailed):
            lint.judge(self.repo, "x_mod", "99.0")

    def test_versions(self):
        self.assertRegex(lint.versions(), r"^pylint-odoo [\d.]+, ruff [\d.]+, oca-odoo-pre-commit-hooks [\d.]+$")
        with mock.patch.object(lint, "TOOLS", "/nowhere"), self.assertRaises(lint.LintFailed):
            lint.versions()

    def test_what_odoo_cannot_read_stops_the_install(self):
        self.write("repo", "x_mod", "models", "thing.py", text="def f(:\n")
        result, installable, facts = self.check()
        self.assertFalse(result["ok"] or installable)
        self.assertIn("models/thing.py line 1", result["summary"])
        self.assertEqual(len(facts["problems"]), 1)
        self.method("return name")
        result, installable, _ = self.check(data=["views/other.xml"])
        self.assertFalse(result["ok"] or installable)
        os.symlink("nowhere.py", os.path.join(self.repo, "x_mod", "gone.py"))
        self.assertIn("gone.py: cannot be read", self.check()[0]["summary"])

    def test_many_problems_stay_readable(self):
        self.method("\n".join(["print(name)"] * 100))
        result, installable, facts = self.check()
        self.assertTrue(installable)
        self.assertTrue(result["summary"].startswith("100 problem(s): models/thing.py line 28: "), result)
        self.assertIn("and 96 more", result["summary"])
        self.assertEqual((len(facts["problems"]), facts["more_problems"]), (check.MAX_LINT_LINES, 100 - check.MAX_LINT_LINES))


if __name__ == "__main__":
    unittest.main(verbosity=2)
