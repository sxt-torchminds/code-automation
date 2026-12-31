"""
From requirement to test: which acceptance criteria, tests and code answer each requirement of the customer's documents.

Three moments, all in stages.py:
  - analyse: the agent returns its list of requirements next to the draft. read() checks it, with_section() writes it into the draft as a
    table, so that Gate 1, the build and the pull request see the same one.
  - review: the runner completes it. The tests come from its own test-first proof, not from what the agent says. The code comes from the
    reviewer, and places() keeps only what is in the module.
  - the pull request shows markdown(); n8n shows the same rows at Gate 1 and in the run report.

Gate 2 asks a test for every AC-n it finds anywhere in the approved spec (adapters/odoo/check.py), so the table never holds a number that
the agent's own text does not have.
"""
import os
import re

CRITERION = re.compile(r"\bAC-(\d+)\b")                                   # as Gate 2 reads them (check.py, AC_IN_SPEC)
NAMED = re.compile(r"(?<![A-Za-z0-9])AC[-_ ]?(\d+)", re.I)                # as the agent may write one in its list
RESERVED = re.compile(r"(?<![A-Za-z0-9])(?:AC|CR)[-_ ]?\d", re.I)         # what tests are named after: never the ID of a requirement
HEADING = "Requirements and acceptance criteria"
SECTION = re.compile(rf"^## {HEADING}[ \t]*\n.*?(?=^#{{1,2}} |\Z)", re.M | re.S)
WRITTEN = "The runner wrote this table from the agent's list."
TABLE = re.compile(rf"^## {HEADING}[ \t]*\n\s*[^\n]*{re.escape(WRITTEN)}[^\n]*\n\s*(?:\|[^\n]*(?:\n|\Z))+", re.M)     # exactly what section() writes
MAX_ROWS, MAX_PROBLEMS = 200, 20


def line(text, limit=1000):
    return re.sub(r"\s+", " ", str("" if text is None else text)).strip()[:limit]


def cell(text):
    return line(text).replace("|", "\\|")


def criteria_in(text):
    """The criteria of a specification, in order: ["AC-1", "AC-2"]."""
    return [f"AC-{n}" for n in sorted({int(n) for n in CRITERION.findall(text)})]


def without_section(draft):
    """The draft without the table of an earlier one."""
    return SECTION.sub("", draft)


def read(given, draft, documents):
    """Checks the agent's list against its draft. documents: whether the run has a specification document; without one there may be no list.
    Returns (rows, problems): [{"id", "text", "criteria", "reason"}], with only criteria that the draft has, and what is wrong, in words
    for the agent and for the person at Gate 1."""
    items = [x for x in given if isinstance(x, dict)][:MAX_ROWS] if isinstance(given, list) else []
    if not items:
        return [], ["there is no list of requirements, so nobody can see whether each one is covered"] if documents else []
    known, rows, problems, seen, used = criteria_in(without_section(draft)), [], [], set(), set()
    for x in items:
        name, text, reason = line(x.get("id"), 60), line(x.get("text")), line(x.get("reason"))
        written = x.get("criteria")
        written = " ".join(str(c) for c in written) if isinstance(written, list) else str(written or "")
        named = list(dict.fromkeys(f"AC-{int(n)}" for n in NAMED.findall(written)))
        rows.append({"id": name or "?", "text": text, "criteria": [c for c in named if c in known], "reason": reason if len(reason) >= 5 else ""})
        used.update(named)
        if not name:
            problems.append(f"a requirement has no ID: {text[:80] or 'it has no text either'}")
        elif RESERVED.search(name):
            problems.append(f"the ID {name} looks like an acceptance criterion or a change request: use FS-01, FS-02 ... for it")
        elif name.lower() in seen:
            problems.append(f"{name} is in the list twice")
        seen.add(name.lower())
        unknown = [c for c in named if c not in known]
        if unknown and known:
            problems.append(f"{name or '?'} names {', '.join(unknown)}, which the specification does not have")
        elif not named and not rows[-1]["reason"]:
            problems.append(f"{name or '?'} has no acceptance criterion and no reason")
    if not known:
        return rows, ["the specification has no acceptance criterion (AC-1, AC-2 ...)"]
    alone = [c for c in known if c not in used]
    if alone:
        problems.append(f"{', '.join(alone)}: no requirement leads to it")
    if len(problems) > MAX_PROBLEMS:
        problems[MAX_PROBLEMS:] = [f"and {len(problems) - MAX_PROBLEMS} more"]
    return rows, problems


def table(head, rows):
    lines = [f"| {' | '.join(r)} |" for r in (head, *rows)]
    return "\n".join([lines[0], "|" + "---|" * len(head), *lines[1:]])


