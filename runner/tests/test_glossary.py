"""
Unit tests for the client's glossary (glossary.py): is there one, and can the starter's example rows ever pass for the client's words?
Needs no Odoo and no network (seconds):

    docker run --rm --init --network none --entrypoint python3 -e RUNNER_DIR=/runner -v "$PWD/runner/tests:/t:ro" code-automation/runner:dev /t/test_glossary.py
"""
import os
import sys
import unittest
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.environ.get("RUNNER_DIR") or os.path.dirname(HERE))
import glossary  # noqa: E402

OWN = "| Voucher | A paid order for one guest | `sale.order` | A discount voucher (`loyalty.card`) |"
HEAD = "| Word | What it means here | In Odoo | Not to be confused with |\n|---|---|---|---|\n"


class State(unittest.TestCase):
    def test_the_starter_is_what_the_code_expects(self):
        self.assertEqual(glossary.example_words(glossary.STARTER), ["Job", "Site"])
        self.assertIn(glossary.HINT, glossary.STARTER)

    def test_the_untouched_starter_is_no_glossary(self):
        for text in (glossary.STARTER, glossary.STARTER.replace("\n", "\r\n"), "\ufeff" + glossary.STARTER,
                     glossary.STARTER.replace("| Job | A customer", "|  Job   |   A customer"),        # an editor lined up the table
                     glossary.STARTER.replace(glossary.HINT, ""), glossary.STARTER.replace("# Glossary", "# Glossary of Acme"),
                     glossary.STARTER.rstrip() + "\n| | | | |\n"):
            self.assertEqual(glossary.judge(text), ("empty", ["Job", "Site"]))
        for text in ("", "\n\n", "# Glossary\n", HEAD):
            self.assertEqual(glossary.judge(text), ("empty", []))

    def test_the_clients_own_words(self):
        for text in (HEAD + OWN, glossary.STARTER.split("| Job")[0] + OWN, "# Words\n\n- Voucher: a paid order for one guest\n", "Term: Voucher = a paid order"):
            self.assertEqual(glossary.judge(text), ("there", []), text)
        self.assertEqual(glossary.judge(glossary.STARTER + OWN), ("there", ["Job", "Site"]))
        # an example that was changed is the client's
        self.assertEqual(glossary.judge(glossary.STARTER.replace("from quotation to invoice", "from order to invoice")), ("there", ["Site"]))

    def test_no_file(self):
        self.assertEqual(glossary.judge(None), ("missing", []))


class Copy(unittest.TestCase):
    def test_example_rows_and_the_hint_are_taken_out(self):
        text = glossary.without_examples(glossary.STARTER + OWN + "\n")
        self.assertIn(OWN, text)
        self.assertIn(HEAD, text, "the table stays a table")
        for gone in ("| Job |", "| Site |", glossary.HINT):
            self.assertNotIn(gone, text)

    def test_the_hint_goes_when_both_rows_were_replaced(self):
        """Otherwise the agent reads that the client's two real rows are examples."""
        text = glossary.STARTER.split("| Job")[0] + OWN + "\n"
        self.assertNotIn(glossary.HINT, glossary.without_examples(text))
        self.assertIn(OWN, glossary.without_examples(text))

    def test_anything_else_stays_as_it_is(self):
        text = "# Words\r\n\r\n" + OWN + "\r\n\r\nAsk Mei about vouchers."
        self.assertEqual(glossary.without_examples(text), text)


class Facts(unittest.TestCase):
    def test_a_missing_one_gets_a_link_that_brings_the_starter(self):
        f = glossary.facts("our-co/memory-acme", "main", None)
        self.assertEqual((f["state"], f["examples"], f["problem"]), ("missing", [], ""))
        url = urllib.parse.urlsplit(f["url"])
        self.assertEqual(f"{url.scheme}://{url.netloc}{url.path}", "https://github.com/our-co/memory-acme/new/main")
        self.assertEqual(urllib.parse.parse_qs(url.query), {"filename": ["client/glossary.md"], "value": [glossary.STARTER]})

    def test_one_that_is_there_is_edited(self):
        self.assertEqual(glossary.facts("our-co/memory-acme", "release/1", glossary.STARTER)["url"],
                         "https://github.com/our-co/memory-acme/edit/release/1/client/glossary.md")
        self.assertEqual(glossary.facts("our-co/memory-acme", "main", HEAD + OWN), {
            "state": "there", "examples": [], "url": "https://github.com/our-co/memory-acme/edit/main/client/glossary.md", "problem": ""})

    def test_not_known(self):
        f = glossary.facts("our-co/memory-acme", "main", problem="GitHub answered HTTP 500")
        self.assertEqual((f["state"], f["url"], f["problem"]), ("unknown", "", "GitHub answered HTTP 500"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
