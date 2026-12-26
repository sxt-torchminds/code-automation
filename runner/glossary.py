"""
The client's glossary (client/glossary.md in the client's memory repository): is there one, and does it hold the client's own words?

The starter (templates/memory/client/glossary.md) shows two example rows. A row that is still word for word the starter's is nobody's word:
the runner takes it out of the copy the agent reads (stages.py), and says so. The repository itself is never changed here: the glossary is
people's work. They hear about it when a client is added (the "Client added" email) and at the first Gate 1 of a run.
"""
import os
import re
import urllib.parse

PATH = "client/glossary.md"
HERE = os.path.dirname(os.path.abspath(__file__))
# the image keeps the templates inside the runner's folder, the repository next to it
STARTER_FILE = next((p for p in (os.path.join(root, "templates", "memory", *PATH.split("/")) for root in (HERE, os.path.dirname(HERE)))
                     if os.path.isfile(p)), "")
with open(STARTER_FILE, encoding="utf-8") as _fh:          # an image without it does not start
    STARTER = _fh.read()
HINT = "The two rows are examples: replace them."          # the starter's sentence about them


def words(line):
    """A line without what an editor changes when it lines up a table."""
    return re.sub(r"\s*\|\s*", "|", re.sub(r"\s+", " ", line.strip().lstrip("\ufeff")))


def table_rows(text):
    """The rows of the Markdown tables in a text, without their headings."""
    lines = text.splitlines()
    rule = [i for i, line in enumerate(lines) if re.fullmatch(r"\s*\|?[\s:|-]*-[\s:|-]*\|?\s*", line) and "|" in line]
    return [line for i, line in enumerate(lines) if line.lstrip().startswith("|") and any(r < i for r in rule)]


EXAMPLES = {words(row): row.split("|")[1].strip() for row in table_rows(STARTER)}
KNOWN = {words(line) for line in STARTER.splitlines()}


def example_words(text):
    """The words of the starter's example rows that are still in this text."""
    return [EXAMPLES[words(line)] for line in text.splitlines() if words(line) in EXAMPLES]


def judge(text):
    """(state, the example words still in it). missing: no file. empty: nothing in it but the starter, headings and empty rows. there: the
    client's own words, in a table or not."""
    if text is None:
        return "missing", []
    own = [line for line in text.splitlines() if words(line) not in KNOWN and re.search(r"\w", line) and not words(line).startswith("#")]
    return "there" if own else "empty", example_words(text)


def without_examples(text):
    """The text without the example rows and the sentence about them, which would make the client's own rows look like examples."""
    return "".join(line for line in text.splitlines(keepends=True) if words(line) not in EXAMPLES and words(line) != HINT)


def facts(repo, branch, text=None, problem=""):
    """What people are told: {state, examples, url, problem}. url: where a person makes or changes the file on GitHub; for a new one the
    form there is filled in with the starter (GitHub does not document this, so the texts also say what to do without it). problem: why it
    could not be read; the state is then "unknown"."""
    if problem:
        return {"state": "unknown", "examples": [], "url": "", "problem": str(problem)[:300]}
    state, examples = judge(text)
    base, branch = f"https://github.com/{repo}", urllib.parse.quote(branch, safe="/")
    url = (f"{base}/new/{branch}?" + urllib.parse.urlencode({"filename": PATH, "value": STARTER}, quote_via=urllib.parse.quote)
           if state == "missing" else f"{base}/edit/{branch}/{PATH}")
    return {"state": state, "examples": examples, "url": url, "problem": ""}