def section(rows):
    """The table for the specification."""
    reasons = any(r["reason"] for r in rows)
    head = ["Requirement", "What it asks for", "Acceptance criteria", *(["Not covered, and why"] if reasons else [])]
    allowed = {c for r in rows for c in r["criteria"]}
    # a number in the customer's own words is not a criterion of this specification
    plain = lambda text: CRITERION.sub(lambda m: m[0] if f"AC-{int(m[1])}" in allowed else f"AC {m[1]}", cell(text))       # noqa: E731
    body = [[plain(r["id"]), plain(r["text"]), ", ".join(r["criteria"]) or "**None**", *([plain(r["reason"])] if reasons else [])] for r in rows]
    return (f"## {HEADING}\n\nEvery requirement of the specification documents, and the acceptance criteria that show it is met. "
            f"{WRITTEN}\n\n{table(head, body)}\n")


def with_section(draft, rows):
    """The draft with the table at its end, in the place of an earlier one. Without rows, a table that the runner wrote for an earlier draft goes,
    as Gate 2 would ask a test for each criterion in it. A section that the agent wrote itself stays: it can hold the draft's only criteria."""
    return f"{without_section(draft).rstrip()}\n\n{section(rows)}" if rows else TABLE.sub("", draft)


def existing(named, repo, module):
    """["x_mod/models/sale.py: Sale.action_confirm"]: of the places the reviewer names, only what is there: a file of the module, no test, no link;
    and the name in it only when the file has that name."""
    found = []
    root = os.path.realpath(os.path.join(repo, module))
    for place in [named] if isinstance(named, str) else named if isinstance(named, list) else []:
        path, _, name = str(place or "").strip().strip("`").partition(":")
        path = os.path.normpath(path.strip().strip("`")).replace(os.sep, "/")
        path = path.removeprefix("repo/").removeprefix(module + "/")
        full = os.path.join(root, path)
        if not path or path.startswith(("..", "/", "tests/")) or os.path.realpath(full) != full or not os.path.isfile(full):
            continue
        name = re.sub(r"\(.*", "", name).strip().strip("`")
        with open(full, encoding="utf-8", errors="replace") as f:
            there = re.fullmatch(r"[A-Za-z_][\w.-]{0,150}", name) and re.search(rf"(?<!\w){re.escape(name.rsplit('.', 1)[-1])}(?!\w)", f.read())
        shown = f"{module}/{path}" + (f": {name}" if there else "")
        if shown not in found and len(found) < 10:
            found.append(shown)
    return found


def places(given, repo, module):
    """{"AC-1": ["x_mod/models/sale.py: Sale.action_confirm"]}: the code the reviewer names per criterion, as existing() finds it."""
    found = {}
    for x in given if isinstance(given, list) else []:
        number = NAMED.search(str(x.get("id"))) if isinstance(x, dict) else None
        for shown in existing(x.get("places"), repo, module) if number else []:
            mine = found.setdefault(f"AC-{int(number[1])}", [])
            if shown not in mine and len(mine) < 10:
                mine.append(shown)
    return found


def complete(rows, proof, code):
    """The rows with the tests and the code of each criterion. proof: {criterion: {"tests": {name: how it failed}, "explained": reason}}, the
    runner's test-first proof; code: see places."""
    return [{"id": r["id"], "text": r["text"], "reason": r.get("reason", ""), "criteria": [
        {"id": c, "tests": sorted(proof.get(c, {}).get("tests") or {}), "met_before": bool(proof.get(c, {}).get("explained")), "code": code.get(c, [])}
        for c in r["criteria"]]} for r in rows]


def markdown(rows):
    """The completed table for the pull request, one row per criterion; "" without rows (a specification from before there was one)."""
    ticked = lambda names: ", ".join(f"`{cell(n).replace('`', chr(39))}`" for n in names)                                  # noqa: E731
    body = []
    for r in rows:
        about = f"**{cell(r['id'])}** {cell(r['text'])}" + (f"<br>**Not covered:** {cell(r['reason'])}" if r["reason"] else "")
        mine = [[c["id"], f"Test: {ticked(c['tests']) or 'not recorded'}<br>Code: "
                 + (ticked(c["code"]) or ("none needed, met before the change" if c["met_before"] else "not named by the review"))] for c in r["criteria"]]
        body += [[f"**{cell(r['id'])}**" if i else about, *m] for i, m in enumerate(mine or [["**None**", "-" if r["reason"] else "no reason was given"]])]
    if not body:
        return ""
    return ("## From requirement to test\n\nThe requirements and criteria are from the approved specification, the tests from the runner's proof that "
            "they failed before the code was written, and the code from the AI review.\n\n"
            + table(["Requirement", "Criterion", "Tests and code"], body) + "\n\n")
