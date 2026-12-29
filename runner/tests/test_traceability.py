"""
Unit tests for the table from the customer's requirements to acceptance criteria, tests and code (runner/traceability.py). No Claude,
no Odoo, no internet. How the stages use it: test_stages.py (test_9h, test_9i and test_1).

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_traceability.py
"""
import os
import re
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(HERE)
ADAPTER = next(p for p in (os.path.join(RUNNER, "adapters", "odoo"), os.path.join(os.path.dirname(RUNNER), "adapters", "odoo")) if os.path.isdir(p))
sys.path[:0] = [RUNNER, ADAPTER]
import check  # noqa: E402  (Gate 2: how it reads the criteria of the spec)
import regression  # noqa: E402
import traceability as tr  # noqa: E402

DRAFT = "# TS\n\n## Acceptance criteria\n\n- AC-1 Given a limit ...\n- AC-2 Given no limit ...\n- AC-3 Given a manager ...\n"
GOOD = [{"id": "REQ-1", "text": "Block an order over the limit.", "criteria": ["AC-1", "AC-3"]},
        {"id": "REQ-2", "text": "Customers without a limit are not checked.", "criteria": ["AC-2"]},
        {"id": "REQ-3", "text": "Fast with 500 invoices.", "criteria": [], "reason": "A speed goal; it is measured in the UAT."}]


def criteria_gate2_reads(text):
    return sorted({int(n) for n in check.AC_IN_SPEC.findall(text)})


def item(id="FS-01", criteria=("AC-1", "AC-2", "AC-3"), **more):
    return {"id": id, "text": "A requirement.", "criteria": list(criteria), **more}


class Read(unittest.TestCase):
    def problems(self, given, draft=DRAFT, documents=True):
        return tr.read(given, draft, documents)[1]

    def test_a_good_list(self):
        rows, problems = tr.read(GOOD, DRAFT, True)
        self.assertEqual(problems, [])
        self.assertEqual([(r["id"], r["criteria"], r["reason"]) for r in rows],
                         [("REQ-1", ["AC-1", "AC-3"], ""), ("REQ-2", ["AC-2"], ""), ("REQ-3", [], "A speed goal; it is measured in the UAT.")])

    def test_no_list(self):
        """Missing is a problem only when the run has a specification document."""
        for nothing in (None, [], "text", {}):
            with self.subTest(given=nothing):
                rows, problems = tr.read(nothing, DRAFT, True)
                self.assertEqual((rows, len(problems)), ([], 1))
                self.assertIn("no list of requirements", problems[0])
                self.assertEqual(tr.read(nothing, DRAFT, False), ([], []))

    def test_a_requirement_without_a_criterion_needs_a_reason(self):
        for reason in ("", "   ", "n/a", None):
            with self.subTest(reason=reason):
                self.assertIn("FS-02 has no acceptance criterion and no reason", " ".join(self.problems([item(), item("FS-02", (), reason=reason)])))
        self.assertEqual(self.problems([item(), item("FS-02", (), reason="Out of scope, see section 6.")]), [])

    def test_both_ways(self):
        """A criterion the spec does not have, and one that belongs to no requirement."""
        rows, problems = tr.read([item(criteria=["AC-1", "AC-9"])], DRAFT, True)
        self.assertEqual(rows[0]["criteria"], ["AC-1"], "an unknown criterion never comes into the table")
        self.assertIn("FS-01 names AC-9, which the specification does not have", problems)
        self.assertIn("AC-2, AC-3: no requirement leads to it", problems)

    def test_only_an_unknown_criterion(self):
        problems = self.problems([item(), item("FS-02", ["AC-7"])])
        self.assertEqual(problems, ["FS-02 names AC-7, which the specification does not have"], "one problem is said once")

    def test_writing_of_ids(self):
        rows, problems = tr.read([item(" fs-01 ", ["ac-1", "AC 2", "AC-03: the manager", "AC-1", 5])], DRAFT, True)
        self.assertEqual(problems, [])
        self.assertEqual((rows[0]["id"], rows[0]["criteria"]), ("fs-01", ["AC-1", "AC-2", "AC-3"]))
        for own in ("1.2.3", "FS-SAL-07/4", "R 12", "Anforderung-Ü1", "[REQ-4]"):
            with self.subTest(own=own):
                self.assertEqual(tr.read([item(own)], DRAFT, True)[1], [])

    def test_wrong_ids(self):
        self.assertIn("fs-01 is in the list twice", self.problems([item(), item("fs-01")]))
        self.assertIn("a requirement has no ID: A requirement.", self.problems([item(), item("  ")]))
        for bad in ("AC-1", "ac 4", "CR-2", "REQ-AC-8"):
            with self.subTest(bad=bad):
                rows, problems = tr.read([item(), item(bad, ["AC-1"])], DRAFT, True)
                self.assertTrue([p for p in problems if "looks like an acceptance criterion or a change request" in p], problems)
                self.assertEqual(criteria_gate2_reads(DRAFT + tr.section(rows)), [1, 2, 3])

    def test_a_spec_without_criteria(self):
        problems = self.problems([item(criteria=(), reason="Only text changes.")], "# TS\n\nNothing to test.\n")
        self.assertEqual(problems, ["the specification has no acceptance criterion (AC-1, AC-2 ...)"])

    def test_odd_answers(self):
        """Whatever the agent returns, nothing breaks."""
        rows, problems = tr.read([None, 3, "x", [], {}, {"id": 5, "text": None, "criteria": "AC-1, AC-2 and AC-3"}, {"id": "FS-2", "criteria": {"a": 1}}], DRAFT, True)
        self.assertEqual([r["id"] for r in rows if r["id"] != "?"], ["5", "FS-2"])
        self.assertEqual(rows[-2]["criteria"], ["AC-1", "AC-2", "AC-3"])
        self.assertTrue(problems)
        self.assertLessEqual(len(tr.read([item(f"FS-{i}") for i in range(1000)], DRAFT, True)[0]), tr.MAX_ROWS)

    def test_many_problems_stay_readable(self):
        self.assertLessEqual(len(self.problems([item(f"FS-{i}", ["AC-99"]) for i in range(150)])), tr.MAX_PROBLEMS + 1)


