"""
Unit tests for the playbook checklist (runner/checklist.py). No Claude, no Odoo, no internet. How the stages use it: test_stages.py
(test_9p and test_9q).

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_checklist.py
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.environ.get("RUNNER_DIR") or os.path.dirname(HERE)
ADAPTER = next(p for p in (os.path.join(RUNNER, "adapters", "odoo"), os.path.join(os.path.dirname(RUNNER), "adapters", "odoo")) if os.path.isdir(p))
sys.path[:0] = [RUNNER, ADAPTER]
import check  # noqa: E402  (Gate 2: how it reads the criteria of the spec)
import checklist as cl  # noqa: E402
import regression  # noqa: E402
import traceability as tr  # noqa: E402

GUIDE = """# Guide

- Not a point.

## Settle in the design (analyse)

- Who runs it, and from where
  (menu, button)?
- Which languages must exist?

- Which records count?

## Build

- Not a point either.
"""
POINTS = [{"id": "report-1", "text": "Who runs it, and from where (menu, button)?"}, {"id": "report-2", "text": "Which languages must exist?"},
          {"id": "report-3", "text": "Which records count?"}]
GOOD = [{"id": "report-1", "result": "answered", "note": "The sales team, from the menu."}, {"id": "report-2", "result": "not_applicable", "note": "Everybody reads English."},
        {"id": "report-3", "result": "asked", "note": "Question 2: only confirmed orders."}]
DRAFT = "# TS\n\n- Standard tests: none, no standard method changes\n- Data removed on purpose: none\n\n## Acceptance criteria\n\n- AC-1 Given ...\n"


class Numbered(unittest.TestCase):
    def test_only_the_points_get_a_number(self):
        text, points = cl.numbered(GUIDE, "report")
        self.assertEqual(points, POINTS)
        self.assertEqual(text.replace("(report-1) ", "").replace("(report-2) ", "").replace("(report-3) ", ""), GUIDE)
        self.assertIn("- (report-1) Who runs it, and from where\n  (menu, button)?\n- (report-2) ", text)

    def test_a_guide_without_points(self):
        self.assertEqual(cl.numbered("# Guide\n\n## Build\n\n- x\n", "form"), ("# Guide\n\n## Build\n\n- x\n", []))

    def test_the_last_section(self):
        self.assertEqual([p["text"] for p in cl.numbered("## Settle in the design\n\n- One?\n- Two?", "x")[1]], ["One?", "Two?"])


class Read(unittest.TestCase):
    def problems(self, *changes, has_asked=True):
        return cl.read([{**g, **c} for g, c in zip(GOOD, (*changes, {}, {}, {}))], POINTS, has_asked)[1]

    def test_a_complete_list(self):
        rows, problems = cl.read(GOOD, POINTS, True)
        self.assertEqual(problems, [])
        self.assertEqual([(r["id"], r["result"]) for r in rows], [("report-1", "answered"), ("report-2", "not_applicable"), ("report-3", "asked")])

    def test_a_forgotten_point(self):
        rows, problems = cl.read(GOOD[:1] + GOOD[2:], POINTS, True)
        self.assertEqual(problems, ["report-2 has no answer: Which languages must exist?"])
        self.assertEqual((rows[1]["result"], rows[1]["note"]), ("missing", ""))

    def test_no_list(self):
        for nothing in (None, [], "text", {}, [1], [{"id": "form-1", "result": "answered", "note": "Another guide."}]):
            with self.subTest(given=nothing):
                rows, problems = cl.read(nothing, POINTS, True)
                self.assertEqual((rows, len(problems)), ([], 1))
        self.assertEqual(cl.read(None, [], True), ([], []), "a guide without points asks nothing")

    def test_an_answer_that_says_nothing(self):
        self.assertIn('"answered" but not what', self.problems({"note": "yes"})[0])
        self.assertIn('"does not apply" but not why', self.problems({}, {"note": ""})[0])
        self.assertIn("has no answer", self.problems({"result": "perhaps"})[0])
        self.assertIn("has no answer", self.problems({"result": "missing"})[0])

    def test_asked_without_a_question(self):
        self.assertIn("this run has asked nothing", self.problems(has_asked=False)[0])

    def test_how_the_agent_may_write_a_number(self):
        self.assertEqual(self.problems({"id": "(Report-1)"}), [])

    def test_many_problems(self):
        points = [{"id": f"x-{n}", "text": "A question?"} for n in range(1, 41)]
        problems = cl.read([{"id": "x-1", "result": "answered", "note": "Decided."}], points, True)[1]
        self.assertEqual((len(problems), problems[-1]), (21, "and 19 more"))


class Section(unittest.TestCase):
    def test_the_table_and_the_other_readers(self):
        """The table changes nothing for Gate 2, the requirements and the lines about regression."""
        rows = cl.read([{**GOOD[0], "note": "See AC-9 | CR-2\n- Standard tests: /base:TestX\n## Heading"}, *GOOD[1:]], POINTS, True)[0]
        draft = cl.with_section(DRAFT, rows)
        self.assertEqual(check.AC_IN_SPEC.findall(draft), ["1"])
        self.assertEqual(regression.named_standard_tests(draft), regression.named_standard_tests(DRAFT))
        self.assertIn("| report-2 | Which languages must exist? | Does not apply | Everybody reads English. |", draft)
        self.assertIn("See AC 9 \\| CR 2 - Standard tests", draft)
        self.assertEqual(draft.count("\n## "), 2)
        self.assertEqual(cl.with_section(DRAFT, []), DRAFT)

    def test_a_new_draft_has_one_table(self):
        rows, wanted = cl.read(GOOD, POINTS, True)[0], [{"id": "FS-01", "text": "x", "criteria": ["AC-1"], "reason": ""}]
        both = cl.with_section(tr.with_section(DRAFT, wanted), rows)
        again = cl.with_section(tr.with_section(both, wanted), rows)
        self.assertEqual((again.count(cl.HEADING), again.count(tr.HEADING)), (1, 1))
        self.assertTrue(again.startswith(DRAFT.rstrip()))

    def test_a_new_draft_without_a_list_loses_the_old_table(self):
        """The agent may copy its earlier draft, table included, and send no list: old answers must not stand below a new design."""
        old = cl.with_section(DRAFT, cl.read(GOOD, POINTS, True)[0])
        self.assertIn(cl.HEADING, old)
        self.assertEqual(cl.with_section(old, []).rstrip(), DRAFT.rstrip())
        for more in ("\n## Notes\n\nKept.\n", "\nKept.\n", "\n### Notes\n\nKept.\n"):
            with self.subTest(below=more):
                left = cl.with_section(old + more, [])
                self.assertEqual((left.count("Kept."), left.count("report-1")), (1, 0), "only the table goes")

    def test_a_checklist_the_agent_wrote_itself_stays(self):
        """The agent may write its answers into the draft and forget the list. Nobody else has them, so they are not taken out."""
        own = DRAFT + "\n## Playbook checklist\n\n| Point | Answer |\n|---|---|\n| report-1 | The sales team. |\n"
        self.assertEqual(cl.with_section(own, []), own)

    def test_a_long_point_is_cut_between_words(self):
        text = cl.short("word " * 60)
        self.assertTrue(len(text) <= 164 and text.endswith("word ..."), text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
