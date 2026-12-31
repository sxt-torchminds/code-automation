"""
The playbook checklist: does the design answer every point that the playbook tells it to settle?

The points are the list items under "Settle in the design" in rules/domain.md and in the guide of the category. numbered() gives each one an
ID in the copy the agent reads, for example (report-3). The agent returns one answer per ID, and read() says which are missing: they go back
to the agent once. with_section() writes the answers into the draft as a table, and n8n shows at Gate 1 what does not apply or is still open.

The review answers the same points again, now about the code, and the questions under "Review" in the same two files, such as (report-review-1).
reviewed() checks that none is missing and that the code it names exists. Gate 3, the pull request and the run report show the result.

This proves that no point was passed over in silence. Whether an answer is right is for the person at Gate 1, and at Gate 3.
"""
import re

SETTLE = re.compile(r"^## Settle in the design\b[^\n]*\n(.*?)(?=^#{1,2} |\Z)", re.M | re.S)
REVIEW = re.compile(r"^## Review\b[^\n]*\n(.*?)(?=^#{1,2} |\Z)", re.M | re.S)
ITEM = re.compile(r"^- (.*(?:\n(?!- |\n).*)*)", re.M)                    # an item with its continuation lines
HEADING = "Playbook checklist"
SECTION = re.compile(rf"^## {HEADING}[ \t]*\n.*?(?=^#{{1,2}} |\Z)", re.M | re.S)
WRITTEN = "The runner wrote this table from the agent's answers."
TABLE = re.compile(rf"^## {HEADING}[ \t]*\n\s*[^\n]*{re.escape(WRITTEN)}[^\n]*\n\s*(?:\|[^\n]*(?:\n|\Z))+", re.M)     # exactly what with_section() writes
RESULTS = {"answered": "Answered", "asked": "Asked", "not_applicable": "Does not apply", "missing": "**No answer**"}
REVIEWED = {"followed": "Followed", "no_code": "Needs no code", "open": "**Open**", "missing": "**No answer**"}
MAX_PROBLEMS = 20


def line(text, limit=1000):
    return re.sub(r"\s+", " ", str("" if text is None else text)).strip()[:limit]