class Section(unittest.TestCase):
    def test_the_table(self):
        text = tr.section(tr.read(GOOD, DRAFT, True)[0])
        self.assertTrue(text.startswith("## Requirements and acceptance criteria\n"))
        self.assertIn("| REQ-1 | Block an order over the limit. | AC-1, AC-3 |  |", text)
        self.assertIn("| REQ-3 | Fast with 500 invoices. | **None** | A speed goal; it is measured in the UAT. |", text)
        self.assertNotIn("Not covered", tr.section(tr.read(GOOD[:2], DRAFT, True)[0]), "no empty column")

    def test_gate2_reads_the_same_criteria(self):
        """Gate 2 asks a test for every AC-n anywhere in the spec: the table must never add one."""
        given = [item(text="As AC-12 of the customer's document says.", reason="AC-44 is left to a later project."), item("AC-77", ["AC-88"])]
        rows = tr.read(given, DRAFT, True)[0]
        draft = tr.with_section(DRAFT, rows)
        self.assertEqual(criteria_gate2_reads(draft), [1, 2, 3])
        self.assertIn("As AC 12 of the customer's document says.", draft)

    def test_the_two_lines_gate2_reads_stay(self):
        """"Standard tests:" and "Data removed on purpose:" are read from the same text; the table may not change what they say."""
        spec = DRAFT + "\n- Standard tests: /sale:TestSaleOrder\n- Data removed on purpose: none"
        rows = tr.read([item(text="Standard tests: /base:TestPartner"), item("FS-02", text="Data removed on purpose: res.partner.x_old")], spec, True)[0]
        draft = tr.with_section(spec, rows)
        self.assertEqual(regression.named_standard_tests(draft), ([("sale", "TestSaleOrder", "")], ""))
        self.assertEqual(regression.removed_on_purpose(draft), set())

    def test_put_in_once(self):
        """A later draft may bring the table of the earlier one along: it is replaced, and nothing else is lost."""
        rows = tr.read(GOOD, DRAFT, True)[0]
        once = tr.with_section(DRAFT, rows)
        self.assertEqual(once.count("## Requirements and acceptance criteria"), 1)
        self.assertEqual(tr.with_section(once, rows), once)
        between = once + "\n\n## Out of scope\n\nReports.\n"
        again = tr.with_section(between, rows[:1])
        self.assertEqual((again.count("## Requirements and acceptance criteria"), again.count("REQ-2")), (1, 0))
        self.assertIn("## Out of scope\n\nReports.", again)
        self.assertEqual(tr.without_section(once).strip(), DRAFT.strip())

    def test_no_rows_no_table(self):
        self.assertEqual(tr.with_section(DRAFT, []), DRAFT)

    def test_a_new_draft_without_a_list_loses_the_old_table(self):
        """The agent may copy its earlier draft, table included, and send no list. A criterion that only the old table still names would make
        Gate 2 ask for a test of something nobody wants any more."""
        for given in (GOOD, GOOD[:2]):                         # with and without the column for the reasons
            old = tr.with_section(DRAFT, tr.read(given, DRAFT, True)[0])
            copied = old.replace("- AC-3 Given a manager ...\n", "")
            self.assertEqual(criteria_gate2_reads(copied), [1, 2, 3])
            self.assertEqual(criteria_gate2_reads(tr.with_section(copied, [])), [1, 2])
            self.assertEqual(tr.with_section(old, []).rstrip(), DRAFT.rstrip())
            for more in ("\n## Notes\n\nKept.\n", "\nKept.\n", "\n### Notes\n\nKept.\n"):
                with self.subTest(below=more):
                    left = tr.with_section(old + more, [])
                    self.assertEqual((left.count("Kept."), left.count("REQ-1")), (1, 0), "only the table goes")

    def test_a_section_the_agent_wrote_itself_stays(self):
        """Without a list, a section with the same heading can hold the only criteria of the draft: Gate 2 must still find them."""
        own = "# TS\n\n## Requirements and acceptance criteria\n\n| FS-01 | AC-1 Given a limit ... |\n\n- AC-2 Given no limit ...\n"
        self.assertEqual(tr.with_section(own, []), own)

    def test_an_old_table_does_not_hide_a_lost_criterion(self):
        """The criteria are read from the agent's own text, not from the table of the draft before."""
        old = tr.section(tr.read(GOOD, DRAFT, True)[0])
        problems = tr.read(GOOD, "# TS\n\n- AC-1 Given\n- AC-2 Given\n\n" + old, True)[1]
        self.assertEqual(problems, ["REQ-1 names AC-3, which the specification does not have"])

    def test_text_that_would_break_the_table(self):
        text = tr.section(tr.read([item(text="a | b\n\n## Not a heading\n<script>x</script>")], DRAFT, True)[0])
        self.assertIn("a \\| b ## Not a heading", text)
        self.assertEqual(len([x for x in text.splitlines() if x.startswith("| ")]), 2, "the head and one row")


