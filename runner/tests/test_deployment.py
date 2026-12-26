"""
Unit tests for what the runner says about bringing a change to production (deployment.py), and for the parts below the as-built spec in the
client's memory. Needs no Odoo and no network (seconds):

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_deployment.py
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.environ.get("RUNNER_DIR") or os.path.dirname(HERE))
import deployment  # noqa: E402

GROUPS = """<?xml version="1.0" encoding="utf-8"?>
<odoo><data noupdate="1">
  <record id="x_limit_group_user" model="res.groups"><field name="name">Credit *user*</field></record>
  <record id="x_limit.group_manager" model="res.groups"><field name="name">Credit
      manager</field></record>
  <record id="base.group_user" model="res.groups"><field name="implied_ids" eval="[(4, ref('x_limit_group_user'))]"/></record>
  <record id="rule" model="ir.rule"><field name="name">Not a group</field></record>
</data></odoo>"""


def module(version="20.0.1.0.0", files=None, **manifest):
    files = files or {}
    data = {"name": "Limit", "version": version, "data": [n for n in files if n.endswith((".xml", ".csv"))], **manifest}
    files = {**files, "__manifest__.py": repr(data)}
    return deployment.look("x_limit", files, files.get)


class Look(unittest.TestCase):
    def test_what_is_read(self):
        found = module(files={"security/groups.xml": GROUPS, "migrations/20.0.1.0.0/post-x.py": "", "migrations/README.md": ""},
                       external_dependencies={"python": ["phonenumbers"], "bin": ["wkhtmltopdf"]})
        self.assertEqual(found, {"version": "20.0.1.0.0", "python": ["phonenumbers"], "programs": ["wkhtmltopdf"], "scripts": ["20.0.1.0.0"],
                                 "groups": {"x_limit.x_limit_group_user": "Credit user", "x_limit.group_manager": "Credit manager"}})

    def test_groups_in_a_csv_file(self):
        found = module(files={"security/res.groups.csv": 'id,name\ngroup_a,"Group, A"\n', "security/ir.model.access.csv": "id,name\na,b\n"})
        self.assertEqual(found["groups"], {"x_limit.group_a": "Group, A"})

    def test_only_files_the_module_loads(self):
        files = {"__manifest__.py": repr({"version": "1", "data": ["security/gone.xml"]}), "demo/groups.xml": GROUPS}
        self.assertEqual(deployment.look("x_limit", files, files.get)["groups"], {})

    def test_odd_modules_never_stop_the_stage(self):
        self.assertIsNone(deployment.look("x_limit", {}, {}.get), "no manifest: the module is not there")
        for text in ("", "import os", "[1]", "{'a': f()}", "{" * 5000):
            self.assertIsNone(deployment.look("x_limit", {"__manifest__.py": text}, {"__manifest__.py": text}.get), text[:20])
        odd = module(files={"a.xml": "<odoo><record", "b.xml": "<!DOCTYPE x [<!ENTITY a 'b'>]><odoo>&a;</odoo>", "res.groups.csv": "\0"},
                     external_dependencies=["x"])
        self.assertEqual((odd["groups"], odd["python"]), ({}, []))
        self.assertEqual(module(data=None, external_dependencies={"python": "x"}, version=None)["version"], "")


class Text(unittest.TestCase):
    def test_a_new_module(self):
        text = deployment.markdown("x_limit", module(files={"security/groups.xml": GROUPS}, external_dependencies={"python": ["phonenumbers"]}), None, True)
        self.assertIn("- **Module:** `x_limit`, version 20.0.1.0.0", text)
        self.assertIn("**Install:** the module is new", text)
        self.assertIn("**New Python packages:** `phonenumbers`", text)
        self.assertIn("**New user groups:** Credit user (`x_limit.x_limit_group_user`), Credit manager (`x_limit.group_manager`)", text)
        self.assertNotIn("OCA", text)
        self.assertNotIn("Enterprise", text)

    def test_an_upgrade_names_only_what_is_new(self):
        was = module(files={"security/groups.xml": GROUPS, "migrations/20.0.1.0.0/a.py": ""}, external_dependencies={"python": ["phonenumbers"]})
        now = module("20.0.1.1.0", files={"security/groups.xml": GROUPS.replace("group_manager", "group_boss"), "migrations/20.0.1.0.0/a.py": "",
                                          "migrations/20.0.1.1.0/a.py": ""}, external_dependencies={"python": ["phonenumbers", "xlrd>=2"]})
        text = deployment.markdown("x_limit", now, was, True)
        self.assertIn("**Upgrade:** the module was at version 20.0.1.0.0 before this run", text)
        self.assertIn("(`-u x_limit`)", text)
        self.assertIn("Its migration script for 20.0.1.1.0 runs by itself", text)
        self.assertIn("**New Python packages:** `xlrd>=2`.", text)
        self.assertIn("**New user groups:** Credit manager (`x_limit.group_boss`)", text)
        self.assertNotIn("group_user", text)

    def test_nothing_new_is_said_too(self):
        text = deployment.markdown("x_limit", module(), module(), True)
        self.assertIn("The version number is the same", text)
        self.assertIn("**New Python packages:** none", text)
        self.assertIn("**New user groups:** none", text)
        self.assertNotIn("migration", text)

    def test_before_is_not_known(self):
        """A run whose build was before the proof: never call an old module new."""
        text = deployment.markdown("x_limit", module(files={"security/groups.xml": GROUPS}, external_dependencies={"python": ["a"]}), None, False)
        self.assertIn("**Install or upgrade:** what was there before this run is not recorded", text)
        self.assertIn("**Python packages:** `a`", text)
        self.assertIn("**User groups:** Credit user", text)
        self.assertNotIn("New ", text)

    def test_what_it_depends_on(self):
        oca = [{"module": "partner_ref", "repo": "partner-contact", "commit": "a" * 40, "direct": True}]
        text = deployment.markdown("x_limit", module(), None, True, oca=oca, enterprise=[{"module": "account_reports"}],
                                   packages=[{"requirement": "stdnum", "module": "partner_ref"}])
        self.assertIn("**OCA modules to install first:** `partner_ref` (OCA/partner-contact at `aaaaaaaaaaaa`)", text)
        self.assertIn("Python packages they need: `stdnum` (`partner_ref`)", text)
        self.assertIn("**Odoo Enterprise is needed:** `account_reports`", text)
        self.assertIn("**OCA modules:** not recorded", deployment.markdown("x_limit", module(), None, True, oca=None))

    def test_a_name_never_breaks_the_text(self):
        now = module(version="1`\n# x", files={"g.xml": GROUPS.replace("Credit *user*", "&lt;b&gt; [x](http://a) `y`\n# z")}, external_dependencies={"python": ["a`\n- b"]})
        text = deployment.markdown("x_limit", now, None, True)
        self.assertEqual(len(text.splitlines()), 4, text)
        self.assertNotIn("](", text)
        self.assertNotIn("<b>", text)


class Below(unittest.TestCase):
    def test_below_the_spec(self):
        self.assertEqual(deployment.below_spec("# Spec\n\nText.\n", "- New limit.\r\n", "- **Module:** `x`"),
                         "# Spec\n\nText.\n\n# Release notes\n\n- New limit.\n\n# Deployment\n\n- **Module:** `x`")
        self.assertEqual(deployment.below_spec("# Spec", "", " "), "# Spec\n\n# Release notes\n\nnot recorded\n\n# Deployment\n\nnot recorded")

    def test_one_title_only(self):
        """The agent often writes the title itself."""
        for title in ("# Release notes", "## Release Notes:", "**Release notes**", "Release notes\n============="):
            self.assertEqual(deployment.notes(title + "\n\n- A"), "- A", title)
        self.assertEqual(deployment.notes("Release notes are below.\n- A"), "Release notes are below.\n- A")

    def test_a_code_block_that_was_left_open(self):
        text = deployment.below_spec("# Spec\n\n```python\nx = 1", "- A", "- B")
        self.assertIn("x = 1\n```\n\n# Release notes", text)
        self.assertEqual(deployment.below_spec("```\na\n```", "- A", "- B").count("```"), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