def short(text, limit=160):
    """The beginning of a point, enough to recognise it, cut between two words."""
    text = line(text)
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:(") + " ..."


def numbered(text, name, section=SETTLE):
    """(the guide with an ID in front of each point of this section, [{"id", "text"}])."""
    points = []

    def mark(item):
        points.append({"id": f"{name}-{len(points) + 1}", "text": line(item[1])})
        return f"- ({points[-1]['id']}) {item[1]}"
    return section.sub(lambda m: m[0][:m.start(1) - m.start()] + ITEM.sub(mark, m[1]), text, count=1), points


def read(given, points, has_asked):
    """Checks the agent's answers against the points. has_asked: whether this run has asked a person something, now or before.
    Returns (rows, problems): one row {"id", "text", "result", "note"} per point, and what is wrong, in words for the agent and for the
    person at Gate 1. Answers to points that are not in the list (of another category's guide) are left out."""
    if not points:
        return [], []
    answers = {}
    for x in given if isinstance(given, list) else []:
        if isinstance(x, dict):
            answers.setdefault(line(x.get("id"), 60).strip("()").lower(), x)
    if not any(p["id"] in answers for p in points):
        return [], ["there is no playbook checklist, so nobody can see whether the design settles every point of the playbook"]
    rows, problems = [], []
    for p in points:
        x = answers.get(p["id"]) or {}
        result, note = x.get("result"), line(x.get("note"))
        if result not in RESULTS or result == "missing":
            result, note = "missing", ""
            problems.append(f"{p['id']} has no answer: {short(p['text'])}")
        elif len(note) < 5:
            problems.append(f"{p['id']} says \"{RESULTS[result].lower()}\" but not {'why' if result == 'not_applicable' else 'what'}: {short(p['text'])}")
        elif result == "asked" and not has_asked:
            problems.append(f"{p['id']} says that a person was asked, but this run has asked nothing: {short(p['text'])}")
        rows.append({"id": p["id"], "text": short(p["text"]), "result": result, "note": note})
    return rows, at_most(problems)


def at_most(problems):
    return problems if len(problems) <= MAX_PROBLEMS else [*problems[:MAX_PROBLEMS], f"and {len(problems) - MAX_PROBLEMS} more"]


def reviewed(given, points, there):
    """Checks the reviewer's answers about the code. there(places): the ones of these places that exist in the module (traceability.existing).
    Returns (rows, problems) as read() does; a row also has "code", the places that exist."""
    if not points:
        return [], []
    answers = {}
    for x in given if isinstance(given, list) else []:
        if isinstance(x, dict):
            answers.setdefault(line(x.get("id"), 60).strip("()").lower(), x)
    if not any(p["id"] in answers for p in points):
        return [], ["the review has no playbook checklist, so nobody can see whether the code follows every point of the playbook"]
    rows, problems = [], []
    for p in points:
        x = answers.get(p["id"]) or {}
        result, note, code = x.get("result"), line(x.get("note")), []
        if result not in REVIEWED or result == "missing":
            result, note = "missing", ""
            problems.append(f"{p['id']} has no answer: {short(p['text'])}")
        else:
            code = there(x.get("places"))
            if len(note) < 5:
                problems.append(f"{p['id']} says \"{REVIEWED[result].strip('*').lower()}\" but not {'how' if result == 'followed' else 'why'}: {short(p['text'])}")
            if result == "followed" and not code:
                problems.append(f"{p['id']} says \"followed\" but names no place in the module that exists: {short(p['text'])}")
        rows.append({"id": p["id"], "text": short(p["text"]), "result": result, "note": note, "code": code})
    return rows, at_most(problems)


def markdown(rows, problems):
    """The checklist for the pull request: what a person has to look at first, then every answer. "" without either."""
    if not rows and not problems:
        return ""
    cell = lambda text: line(text).replace("|", "\\|")                                                              # noqa: E731
    look = [r for r in rows if r["result"] in ("open", "missing")]
    count = {k: sum(r["result"] == k for r in rows) for k in REVIEWED}
    body = "\n".join(f"| {r['id']} | {cell(r['text'])} | {REVIEWED[r['result']]} | {cell(r['note']) or '-'}"
                     + (f"<br>{', '.join('`' + cell(c).replace('`', chr(39)) + '`' for c in r['code'])}" if r["code"] else "") + " |" for r in rows)
    return ("## Playbook checklist of the review\n\n"
            + (f"Of {len(rows)} points of the playbook, the code follows {count['followed']}, {count['no_code']} need no code and {len(look)} "
               f"{'is' if len(look) == 1 else 'are'} open. The AI review gave these answers; the runner checked that the code it names exists.\n\n" if rows else "")
            + ("**Not complete, look at these points yourself:**\n\n" + "\n".join(f"- {line(p)}" for p in problems) + "\n\n" if problems else "")
            + ("**Open:**\n\n" + "\n".join(f"- **{r['id']}** {line(r['text'])} {line(r['note'])}".rstrip() for r in look if r["result"] == "open") + "\n\n" if count["open"] else "")
            + (f"<details><summary>Every point</summary>\n\n| Point | What to follow | Result | Answer and code |\n|---|---|---|---|\n{body}\n\n</details>\n\n" if rows else ""))


def without_section(draft):
    """The draft without the table of an earlier one."""
    return SECTION.sub("", draft)


def with_section(draft, rows):
    """The draft with the table at its end, in the place of an earlier one. AC-1 becomes AC 1: Gate 2 asks a test for every AC-n it finds, and
    the draft's own text is where the criteria are. Without rows, a table that the runner wrote for an earlier draft goes, as its answers are
    about that one. A checklist that the agent wrote itself stays."""
    if not rows:
        return TABLE.sub("", draft)
    plain = lambda text: re.sub(r"\b(AC|CR)-(?=\d)", r"\1 ", line(text)).replace("|", "\\|")                              # noqa: E731
    body = "\n".join(f"| {r['id']} | {plain(r['text'])} | {RESULTS[r['result']]} | {plain(r['note']) or '-'} |" for r in rows)
    return (f"{without_section(draft).rstrip()}\n\n## {HEADING}\n\nEvery point that the playbook tells the design to settle, and what the design says about "
            f"it. {WRITTEN} Where it differs from the text above, the text counts.\n\n"
            f"| Point | What to settle | Result | Answer or reason |\n|---|---|---|---|\n{body}\n")