class Trace(unittest.TestCase):
    PROOF = {"AC-1": {"tests": {"TestLimit.test_ac1_over": "AssertionError"}},
             "AC-2": {"explained": "Odoo does this today already.", "tests": {"TestLimit.test_ac2_none": "it passes already"}},
             "CR-1": {"tests": {"TestLimit.test_cr1_text": "AssertionError"}}}

    def setUp(self):
        self.repo = tempfile.mkdtemp()
        for name, text in {"x_mod/models/sale.py": "class Sale:\n    def action_confirm(self):\n        pass\n",
                           "x_mod/views/sale.xml": "<record id=\"view_sale_form\"/>\n", "x_mod/tests/test_a.py": "def test_ac1_over(): pass\n",
                           "other/models/a.py": "def action_confirm(): pass\n", "secret.txt": "action_confirm\n"}.items():
            path = os.path.join(self.repo, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(text)

    def places(self, *places, id="AC-1"):
        return tr.places([{"id": id, "places": list(places)}], self.repo, "x_mod")

    def test_code_that_is_there(self):
        self.assertEqual(self.places("models/sale.py: Sale.action_confirm", "repo/x_mod/models/sale.py: action_confirm()", "x_mod/views/sale.xml: x_mod.view_sale_form",
                                     "./x_mod/models/sale.py"),
                         {"AC-1": ["x_mod/models/sale.py: Sale.action_confirm", "x_mod/models/sale.py: action_confirm", "x_mod/views/sale.xml: x_mod.view_sale_form",
                                   "x_mod/models/sale.py"]})

    def test_code_that_is_not_there(self):
        """The file is shown without a name that is not in it; anything outside the module's own code is not shown at all."""
        self.assertEqual(self.places("models/sale.py: Sale.no_such"), {"AC-1": ["x_mod/models/sale.py"]})
        os.symlink(os.path.join(self.repo, "secret.txt"), os.path.join(self.repo, "x_mod", "link.py"))
        os.symlink(self.repo, os.path.join(self.repo, "x_mod", "up"))
        self.assertEqual(self.places("models/none.py: x", "tests/test_a.py: test_ac1_over", "../secret.txt: action_confirm", "/etc/passwd: root", "x_mod/../other/models/a.py",
                                     "other/models/a.py: action_confirm", "link.py: action_confirm", "up/secret.txt", "", "x_mod", None, 4), {})

    def test_odd_answers(self):
        for given in (None, "x", [None, 3, {}, {"id": "AC-1"}, {"id": "nothing", "places": ["models/sale.py"]}, {"id": "AC-1", "places": "models/sale.py"}]):
            with self.subTest(given=given):
                self.assertIn(tr.places(given, self.repo, "x_mod"), ({}, {"AC-1": ["x_mod/models/sale.py"]}))

    def test_complete(self):
        """Tests come from the runner's proof, code from the review; a criterion without either says so."""
        rows = tr.read(GOOD, DRAFT, True)[0]
        done = tr.complete(rows, self.PROOF, {"AC-1": ["x_mod/models/sale.py: Sale.action_confirm"]})
        self.assertEqual(done[0]["criteria"], [
            {"id": "AC-1", "tests": ["TestLimit.test_ac1_over"], "met_before": False, "code": ["x_mod/models/sale.py: Sale.action_confirm"]},
            {"id": "AC-3", "tests": [], "met_before": False, "code": []}])
        self.assertEqual(done[1]["criteria"], [{"id": "AC-2", "tests": ["TestLimit.test_ac2_none"], "met_before": True, "code": []}])
        self.assertEqual((done[2]["criteria"], done[2]["reason"]), ([], "A speed goal; it is measured in the UAT."))
        text = tr.markdown(done)
        self.assertTrue(text.startswith("## From requirement to test\n"))
        self.assertIn("| **REQ-1** Block an order over the limit. | AC-1 | Test: `TestLimit.test_ac1_over`<br>Code: `x_mod/models/sale.py: Sale.action_confirm` |", text)
        self.assertIn("| **REQ-1** | AC-3 | Test: not recorded<br>Code: not named by the review |", text)
        self.assertIn("| **REQ-2** Customers without a limit are not checked. | AC-2 | Test: `TestLimit.test_ac2_none`<br>Code: none needed, met before the change |", text)
        self.assertIn("| **REQ-3** Fast with 500 invoices.<br>**Not covered:** A speed goal; it is measured in the UAT. | **None** | - |", text)
        self.assertNotIn("CR-1", text)

    def test_partly_covered(self):
        rows = tr.read([item(criteria=["AC-1", "AC-2", "AC-3"], reason="The printed copy comes later.")], DRAFT, True)[0]
        text = tr.markdown(tr.complete(rows, self.PROOF, {}))
        self.assertIn("| **FS-01** A requirement.<br>**Not covered:** The printed copy comes later. | AC-1 |", text)
        self.assertEqual(text.count("The printed copy comes later."), 1)
        self.assertIn("| **None** | no reason was given |", tr.markdown(tr.complete([{"id": "FS-02", "text": "x", "criteria": [], "reason": ""}], {}, {})))

    def test_nothing_for_an_older_run(self):
        self.assertEqual((tr.complete([], self.PROOF, {}), tr.markdown([])), ([], ""))


class Same(unittest.TestCase):
    def test_the_criteria_are_read_as_gate2_does(self):
        text = "AC-1, AC-02 AC-10. XAC-4 AC-5x ac-6 AC 7 (AC-8)\n"
        self.assertEqual([int(x[3:]) for x in tr.criteria_in(text)], criteria_gate2_reads(text))
        self.assertTrue(re.fullmatch(r"AC-\d+", tr.criteria_in(text)[0]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
