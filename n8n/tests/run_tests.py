"""
End-to-end path tests for the CA workflows on the laptop stack (n8n + runner in simulation + Mailpit).

    python n8n/tests/run_tests.py                 # every scenario (about 20 minutes; most run in parallel)
    python n8n/tests/run_tests.py happy security  # only the named scenarios
    CA_LAYOUT=single python n8n/tests/run_tests.py   # the same tests against CA – all-in-one

Each scenario starts a real run through the Intake API, reads the real emails in Mailpit, opens and submits
the real decision pages, sends GitHub's webhook payloads signed with the GitHub App's webhook secret (as GitHub
does), and checks the run's record in the data tables through the n8n API. Nothing is mocked inside n8n; the
runner answers with its simulation (no AI, no cost), and checks a new client's GitHub access in simulation.

Needs: the stack running, n8n/deploy.py done, secrets/n8n_api_key, secrets/ca_api_token, secrets/ca_admin_token
and secrets/github-app/webhook-secret (python scripts/github_app_setup.py init makes one before the app exists).
Standard library only. Secret values are never printed.
"""
import concurrent.futures as cf
import hashlib
import hmac
import base64
import html
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import uuid
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
# 127.0.0.1, not localhost: Windows tries localhost's IPv6 address first, where Docker does not listen, and every request then takes 2 seconds
N8N = os.environ.get("N8N_URL", "http://127.0.0.1:5679").rstrip("/")
MAILPIT = os.environ.get("MAILPIT_URL", "http://127.0.0.1:8025").rstrip("/")
RUNNER_CONTAINER = os.environ.get("RUNNER_CONTAINER", "code-automation-runner-1")
SPEC = os.path.join(ROOT, "templates", "examples", "FS-SAL-07-credit-limit.md")
REPO = "sxt-torchminds/pilot-odoo20-addons"
LAYOUT = os.environ.get("CA_LAYOUT", "split")                 # split: the five CA workflows; single: CA – all-in-one
P = {"split": "ca", "single": "ca-all"}[LAYOUT]               # their web address prefix


def secret(name):
    with open(os.path.join(ROOT, "secrets", name), encoding="utf-8-sig") as f:
        return f.read().strip()


API_KEY, CA_TOKEN, ADMIN_TOKEN = secret("n8n_api_key"), secret("ca_api_token"), secret("ca_admin_token")
WEBHOOK_SECRET = secret(os.path.join("github-app", "webhook-secret"))
CODE_RUN_WF = {"split": "caCodeRun0000001", "single": "caAllInOne000001"}[LAYOUT]
PRINT = threading.Lock()
CATEGORIES = ["Enhancement", "Report", "Form", "Workflow", "Interface", "Conversion"]     # as the forms and pages show them, in this order


class Fail(AssertionError):
    pass


def check(cond, msg):
    if not cond:
        raise Fail(msg)


# ---------------------------------------------------------------- HTTP

def http(method, url, body=None, headers=None, form=None, timeout=60, raw=None):
    data = None
    h = dict(headers or {})
    if raw is not None:
        data = raw
        h.setdefault("Content-Type", "application/json")
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")


def api(method, path, body=None, query=None):
    url = f"{N8N}/api/v1{path}" + ("?" + urllib.parse.urlencode(query) if query else "")
    code, text = http(method, url, body, {"X-N8N-API-KEY": API_KEY, "Accept": "application/json"})
    if code >= 300:
        raise RuntimeError(f"n8n API {method} {path}: HTTP {code} {text[:300]}")
    return json.loads(text) if text else None


TABLE_IDS = {}


def table_id(name):
    if not TABLE_IDS:
        for t in api("GET", "/data-tables", query={"limit": 250})["data"]:
            TABLE_IDS[t["name"]] = t["id"]
    return TABLE_IDS[name]


def rows(tname, **eq):
    flt = {"type": "and", "filters": [{"columnName": k, "condition": "eq", "value": v} for k, v in eq.items()]}
    out, cursor = [], None
    while True:
        q = {"limit": 250, "filter": json.dumps(flt), "sortBy": "id:asc"}
        if cursor:
            q["cursor"] = cursor
        page = api("GET", f"/data-tables/{table_id(tname)}/rows", query=q)
        out += page["data"]
        cursor = page.get("nextCursor")
        if not cursor:
            return out


def run_row(run_id):
    r = rows("ca_runs", run_id=run_id)
    return r[0] if r else None


def events(run_id):
    return rows("ca_run_events", run_id=run_id)


def settings():
    return api("GET", f"/data-tables/{table_id('ca_settings')}/rows", query={"limit": 1})["data"][0]


def set_settings(**values):
    s = settings()
    api("PATCH", f"/data-tables/{table_id('ca_settings')}/rows/update", {
        "filter": {"type": "and", "filters": [{"columnName": "id", "condition": "eq", "value": s["id"]}]},
        "data": values})


# ---------------------------------------------------------------- runs, mail, decisions

def spec_doc(kind="FS", path=SPEC, name=None):
    with open(path, "rb") as f:
        raw = f.read()
    return {"kind": kind, "name": name or os.path.basename(path), "media_type": "text/markdown",
            "content_base64": base64.b64encode(raw).decode()}, hashlib.sha256(raw).hexdigest()


def start(mode, project, **over):
    doc, _ = spec_doc()
    body = {"client": "pilot", "project": project, "category": "enhancement", "priority": "normal",
            "mode": mode, "requested_by": "requester@code-automation.test", "documents": [doc]}
    body.update(over)
    code, text = http("POST", f"{N8N}/webhook/{P}/runs", body, {"X-CA-Token": CA_TOKEN})
    check(code == 202, f"intake answered {code}: {text[:300]}")
    return json.loads(text)["run_id"]


ANSWERED = {}   # run -> the tokens of the gates this script has answered


def execution_state(row):
    """What n8n says about the run's execution (running, waiting, success, canceled ...), or "gone". At a gate it is the one that waits
    there: n8n's Retry goes on in another one than the run started in."""
    waits = re.search(r"/webhook-waiting/(\d+)", row.get("resume_url") or "")
    code, text = http("GET", f"{N8N}/api/v1/executions/{waits[1] if waits else row['execution_id']}", headers={"X-N8N-API-KEY": API_KEY})
    check(code in (200, 404), f"n8n API, the execution of {row['run_id']}: HTTP {code} {text[:200]}")
    return json.loads(text)["status"] if code == 200 else "gone"


def missing(row):
    """What does not belong to the run's status yet, or "". n8n saves the status first. At a gate the events, the link's token with
    pending_since, and the email follow, and last the execution goes to sleep: only then the gate is open. At the end of a run the events and
    the last emails follow, and last the execution ends."""
    if row["status"].startswith("waiting: "):
        if not (row.get("pending_gate") and row.get("gate_token") and row.get("pending_since")):
            return "the gate has no link yet"
        if row["gate_token"] in ANSWERED.get(row["run_id"], ()):
            return "the run has not taken the last answer yet"
        state = execution_state(row)
        return "" if state == "waiting" else f"the execution does not wait at the gate, it is {state}"
    if row.get("finished_at"):
        state = execution_state(row)
        return f"the execution has not ended, it is {state}" if state in ("new", "running", "waiting") else ""
    return ""


def wait_for(run_id, want, timeout=300, what=None):
    """Waits until the run's status equals want (or matches it, if want is a function) and everything that belongs to it is there (missing):
    the gate is open, or the run has really ended."""
    end, last = time.time() + timeout, None
    while time.time() < end:
        row = run_row(run_id)
        last = row and row.get("status")
        if row and (want(row) if callable(want) else last == want):
            open_point = missing(row)
            if not open_point:
                return row
            last = f"{last}, but {open_point}"
        elif row and row.get("finished_at") and not callable(want):
            raise Fail(f"{run_id}: expected status '{want}', but the run finished as '{last}': {row.get('summary')}")
        time.sleep(1)
    raise Fail(f"{run_id}: no status '{what or want}' within {timeout} s (last: {last})")


def wait_until(ready, problem, timeout=60):
    """Waits until ready() is true, for what n8n saves or sends a moment later than what the test has seen already."""
    end = time.time() + timeout
    while not ready():
        check(time.time() < end, problem)
        time.sleep(1)


def new_row(run_id):
    """The record of a run that was just started: n8n answers the start before it has saved the run."""
    return wait_for(run_id, lambda row: True, timeout=60, what="any")


TEST_DOMAIN = "code-automation.test"


def test_settings():
    """What both suites change while they run, as {name: value before}: nothing goes to the real Google Drive, and the
    test people's email domain counts as a company domain. restore_settings puts it back."""
    s = settings()
    before = {"drive_enabled": bool(s.get("drive_enabled")), "email_domains": s.get("email_domains") or ""}
    set_settings(drive_enabled=False, email_domains=", ".join(filter(None, [before["email_domains"], TEST_DOMAIN])))
    return before


def admins():
    return [a.lower() for a in re.split(r"[;,\s]+", settings()["admin_emails"]) if a]


def to_of(msg):
    return sorted(t["Address"].lower() for t in msg["To"])


def mails(run_id, contains="", copies=False):
    """The run's emails, oldest first: the ones to the person who decides, or (copies) the admins' copies."""
    q = f'subject:"[{run_id}]"'
    res = json.loads(http("GET", f"{MAILPIT}/api/v1/search?" + urllib.parse.urlencode({"query": q, "limit": 200}))[1])
    msgs = [m for m in res.get("messages", []) if contains in m["Subject"] and (" Copy · " in m["Subject"]) == copies]
    return sorted(msgs, key=lambda m: m["Created"])


def mail_waiting(run_id, contains, timeout=120, copies=False):
    """The newest email of the run whose subject has this text, waiting for it (a Drive save can delay it)."""
    end = time.time() + timeout
    while True:
        found = mails(run_id, contains, copies)
        if found:
            return found[-1]
        if time.time() > end:
            raise Fail(f"{run_id}: no email '{contains}' within {timeout} s")
        time.sleep(1)


def mail_html(msg):
    return json.loads(http("GET", f"{MAILPIT}/api/v1/message/{msg['ID']}")[1])["HTML"]


PUBLIC = []   # n8n_url, read once


def decision_link(run_id, gate, reminder=False, over=False):
    """The email of the gate that is open now, and its link: the one with the run's current token. A gate that opens again sends a new link, and
    its earlier emails are still in the mailbox. over: the latest email of a gate that is no longer open, to read it or to try its old link.
    The link starts with n8n_url, the address for people's browsers; the tests ask the same n8n at N8N."""
    if not PUBLIC:
        PUBLIC.append(settings()["n8n_url"].rstrip("/"))
    end, why = time.time() + 60, "the run is not there"
    while time.time() < end:
        row = run_row(run_id)
        if row and not over:
            why = missing(row) if row.get("pending_gate") == gate else f"the run is {row['status']}"
        if over or row and not why:
            why = "no email has its link"
            for m in reversed(mails(run_id)):
                if ("] Reminder ·" in m["Subject"]) != reminder:
                    continue
                for href in re.findall(r'href="([^"]+/webhook/' + P + r'/decision\?[^"]+)"', mail_html(m)):
                    href = html.unescape(href)
                    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(href).query))
                    if q.get("gate") == gate and (over or q.get("token") == row["gate_token"]):
                        check(href.startswith(PUBLIC[0] + "/webhook/"), f"{run_id}: the link of {gate} does not start with n8n_url: {href.split('?')[0]}")
                        return m, N8N + href[len(PUBLIC[0]):]
        time.sleep(1)
    raise Fail(f"{run_id}: no {'reminder' if reminder else 'gate'} email for {gate}: {why}")


def decide(run_id, gate, fields, expect=200):
    """Answers the open gate on its page. A page without a form is the confirmation: from then on the gate is not open any more (missing)."""
    msg, link = decision_link(run_id, gate)
    code, page = http("GET", link)
    check(code == 200, f"{run_id}: decision page for {gate} answered {code}")
    check("<form" in page and "Code automation" in page, f"{run_id}: decision page for {gate} has no form")
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(link).query))
    # like a browser: preselected choices are sent unless the test picks another
    preset = {k: html.unescape(v) for k, v in
              re.findall(r'<input type="radio" name="([^"]+)" value="([^"]*)"[^>]*\bchecked', page)}
    code, page = http("POST", link.split("?")[0], form={**q, **preset, **fields})
    check(code == expect, f"{run_id}: answering {gate} gave {code}, expected {expect}: {strip(page)[:300]}")
    if code == 200 and "<form" not in page:
        ANSWERED.setdefault(run_id, set()).add(q["token"])
    return link, page


def attachments(msg):
    return json.loads(http("GET", f"{MAILPIT}/api/v1/message/{msg['ID']}")[1]).get("Attachments") or []


def attachment_text(msg, name):
    full = json.loads(http("GET", f"{MAILPIT}/api/v1/message/{msg['ID']}")[1])
    part = [a for a in full.get("Attachments") or [] if a["FileName"] == name]
    check(part, f"no attachment {name!r}: {[a['FileName'] for a in full.get('Attachments') or []]}")
    return http("GET", f"{MAILPIT}/api/v1/message/{msg['ID']}/part/{part[0]['PartID']}")[1]


def check_formatted(html, where):
    """The simulated spec's field table and code block are shown as such, never as raw Markdown."""
    check(re.search(r"<th[^>]*>(<b>)?Field<", html) and re.search(r"<td[^>]*><code[^>]*>(<span[^>]*>)?x_credit_limit<", html),
          f"{where}: the spec's field table is not a table")
    check(re.search(r"<code[^>]*>(<span[^>]*>)?0\|none(</span>)?</code> = no limit</td>", html), f"{where}: a | inside code split the table cell")
    check(re.search(r"(<pre|Consolas)[^>]*>[^<]*sale_order\.py", html), f"{where}: the spec's code block is not a code block")
    check("|---" not in html and "```" not in html, f"{where}: raw Markdown is left in the text")


def docx_tables(msg, name):
    """The tables of an attached Word file: each a list of rows, each a list of cell texts."""
    full = json.loads(http("GET", f"{MAILPIT}/api/v1/message/{msg['ID']}")[1])
    part = next(a for a in full["Attachments"] if a["FileName"] == name)
    with urllib.request.urlopen(f"{MAILPIT}/api/v1/message/{msg['ID']}/part/{part['PartID']}", timeout=60) as r:
        xml = zipfile.ZipFile(io.BytesIO(r.read())).read("word/document.xml").decode("utf-8")
    check("|---" not in xml and "```" not in xml, f"{name}: raw Markdown is left in the Word file")
    cells = lambda row: ["".join(re.findall(r"<w:t(?: [^>]*)?>([^<]*)</w:t>", c)) for c in re.findall(r"<w:tc>.*?</w:tc>", row, re.S)]
    return [[cells(r) for r in re.findall(r"<w:tr[ >].*?</w:tr>", t, re.S)] for t in re.findall(r"<w:tbl>.*?</w:tbl>", xml, re.S)]


def check_docx(msg, name):
    tables = docx_tables(msg, name)
    check(any(t[0] == ["Field", "Type", "Rule"] and len(t) == 3 and t[1][0] == "x_credit_limit" for t in tables),
          f"{name}: the spec's field table is not a Word table: {tables}")
    check(any(len(t) == 1 and len(t[0]) == 1 and "action_confirm" in t[0][0] for t in tables),
          f"{name}: the spec's code block is not in its own box: {tables}")


def github_check(simulate, grace=0):
    code, _ = http("POST", f"{N8N}/webhook/{P}/admin/github-check", {"grace_minutes": grace, "simulate": simulate},
                   {"X-CA-Token": CA_TOKEN})
    check(code == 200, f"the GitHub check webhook answered {code}")
    time.sleep(6)


def notes_of(request_id):
    return [(n["gate"], n["outcome"], n["note"]) for n in runner_request(request_id)["input"].get("notes", [])]


def strip(page):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page))).replace("\xa0", " ")


def kinds(run_id):
    return [(e["kind"], e.get("stage") or "", e.get("gate") or "", e.get("outcome") or "") for e in events(run_id)]


def github(event, payload, key=None, signature=None):
    """Delivers a webhook as GitHub does: the exact bytes, signed with HMAC-SHA256 (X-Hub-Signature-256)."""
    raw = json.dumps(payload, separators=(",", ":")).encode()
    sig = signature if signature is not None else \
        "sha256=" + hmac.new((key or WEBHOOK_SECRET).encode(), raw, hashlib.sha256).hexdigest()
    headers = {"X-GitHub-Event": event, "X-GitHub-Delivery": str(uuid.uuid4()), "User-Agent": "GitHub-Hookshot/test"}
    if sig:
        headers["X-Hub-Signature-256"] = sig
    return http("POST", f"{N8N}/webhook/{P}/github", headers=headers, raw=raw)


def pr_payload(run_id, action, merged=False, repo=REPO, branch=None, sha=None):
    """sha: the commit the pull request ends on. For a merge of a test run, another commit than the run's makes the
    runner simulate a merge that cannot be verified (no approval, a commit added after the checks)."""
    return {"action": action, "repository": {"full_name": repo}, "sender": {"login": "dev-b"},
            "pull_request": {"html_url": f"https://github.com/{repo}/pull/1", "merged": merged,
                             "merged_by": {"login": "dev-b"} if merged else None,
                             "head": {"ref": branch or f"run/{run_id}", **({"sha": sha} if sha else {})}}}


def review_payload(run_id, state, body):
    p = pr_payload(run_id, "submitted")
    p["pull_request"]["number"] = 1
    p["review"] = {"id": 9001, "state": state, "body": body, "user": {"login": "dev-c"}}
    return p


def to_gate5_and_done(run_id, keep=("M2",), **own):
    """From Gate 5 open: keep the named lessons (M2 edited), reject the rest, add a lesson when given (own_lesson,
    own_level), wait for done."""
    wait_for(run_id, "waiting: Gate 5")
    fields = {}
    for cid in ("M1", "M2"):
        fields[f"{cid}__decision"] = "Keep" if cid in keep else "Reject"
        fields[f"{cid}__level"] = "client" if cid == "M1" else "project"
        fields[f"{cid}__statement"] = ("In Odoo 16 views use <tree>, not <list> (edited by the curator)."
                                       if cid == "M2" else "Pilot client: credit limit is per company.")
    decide(run_id, "gate5", {**fields, **own})
    return wait_for(run_id, "done")


def close(run_id):
    """Ends a test run that waits at Gate 1 or Gate 3 (approve, then close the pull request), so no test run stays open."""
    row = wait_for(run_id, lambda r: r["status"] in ("waiting: Gate 1", "waiting: Gate 3"), what="Gate 1 or Gate 3")
    if row["status"] == "waiting: Gate 1":
        decide(run_id, "gate1", {"decision": "Approve", "comment": ""})
        wait_for(run_id, "waiting: Gate 3")
    decide(run_id, "gate3", {"outcome": "Closed without merging", "comment": "End of test."})
    wait_for(run_id, "closed: not merged")


# ---------------------------------------------------------------- scenarios

def t_happy():
    """All gates by the decision pages: questions-free path, Gate 4 released, one lesson kept (edited) and one added."""
    run = start("sim-pass", "Happy path")
    row, pilot = wait_for(run, lambda r: True, what="the run's record"), rows("ca_clients", client="pilot")[0]
    check(row["base_branch"] == pilot["default_branch"], "no base branch given, but the run did not use the client's default")
    profile = {k: pilot[k] for k in ("code_repo", "memory_repo", "system", "version", "edition")}
    check({k: row[k] for k in profile} == profile, f"the run did not keep the client's profile: {row}")
    check(runner_request(f"{run}-analyse-1")["client_profile"] == profile, "the stage request lacks the client profile")
    started = mails(run, "Your run has started")
    check(started, "no 'run started' email")
    wait_for(run, "waiting: Gate 1")
    msg, link = decision_link(run, "gate1")
    check("%%DRIVE%%" not in mail_html(msg) and "%%DRIVE%%" not in http("GET", link)[1], "Drive placeholder left in Gate 1")
    check(not attachments(msg), "a Gate 1 email without Drive carries an attachment")
    check("draft v1" in strip(mail_html(msg)), "Gate 1 does not name the draft version")
    check_formatted(mail_html(msg), "the Gate 1 email")
    check_formatted(http("GET", link)[1], "the Gate 1 page")
    # each requirement without a criterion, or covered only in part, with its reason; the whole table is in the draft
    for where, page in (("email", strip(mail_html(msg))), ("page", strip(http("GET", link)[1]))):
        for part in ("Requirements of the specification 2 of 3 requirements have acceptance criteria.", "Not covered, and why REQ-1 A record that breaks the rule",
                     "AC-1, AC-2 The email to the finance team is left to a later project.", "None A speed goal: it depends on the client's server",
                     "Requirements and acceptance criteria Every requirement of the specification documents", "REQ-2 Records that follow the rule work as in standard Odoo. AC-3"):
            check(part in page, f"the Gate 1 {where} lacks {part!r}: {page[:2500]}")
        for part in ("Playbook checklist The design settles 2 of 3 points of the playbook.", "domain-3 Does it change data that is already stored? Does not apply The new field starts empty",
                     "domain-2 Who may see and use it, and does it differ per company? Asked The override group, for all companies"):
            check(part in page, f"the Gate 1 {where} lacks {part!r}: {page[:3500]}")
        check("does not fit the draft" not in page and "is not complete" not in page, f"the Gate 1 {where} speaks of a problem")
        check("icence" not in page.replace("Licence: LGPL-3.", ""), f"the Gate 1 {where} speaks of licences without a reason")
    decide(run, "gate1", {"decision": "Approve", "comment": ""})
    wait_for(run, "waiting: Gate 3")
    msg, link = decision_link(run, "gate3")
    for where, page in (("email", strip(mail_html(msg))), ("page", strip(http("GET", link)[1]))):
        for part in ("Playbook checklist of the review The code follows 2 of 4 points of the playbook, and 1 need no code.", "Look at the others:",
                     "domain-review-1 Can any path go around a rule that must always hold? Open An import writes the state directly."):
            check(part in page, f"the Gate 3 {where} lacks {part!r}: {page[:3500]}")
        check("is not complete" not in page and "domain-1" not in page, f"the Gate 3 {where} shows more than what a person has to look at")
    _, page = decide(run, "gate3", {"outcome": "Merged", "comment": ""})
    check("Thank you" in page, "no confirmation page")
    wait_for(run, "waiting: Gate 4")
    msg, link = decision_link(run, "gate4")
    for where, page in (("email", strip(mail_html(msg))), ("page", strip(http("GET", link)[1]))):
        for part in ("A person must check The automatic checks cannot show these.", "only the manager sees the button", "Print the order as a PDF and compare it with the client"):
            check(part in page, f"the Gate 4 {where} lacks {part!r}: {page[:2500]}")
    decide(run, "gate4", {"outcome": "Released", "defects": "0", "comment": ""})
    wait_for(run, "waiting: Gate 5")
    msg, link = decision_link(run, "gate5")
    page = http("GET", link)[1]
    levels = re.findall(r'name="M1__level" value="([^"]*)"', page)
    check(levels == ["client", "project"], f"the Gate 5 levels are {levels}")
    check("Add your own lesson" in page and "lobal" not in strip(page) and "lobal" not in strip(mail_html(msg)),
          "the Gate 5 page or email still speaks of a global level, or lacks the submitter's own lesson")
    check(all("as-built specification of this run is saved there too" in strip(x) for x in (page, mail_html(msg))), "Gate 5 does not say that the spec is saved")
    row = to_gate5_and_done(run, own_lesson="  Dates are shown as DD/MM/YYYY.\nAlso in reports.  ", own_level="project")
    check(row["gate5"].startswith("1 of 2 kept, 1 added"), f"gate5: {row['gate5']}")
    check(row["gate1"].startswith("approved") and "merged" in row["gate3"] and "released" in row["gate4"], f"gate columns: {row}")
    # the figures of the final commit, with the reviewer's fixes, not the build's
    check(row["gate2"].startswith("passed") and "5 of 5 passed" in row["gate2"], f"gate2: {row['gate2']}")
    gate3 = strip(mail_html(decision_link(run, "gate3", over=True)[0]))
    check("93% (80% needed)" in gate3 and "91%" not in gate3, "Gate 3 shows the checks from before the review's fixes")
    check("upgrade Passed main's version" in gate3 and "standard tests Passed 12 test(s)" in gate3 and "upgrade ok (main's version" in row["gate2"],
          f"Gate 3 or the record lacks the upgrade and regression checks: {gate3[:1500]}")
    check(row["rounds_analyse"] == 1 and row["rounds_build"] == 1, "rounds")
    check(row["pr_url"] and row["branch"] == f"run/{run}" and row["commit"], "branch/pr/commit")
    check(not row["gate_token"] and not row["pending_gate"], "token not cleared")
    mem = rows("ca_memory_decisions", run_id=run)
    check(sorted((m["candidate_id"], m["decision"]) for m in mem) == [("M1", "rejected"), ("M2", "kept, edited"), ("OWN1", "added")], f"memory {mem}")
    entries = runner_request(f"{run}-remember-1")["input"]["entries"]
    check([(e["id"], e["level"], e["added"]) for e in entries] == [("M2", "project", False), ("OWN1", "project", True)]
          and entries[1]["statement"].replace("\r\n", "\n") == "Dates are shown as DD/MM/YYYY.\nAlso in reports." and entries[1]["curator"],
          f"remember entries: {entries}")
    # the as-built spec goes with the lessons, with what its header in the client's memory names
    spec = runner_request(f"{run}-remember-1")["input"]["as_built"]
    check(spec["text"].startswith("# As-built spec: Happy path") and {k: spec[k] for k in ("module_version", "pull_request", "commit")}
          == {"module_version": "20.0.1.0.0", "pull_request": row["pr_url"], "commit": row["commit"]} and spec["module"], f"as-built spec: {spec}")
    # and what is filed below it: the release notes, and what a deployment needs
    check(spec["release_notes"] == f"- New module {spec['module']}." and spec["deployment"].startswith(f"- **Module:** `{spec['module']}`, version 20.0.1.0.0"), f"below the spec: {spec}")
    spec_file = f"projects/happy-path/specs/{run}.md"
    check(row["summary"] == "2 lessons and the as-built spec committed to the memory repo (simulated).", row["summary"])
    check(any(k[0] == "stage sent" and k[1] == "remember" for k in kinds(run)), "remember not sent")
    remember = [e for e in events(run) if e["kind"] == "stage result" and e["stage"] == "remember"]
    check(remember and remember[-1]["outcome"] == "done", "remember result")
    done = mails(run, "The run is complete")
    check(done, "no done email")
    body = strip(mail_html(done[-1]))
    check("M2 (project, edited), OWN1 (project, added)" in body and "Gate 4" in body, "done email lacks lessons or decisions")
    check(f"As-built specification {spec_file} in the client's memory" in body, f"the done email does not say where the spec is: {body[:1500]}")
    # the run report: figures in the record, a summary in the email, the full report attached
    check(row["cost_usd"] == 4.23 and row["cost_by_stage"] == "analyse 0.84 · build 2.37 · review 0.61 · retro 0.33 · remember 0.08",
          f"cost figures: {row['cost_usd']} / {row['cost_by_stage']}")
    check(row["files_changed"].count("\n") == 2 and row["agent_minutes"] is not None, f"files/agent time: {row}")
    check("Time and agent cost by stage" in body and "sample figures" in body and "Release notes" in body
          and "Files changed" in body, "the done email lacks the run report summary")
    check("Opus 5.5, high" in body and "Sonnet 5.5, medium" in body, "the done email lacks the model and effort per stage")
    report = attachment_text(done[-1], f"{run} run report.html")
    for part in ("RUN REPORT", "What changed", "Gate 2: automated checks", "Decisions", "Time and agent cost",
                 "Lessons (Gate 5)", "Review findings", "Release notes", "As-built technical specification",
                 "/models/sale_order.py", "USD 4.23", "Opus&nbsp;5.5,&nbsp;high", "Model"):
        check(part in report, f"the run report lacks {part!r}")
    check_formatted(report, "the run report")
    for part in (f"Deployment and release notes What to do in production, read by the runner from the merged module. Module: {spec['module']}, version 20.0.1.0.0",
                 "Install: the module is new", "New Python packages: num2words", f"New user groups: Credit limit manager ({spec['module']}.", f"Release notes New module {spec['module']}."):
        check(part in re.sub(r"(?<=\() | (?=[,.)])", "", strip(report)), f"the run report lacks {part!r}: {strip(report)[:2500]}")
    check(strip(report).count("Release notes") == 1 and strip(report).index("Deployment and release notes") < strip(report).index("What changed"), "the release notes are not in one place")
    check("what to do at deployment" in body, "the done email does not say that the report has it")
    for part in ("From requirement to test The requirements and criteria are from the approved specification", "AC-1 Test: TestCreditLimit.test_ac1_blocked Code: x_happy_path/models/sale_order.py: SaleOrder.action_confirm",
                 "Not covered: The email to the finance team", "AC-3 Test: TestCreditLimit.test_ac3_standard Code: not named by the review", "Not covered: A speed goal"):
        check(part in strip(report), f"the run report lacks {part!r}: {strip(report)[:4000]}")
    for part in ("Playbook checklist of the review Whether the code follows each point", "domain-1 Which standard model is the business object already? Followed The module extends sale.order. x_happy_path/models/sale_order.py: SaleOrder",
                 "Needs no code The new field starts empty.", "Open An import writes the state directly."):
        check(part in strip(report), f"the run report lacks {part!r}: {strip(report)[:6000]}")
    check(f"As-built specification {spec_file} in the client's memory" in strip(report), f"the report does not say where the spec is: {strip(report)[:1200]}")
    # which code worked on the run, and how often the agent ran the checks in the build
    now = runner_version()
    check(row["runner_versions"] == f"{now}: analyse, build, review, retro, remember", f"versions: {row['runner_versions']}")
    check((row["build_checks"], row["build_checks_each"]) == (2, "2"), f"checks: {row['build_checks']} / {row['build_checks_each']}")
    check(f"Runner version {now}" in strip(report) and "Checks run by the agent 2 in the build" in strip(report), f"the report lacks them: {strip(report)[:900]}")
    # the document arrived intact on the runner
    _, sha = spec_doc()
    out = subprocess.run(["docker", "exec", RUNNER_CONTAINER, "sh", "-c", f"sha256sum /work/{run}/spec/FS-*"],
                         capture_output=True, text=True).stdout
    check(sha in out, f"document checksum on the runner does not match ({out.strip()[:80]})")
    return run


def runner_version():
    """What the running runner says about its own code."""
    out = subprocess.run(["docker", "exec", RUNNER_CONTAINER, "python3", "-c",
                          "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8000/health').read().decode())"], capture_output=True, text=True).stdout
    return json.loads(out)["runner_version"]


def t_questions_reject():
    """Questions at analyse, answers loop, Gate 1 reject with comment, round counting."""
    run = start("sim-questions", "Questions and Gate 1 reject")
    wait_for(run, "waiting: Questions")
    decide(run, "questions", {"answers": "1. Per company.\n2. Block the confirmation."})
    wait_for(run, "waiting: Gate 1")
    msg, _ = decision_link(run, "gate1")
    check("Answers taken into account" in strip(mail_html(msg)), "answers not echoed in the spec draft")
    decide(run, "gate1", {"decision": "Request changes", "comment": ""}, expect=400)          # comment required
    decide(run, "gate1", {"decision": "Request changes", "comment": "Add a test for zero limits."})
    wait_for(run, lambda r: r["status"] == "waiting: Gate 1" and r["rounds_analyse"] == 2, what="Gate 1, round 2")
    msg, _ = decision_link(run, "gate1")                            # the second Gate 1 email
    check("Add a test for zero limits." in strip(mail_html(msg)), "Gate 1 feedback not sent to analyse")
    check("draft v2" in strip(mail_html(msg)), "the second draft is not called v2")
    second = runner_request(f"{run}-analyse-3")["input"]           # analyse-2 answered the questions
    check(second.get("feedback", [{}])[0].get("outcome") == "Request changes" and "notes" not in second,
          f"a change request must reach analyse as feedback, not as a note: {second}")
    check("changes requested" in run_row(run)["gate1"] and "(TS draft v1)" in run_row(run)["gate1"],
          f"Gate 1 record: {run_row(run)['gate1']}")
    decide(run, "gate1", {"decision": "Approve", "comment": ""})
    wait_for(run, "waiting: Gate 3")
    decide(run, "gate3", {"outcome": "Closed without merging", "comment": "Superseded."})
    row = wait_for(run, "closed: not merged")
    check(row["rounds_analyse"] == 2 and row["gate1"].count("|") == 1, f"rounds/gate1: {row['rounds_analyse']} {row['gate1']}")
    check(mails(run, "closed at Gate 3"), "no closed email")


def t_requirements():
    """A draft without a list of requirements (as before there was one) looks as it did. A list that still has mistakes: Gate 1 says which.
    A run that ends before the review reports what the draft planned."""
    def without():
        run = start("sim-pass", "Older draft [no-list]")
        wait_for(run, "waiting: Gate 1")
        msg, link = decision_link(run, "gate1")
        for word in ("Requirement", "glossary", "Playbook checklist"):
            check(word not in strip(mail_html(msg)) + strip(http("GET", link)[1]), f"Gate 1 speaks of a {word} that the runner said nothing about")
        decide(run, "gate1", {"decision": "Approve", "comment": ""})
        wait_for(run, "waiting: Gate 3")
        msg, link = decision_link(run, "gate3")
        check("Playbook checklist" not in strip(mail_html(msg)) + strip(http("GET", link)[1]), "Gate 3 speaks of a checklist that the runner said nothing about")
        close(run)
        report = strip(attachment_text(mail_waiting(run, "closed"), f"{run} run report.html"))
        check("Gate 2: automated checks" in report and "equirement" not in report, f"the report speaks of requirements: {report[:3000]}")
        check("Playbook checklist" not in report, "the report speaks of a checklist that the runner said nothing about")

    def wrong():
        run = start("sim-pass", "Mistakes [wrong-list]")
        wait_for(run, "waiting: Gate 1")
        msg, link = decision_link(run, "gate1")
        for page in (strip(mail_html(msg)), strip(http("GET", link)[1])):
            for part in ("The list of requirements does not fit the draft.", "REQ-1 names AC-9, which the specification does not have", "AC-2: no requirement leads to it",
                         "REQ-3 has no acceptance criterion and no reason", "None no reason was given", "The playbook checklist is not complete.",
                         "domain-1 has no answer: Which standard model is the business object already?", "No answer no reason was given"):
                check(part in page, f"Gate 1 lacks {part!r}: {page[:2500]}")
        decide(run, "gate1", {"decision": "Reject", "comment": "The list is not right."})
        wait_for(run, "rejected: Gate 1")
        report = strip(attachment_text(mail_waiting(run, "rejected at Gate 1"), f"{run} run report.html"))
        for part in ("Requirements and acceptance criteria From the last specification draft.", "Requirement What it asks for", "None no reason was given",
                     "As-built specification none: the run ended before it was written"):
            check(part in report, f"the report lacks {part!r}: {report[:3000]}")
        check("From requirement to test" not in report, "tests and code are shown, but there was no review")

    def gaps():
        run = start("sim-pass", "Gaps [review-gaps]")
        wait_for(run, "waiting: Gate 1")
        decide(run, "gate1", {"decision": "Approve", "comment": ""})
        wait_for(run, "waiting: Gate 3")
        msg, link = decision_link(run, "gate3")
        for page in (strip(mail_html(msg)), strip(http("GET", link)[1])):
            for part in ("The checklist of the review is not complete.", 'domain-1 says "followed" but names no place in the module that exists', "domain-2 has no answer: Who may see",
                         "The code follows 1 of 4 points", "Look at the others:", "No answer no reason was given"):
                check(part in page, f"Gate 3 lacks {part!r}: {page[:2500]}")
        close(run)
        report = strip(attachment_text(mail_waiting(run, "closed"), f"{run} run report.html"))
        check("Not complete: domain-1 says" in report, f"the report does not say what is missing: {report[:4000]}")

    for scenario in (without, wrong, gaps):
        scenario()


def t_gate1_reject():
    """Gate 1 reject: a comment is required; the run closes without building, and the requester is told why."""
    run = start("sim-pass", "Gate 1 reject")
    wait_for(run, "waiting: Gate 1")
    decide(run, "gate1", {"decision": "Reject", "comment": ""}, expect=400)
    _, page = decide(run, "gate1", {"decision": "Reject", "comment": "Duplicate of the credit check delivered last month."})
    check("The run is closed" in strip(page), "the confirmation page does not say the run is closed")
    row = wait_for(run, "rejected: Gate 1")
    check(row["finished_at"] and not row["gate_token"], "a rejected run still has an open gate")
    check("Duplicate of the credit check" in row["summary"] and row["gate1"].startswith("rejected"), f"record: {row}")
    check(not any(k[0] == "stage sent" and k[1] == "build" for k in kinds(run)), "a rejected spec was built")
    body = strip(mail_html(mails(run, "rejected at Gate 1")[-1]))
    check("Duplicate of the credit check" in body, "the rejection email lacks the reason")


def t_notes():
    """A note given with an answer that sends nothing back reaches every later stage: Gate 1 approve, retry, Gate 3
    merged, Gate 4 released. A lesson added at Gate 5 is saved although every proposed one is rejected."""
    run = start("sim-review-retry", "Notes for the agent")
    wait_for(run, "waiting: Gate 1")
    decide(run, "gate1", {"decision": "Approve", "comment": "Use the parent company's credit limit."})
    g1 = ("gate1", "Approve", "Use the parent company's credit limit.")
    wait_for(run, "waiting: Retry")
    check(notes_of(f"{run}-build-1") == [g1], f"build notes: {notes_of(f'{run}-build-1')}")
    decide(run, "retry", {"decision": "Retry", "comment": "GitHub was down; it is back."})
    rt = ("retry", "Retry", "GitHub was down; it is back.")
    wait_for(run, "waiting: Gate 3")
    check(notes_of(f"{run}-review-2") == [g1, rt], f"retried review notes: {notes_of(f'{run}-review-2')}")
    check(notes_of(f"{run}-review-1") == [g1], "the first review attempt changed")
    decide(run, "gate3", {"outcome": "Merged", "comment": "Remember: the client reviews on Fridays."})
    wait_for(run, "waiting: Gate 4")
    decide(run, "gate4", {"outcome": "Released", "defects": "0", "comment": "Client asked for the same check on invoices."})
    wait_for(run, "waiting: Gate 5")
    retro = notes_of(f"{run}-retro-1")
    check([n[0] for n in retro] == ["gate1", "retry", "gate3", "gate4"], f"retro notes: {retro}")
    decide(run, "gate5", {"M1__decision": "Reject", "M1__level": "client", "M1__statement": "x",
                          "M2__decision": "Reject", "M2__level": "client", "M2__statement": "y",
                          "own_lesson": "The client reviews on Fridays."})
    row = wait_for(run, "done")
    check(row["gate5"].startswith("0 of 2 kept, 1 added"), f"gate5: {row['gate5']}")
    remember = runner_request(f"{run}-remember-1")["input"]
    check([n["gate"] for n in remember["notes"]] == ["gate1", "retry", "gate3", "gate4"]
          and [(e["id"], e["statement"], e["level"]) for e in remember["entries"]] == [("OWN1", "The client reviews on Fridays.", "client")],
          f"remember input: {remember}")


DRIVE_ROOT = os.environ.get("CA_DRIVE_ROOT", "")   # a real Drive folder ID: tests the Drive copy against Google


def t_drive():
    """Gate 1 with Google Drive: without a folder ID, and with Google refusing (credential not connected), the gate
    still goes out, says why there is no copy and logs it. With CA_DRIVE_ROOT set (Drive connected), the draft is
    saved, linked, attached as Word, and the decision names its Drive revision."""
    old = {k: settings().get(k) for k in ("drive_enabled", "drive_root_folder_id")}
    try:
        set_settings(drive_enabled=True, drive_root_folder_id="")
        no_root = start("sim-pass", "Drive: no folder ID")
        set_settings(drive_root_folder_id=DRIVE_ROOT or "TESTnotARealFolder0000")
        other = start("sim-pass", "Drive: real folder" if DRIVE_ROOT else "Drive: Google refuses")
    finally:
        set_settings(drive_enabled=bool(old["drive_enabled"]), drive_root_folder_id=old["drive_root_folder_id"] or "")
    wait_for(no_root, "waiting: Gate 1")
    msg, link = decision_link(no_root, "gate1")
    check("could not be saved" in strip(mail_html(msg)) and "no Drive folder is set" in strip(mail_html(msg)),
          "the email does not say why there is no Drive copy")
    reason = [e for e in events(no_root) if e["kind"] == "document not saved"][0]["detail"]
    check("drive_root_folder_id" in reason, f"the run log does not give the technical reason: {reason}")
    check("could not be saved" in strip(http("GET", link)[1]), "the decision page does not say why there is no Drive copy")
    check(("document not saved", "analyse", "gate1", "TS draft v1") in kinds(no_root), f"not logged: {kinds(no_root)}")
    close(no_root)
    end = mails(no_root, "closed at Gate 3")[-1]
    check("run report could not be saved in Google Drive" in strip(mail_html(end)), "the closing email does not say the report is not in Drive")
    check([a["FileName"] for a in attachments(end)] == [f"{no_root} run report.html"], "the report is not attached as a web page")
    check(any(k[0] == "document not saved" and k[3] == "Run report" for k in kinds(no_root)), "the report's Drive failure is not logged")
    wait_for(other, "waiting: Gate 1", timeout=180)
    msg, link = decision_link(other, "gate1")
    if not DRIVE_ROOT:
        # Google refuses the fake folder: "not connected" while the credential is not connected, "not found" once it is
        said = strip(mail_html(msg))
        check(("not connected to the automation yet" in said or "Drive folder for the client folders was not found" in said)
              and not attachments(msg), f"Google's refusal is not reported in plain words: {said[:300]}")
        check(any(k[0] == "document not saved" for k in kinds(other)), "Google's refusal is not logged")
        close(other)
        end = strip(mail_html(mail_waiting(other, "closed at Gate 3")))
        check("run report could not be saved" in end and ("not connected to the automation yet" in end
              or "Drive folder for the client folders was not found" in end), "the report's Drive refusal is not explained")
        with PRINT:
            print("       drive: the success path needs a real Drive folder: "
                  "set CA_DRIVE_ROOT=<folder id> and run this scenario again", flush=True)
        return
    body = strip(mail_html(msg))
    check("saved in the client's Google Drive folder" in body, "the email does not link the Drive copy")
    files = attachments(msg)
    check(len(files) == 1 and files[0]["FileName"] == f"{other} TS draft v1.docx" and files[0]["Size"] > 2000,
          f"Word attachment: {files}")
    check_docx(msg, f"{other} TS draft v1.docx")
    check(re.search(r'href="https://docs\.google\.com/document/', mail_html(msg)), "no link to the Google Doc")
    check(run_row(other)["drive_folder"].startswith("https://drive.google.com/"), "ca_runs.drive_folder not set")
    check(any(k[0] == "document saved" for k in kinds(other)), "the saved document is not logged")
    decide(other, "gate1", {"decision": "Request changes", "comment": "Second draft for the Drive test."})
    wait_for(other, lambda r: r["status"] == "waiting: Gate 1" and r["rounds_analyse"] == 2, what="Gate 1, draft 2")
    msg2, _ = decision_link(other, "gate1")           # the second Gate 1 email
    check([a["FileName"] for a in attachments(msg2)] == [f"{other} TS draft v2.docx"], "draft 2 is not attached as v2")
    check("Drive revision" in run_row(other)["gate1"], f"the decision does not name the Drive revision: {run_row(other)['gate1']}")
    close(other)
    end = mail_waiting(other, "closed at Gate 3")
    check([a["FileName"] for a in attachments(end)] == [f"{other} run report.docx"], f"report attachment: {attachments(end)}")
    check("The run report is saved in the client's Google Drive folder" in strip(mail_html(end))
          and re.search(r'href="https://docs\.google\.com/document/', mail_html(end)),
          "the closing email does not link the report's Drive copy")
    check(any(k[0] == "document saved" and k[3] == "Run report" for k in kinds(other)), "the report's Drive copy is not logged")


def t_build_loops():
    """Questions at build, Gate 3 changes requested, Gate 4 UAT failed, every lesson rejected."""
    run = start("sim-build-questions", "Build loops")
    wait_for(run, "waiting: Gate 1")
    decide(run, "gate1", {"decision": "Approve", "comment": ""})
    wait_for(run, "waiting: Questions")
    decide(run, "questions", {"answers": "Use the partner's company."})
    wait_for(run, "waiting: Gate 3")
    decide(run, "gate3", {"outcome": "Changes requested", "comment": ""}, expect=400)
    decide(run, "gate3", {"outcome": "Changes requested", "comment": "Rename the field."})
    wait_for(run, lambda r: r["status"] == "waiting: Gate 3" and r["rounds_build"] == 2, what="Gate 3, build round 2")
    decide(run, "gate3", {"outcome": "Merged", "comment": ""})
    wait_for(run, "waiting: Gate 4")
    decide(run, "gate4", {"outcome": "UAT failed", "defects": "2", "comment": "Limit ignored for credit notes."})
    wait_for(run, lambda r: r["status"] == "waiting: Gate 3" and r["rounds_build"] == 3, what="Gate 3, build round 3")
    builds = [e for e in events(run) if e["kind"] == "stage result" and e["stage"] == "build" and e["outcome"] == "done"]
    check(len(builds) == 3, f"expected 3 builds, got {len(builds)}")
    decide(run, "gate3", {"outcome": "Merged", "comment": ""})
    wait_for(run, "waiting: Gate 4")
    decide(run, "gate4", {"outcome": "Released", "defects": "0", "comment": ""})
    wait_for(run, "waiting: Gate 5")
    row = to_gate5_and_done(run, keep=())
    check(row["summary"] == "Every proposed lesson was rejected at Gate 5. The as-built spec was committed to the memory repo (simulated).", f"summary: {row['summary']}")
    sent = [k for k in kinds(run) if k[0] == "stage sent" and k[1] in ("retro", "remember")]
    remember = runner_request(f"{run}-remember-1")["input"]
    check(len(sent) == 2 and remember["entries"] == [] and remember["as_built"]["commit"] == row["commit"],
          f"after a failed UAT, one retro and one spec, of the last commit: {sent} {remember}")
    # what people asked for after Gate 1 reaches the build, and the review and the retro after it
    asked = lambda request_id: [(f["gate"], f["outcome"]) for f in runner_request(request_id)["input"].get("feedback", [])]
    gate3, gate4 = ("gate3", "Changes requested"), ("gate4", "UAT failed")
    for request_id, want in (("review-1", []), ("build-3", [gate3]), ("review-2", [gate3]), ("build-4", [gate3, gate4]),
                             ("review-3", [gate3, gate4]), ("retro-1", [gate3, gate4])):
        check(asked(f"{run}-{request_id}") == want, f"{request_id} got {asked(f'{run}-{request_id}')}")
    check("UAT failed" in row["gate4"] and "UAT defects: 2" in row["gate4"], f"gate4 record: {row['gate4']}")


def t_round_limit():
    """A fourth spec round fails the run (max_rounds 3)."""
    run = start("sim-pass", "Round limit")
    for i in range(3):
        wait_for(run, lambda r, i=i: r["status"] == "waiting: Gate 1" and r["rounds_analyse"] == i + 1, what=f"Gate 1 round {i + 1}")
        decide(run, "gate1", {"decision": "Request changes", "comment": f"Round {i + 1}: not yet."})
    row = wait_for(run, "failed: analyse")
    check("after 3 rounds" in row["summary"], row["summary"])
    check(mail_waiting(run, "stopped at the analyse stage", 60), "no failure email")


def to_gate2(run):
    wait_for(run, "waiting: Gate 1")
    decide(run, "gate1", {"decision": "Approve", "comment": ""})
    return wait_for(run, "waiting: Gate 2")


def builds_sent(run):
    return [e["request_id"] for e in events(run) if e["kind"] == "stage sent" and e["stage"] == "build"]


def t_gate2_fail():
    """A failed Gate 2 is a person's decision. Stop ends the run with the reason; after two more tries it ends by itself."""
    stop, again = start("sim-gate2-fail", "Gate 2 failure: stop"), start("sim-gate2-fail", "Gate 2 failure: try until the end")
    row = to_gate2(stop)
    check(row["gate2"].startswith("failed") and "FAILED" in row["gate2"] and not row["finished_at"], row["gate2"])
    msg, link = decision_link(stop, "gate2")
    check(to_of(msg) == [f"requester@{TEST_DOMAIN}"], f"the Gate 2 email went to {to_of(msg)}")
    page = http("GET", link)[1]
    for where, text in (("email", strip(mail_html(msg))), ("page", strip(page))):
        for part in ("did not pass the automated checks", "test_ac2_override_by_manager", "72% (80% needed)", "own tests have to pass first", "2 of 2", "Agent cost so far"):
            check(part in text, f"Gate 2 {where} lacks {part!r}")
        check(f"run/{stop}" in text, f"Gate 2 {where} does not name the branch")
    title = "Gate 2 · automated checks"
    mail_waiting(stop, title, copies=True)
    copy = [m for m in mails(stop, title, copies=True) if "Reminder ·" not in m["Subject"]]     # the reminders scenario reminds of every open run
    check(len(copy) == 1 and to_of(copy[0]) == sorted(admins()) and "<a " not in mail_html(copy[0]), "the admins' copy of the Gate 2 email")
    decide(stop, "gate2", {"comment": "no decision given"}, expect=400)
    _, done = decide(stop, "gate2", {"decision": "Stop", "comment": "The client dropped the request."})
    check("The run is closed" in done, "the confirmation does not say that the run is closed")
    row = wait_for(stop, "failed: Gate 2")
    check("Stopped at Gate 2 by" in row["summary"] and "dropped the request" in row["summary"], row["summary"])
    check("stopped" in row["gate2"] and builds_sent(stop) == [f"{stop}-build-1"], f"{row['gate2']} {builds_sent(stop)}")
    msg = mail_waiting(stop, "failed Gate 2")
    body = strip(mail_html(msg))
    for part in ("failing checks", "Time and agent cost by stage", "dropped the request"):
        check(part in body, f"failure email lacks {part!r}")
    report = attachment_text(msg, f"{stop} run report.html")
    check("Failed" in report and "Gate 2: automated checks" in report and "coverage" in report, "failed run's report incomplete")

    to_gate2(again)
    for n, left in ((2, "1 of 2"), (3, None)):
        decide(again, "gate2", {"decision": "Try again", "comment": f"Hint {n}"})
        if left:
            wait_for(again, lambda r: r["status"] == "waiting: Gate 2" and len(builds_sent(again)) == n, what=f"Gate 2 after build {n}")
            check(left in strip(mail_html(decision_link(again, "gate2")[0])), f"the email after build {n} does not say {left}")
    row = wait_for(again, "failed: Gate 2")
    check("still failed after 2 more tries" in row["summary"], row["summary"])
    check(row["rounds_build"] == 1 and len(builds_sent(again)) == 3, f"rounds {row['rounds_build']}, builds {builds_sent(again)}")
    check([n[2] for n in notes_of(f"{again}-build-3")] == ["Hint 2", "Hint 3"], f"notes {notes_of(f'{again}-build-3')}")


def t_gate2_retry():
    """Try again: the next build gets what failed and the note, passes, and the run goes on. A later change request starts a
    new round without the old failures, and with both tries again."""
    run = start("sim-gate2-retry", "Gate 2: try again")
    to_gate2(run)
    decide(run, "gate2", {"decision": "Try again", "comment": "Use the manager group of sale."})
    row = wait_for(run, "waiting: Gate 3")
    check(row["gate2"].startswith("passed") and "try again" in row["gate2"] and "manager group" in row["gate2"], row["gate2"])
    check(row["rounds_build"] == 1, f"a try counted as a round: {row['rounds_build']}")
    check((row["build_checks"], row["build_checks_each"]) == (7, "5 · 2"), f"checks: {row['build_checks']} / {row['build_checks_each']}")
    sent = runner_request(f"{run}-build-2")["input"]
    back = sent["feedback"][-1]
    check(back["gate"] == "gate2" and back["decided_by"] == f"requester@{TEST_DOMAIN}", f"feedback {back}")
    check("- tests: 3 of 4 passed" in back["comment"] and "- coverage: 72%" in back["comment"] and "lint" not in back["comment"], back["comment"])
    check(notes_of(f"{run}-build-2")[-1][2] == "Use the manager group of sale.", "the note did not reach the build")
    check(sent.get("resume_session"), "the build does not continue its session")
    check(notes_of(f"{run}-review-1")[-1][2] == "Use the manager group of sale.", "the note did not reach the review")
    check("feedback" not in runner_request(f"{run}-review-1")["input"], "the review got the failed checks as a change request")
    decide(run, "gate3", {"outcome": "Changes requested", "comment": "Rename the field."})
    row = wait_for(run, lambda r: r["status"] == "waiting: Gate 3" and r["rounds_build"] == 2, what="Gate 3 again")
    later = runner_request(f"{run}-build-3")["input"]
    check([f["gate"] for f in later["feedback"]] == ["gate3"], f"old failures sent again: {later['feedback']}")
    close(run)


def t_secret_stop():
    """The secret scan stopped the build: the gate, the last email and the report say where, and that nothing is on GitHub."""
    run = start("sim-gate2-fail", "Credit limit [secret]")
    row = to_gate2(run)
    check("secrets" in row["gate2"] and "FAILED" in row["gate2"], row["gate2"])
    check(not row["branch"], f"a branch that was never pushed: {row['branch']}")
    gate = strip(mail_html(decision_link(run, "gate2")[0]))
    decide(run, "gate2", {"decision": "Stop", "comment": ""})
    wait_for(run, "failed: Gate 2")
    msg = mail_waiting(run, "failed Gate 2")
    for name, body in (("gate", gate), ("failure", strip(mail_html(msg)))):
        for text in ("secrets", "sale_order.py line 12", "Nothing was pushed to GitHub"):
            check(text in body, f"{name} email lacks {text!r}")
    check("not on GitHub" in gate, "the gate does not say that the branch is not on GitHub")
    report = attachment_text(msg, f"{run} run report.html")
    check("Nothing was pushed to GitHub" in report, "the run report does not say that nothing was pushed")


def t_retry():
    """Review fails (retryable): retry works in one run; stop ends the other."""
    a = start("sim-review-retry", "Retry then pass")
    b = start("sim-review-retry", "Retry then stop")
    for run in (a, b):
        wait_for(run, "waiting: Gate 1")
        decide(run, "gate1", {"decision": "Approve", "comment": ""})
        wait_for(run, "waiting: Retry")
    decide(a, "retry", {"decision": "Retry"})
    wait_for(a, "waiting: Gate 3")
    sends = [e for e in events(a) if e["kind"] == "stage sent" and e["stage"] == "review"]
    check([e["request_id"] for e in sends] == [f"{a}-review-1", f"{a}-review-2"], f"review attempts {sends}")
    decide(a, "gate3", {"outcome": "Closed without merging", "comment": ""})
    wait_for(a, "closed: not merged")
    decide(b, "retry", {"decision": "Stop"})
    row = wait_for(b, "failed: review")
    check("Stopped at the retry gate" in row["summary"], row["summary"])


def t_slow():
    """No result within the stage's wait limit: the retry gate opens; a retry works; the late result is ignored."""
    run = start("sim-slow", "No result in time")
    wait_for(run, "waiting: Retry", timeout=300)
    row = run_row(run)
    check("no result" in row["summary"].lower(), row["summary"])
    decide(run, "retry", {"decision": "Retry"})
    wait_for(run, "waiting: Gate 1", timeout=200)
    time.sleep(100)                                           # the first attempt's late result arrives meanwhile
    row = run_row(run)
    check(row["status"] == "waiting: Gate 1", f"late result changed the run: {row['status']}")
    close(run)


def t_live_preflight():
    """Live mode reaches the real runner stages: for a client whose repository the GitHub App cannot reach, the
    analyse stage stops before Claude is called (nothing is spent) and the run fails with the plain reason."""
    key = "ca-live-check"
    pilot = rows("ca_clients", client="pilot")[0]
    row = {k: v for k, v in pilot.items() if k not in ("id", "createdAt", "updatedAt")}
    row.update(client=key, display_name="Live check", code_repo=f"https://github.com/test-owner/{key}-addons.git",
               memory_repo=f"https://github.com/test-owner/memory-{key}.git", active=True)
    delete_client(key)
    api("POST", f"/data-tables/{table_id('ca_clients')}/rows", {"data": [row], "returnType": "count"})
    try:
        run = start("live", "Live preflight", client=key)
        row = wait_for(run, "failed: analyse", timeout=240)
        check("is not installed on test-owner/" in row["summary"], row["summary"])
        check(not row.get("cost_usd"), f"a cost was recorded: {row.get('cost_usd')}")
        check(mail_waiting(run, "stopped at the analyse stage", 60), "no failure email")
    finally:
        delete_client(key)


def t_security():
    """Links work once, forged/old links fail, the API needs its token and checks the request."""
    code, _ = http("POST", f"{N8N}/webhook/{P}/runs", {"client": "pilot"})
    check(code in (401, 403), f"intake without a token answered {code}")
    code, _ = http("POST", f"{N8N}/webhook/{P}/runs", {"client": "pilot"}, {"X-CA-Token": "wrong"})
    check(code in (401, 403), f"intake with a wrong token answered {code}")
    code, text = http("POST", f"{N8N}/webhook/{P}/runs", {"client": "acme", "project": "x", "category": "bug",
                                                          "mode": "sim-pass", "base_branch": "../etc",
                                                          "documents": [{"kind": "FS", "name": "../a.exe", "content_base64": ""}]},
                      {"X-CA-Token": CA_TOKEN})
    check(code == 400, f"invalid request answered {code}")
    errors = json.loads(text)["errors"]
    check(len(errors) >= 5, f"expected every problem listed, got {errors}")
    check(any(f"{', '.join(CATEGORIES)} or auto" in e for e in errors), f"the error does not list the categories: {errors}")
    run = start("sim-pass", "Security")
    wait_for(run, "waiting: Gate 1")
    _, link = decision_link(run, "gate1")
    forged = re.sub(r"token=[0-9a-f]+", "token=" + "0" * 40, link)
    check(http("GET", forged)[0] == 410, "a forged token was accepted")
    check(http("GET", link.replace("gate=gate1", "gate=gate3"))[0] == 410, "a link for another gate was accepted")
    row = run_row(run)
    code, _ = http("POST", row["resume_url"], {"gate": "gate1", "decision": "Approve"})
    check(code in (401, 403), f"the resume URL without the gate credential answered {code}")
    check(run_row(run)["status"] == "waiting: Gate 1", "the run moved without a decision")
    decide(run, "gate1", {"decision": "Approve", "comment": ""})
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(link).query))
    again = lambda: http("POST", link.split("?")[0], form={**q, "decision": "Reject", "comment": "again"})[0]
    check(again() in (409, 410), "a second answer was accepted right after the first")       # the run may still be saving the first
    wait_for(run, lambda r: r["gate_token"] != q["token"], what="the run has taken the answer")
    check(http("GET", link)[0] == 410, "a used link still works")
    check(again() == 410, "a used link was accepted twice")
    wait_for(run, "waiting: Gate 3")
    decide(run, "gate3", {"outcome": "Merged", "comment": ""})
    wait_for(run, "waiting: Gate 4")
    decide(run, "gate4", {"outcome": "Released", "defects": "x", "comment": ""}, expect=400)
    decide(run, "gate4", {"outcome": "Released", "defects": "0", "comment": ""})
    wait_for(run, "waiting: Gate 5")
    # there is no level above the client, whatever is posted
    _, page = decide(run, "gate5", {"M1__decision": "Keep", "M1__level": "global", "M1__statement": "x",
                                    "M2__decision": "Keep", "M2__level": "client", "M2__statement": "y",
                                    "own_lesson": "z", "own_level": "global"}, expect=400)
    check("M1: choose a level, client or project." in page and "Level of your own lesson: choose one of the options." in page,
          "a global lesson was accepted")
    to_gate5_and_done(run, keep=("M1", "M2"))
    mem = {m["candidate_id"]: m for m in rows("ca_memory_decisions", run_id=run)}
    check(mem["M1"]["final_level"] == "client" and mem["M1"]["sensitive"] is True, f"M1 {mem.get('M1')}")


def t_github():
    """Gate 3 through signed GitHub App events: forged deliveries refused, ignored events, changes requested, merge."""
    code, text = github("ping", {"zen": "Keep it logically awesome.", "hook_id": 1})
    check(code == 200 and "ping" in text, f"ping: {code} {text[:200]}")
    run = start("sim-github", "GitHub events")
    wait_for(run, "waiting: Gate 1")
    decide(run, "gate1", {"decision": "Approve", "comment": ""})
    wait_for(run, "waiting: Gate 3")
    msg, link = decision_link(run, "gate3")
    check("peer review" in strip(mail_html(msg)), "Gate 3 email is not the GitHub version")
    # the page records nothing GitHub does not confirm: no outcome to pick, a hand-made answer is not trusted
    _, page = http("GET", link)
    check('name="outcome"' not in page and "Check GitHub now" in page, "the Gate 3 page still offers a hand-made outcome")
    _, page = decide(run, "gate3", {"outcome": "Merged", "comment": "Trust me."})
    check("is still open" in strip(page) and "Nothing was recorded" in strip(page), f"a hand-made Merged was not refused: {strip(page)[:300]}")
    check(run_row(run)["status"] == "waiting: Gate 3", "a hand-made Merged moved the run")
    for name, ev, payload, reason in [
        ("wrong repo", "pull_request", pr_payload(run, "closed", True, repo="someone/else"), "not the code repo of a client"),
        ("not a run branch", "pull_request", pr_payload(run, "closed", True, branch="feature/x"), "not a run branch"),
        ("unknown run", "pull_request", pr_payload("R-20000101-1", "closed", True), "not found"),
        ("approved review", "pull_request_review", review_payload(run, "approved", "LGTM"), "does not decide"),
    ]:
        code, text = github(ev, payload)
        check(code == 200 and "ignored" in text and reason in text, f"{name}: {code} {text[:200]}")
    merge = pr_payload(run, "closed", True)
    for name, kwargs in [("unsigned", {"signature": ""}), ("wrong secret", {"key": "not-the-secret"}),
                         ("malformed signature", {"signature": "sha1=abc"})]:
        code, text = github("pull_request", merge, **kwargs)
        check(code == 401 and "not signed" in text, f"{name} delivery: {code} {text[:200]}")
    check(run_row(run)["status"] == "waiting: Gate 3", "an ignored or forged event moved the run")
    code, text = github("pull_request_review", review_payload(run, "changes_requested", "Please add a docstring."))
    check(code == 200 and "resumed" in text, f"changes requested: {code} {text[:200]}")
    wait_for(run, lambda r: r["status"] == "waiting: Gate 3" and r["rounds_build"] == 2, what="Gate 3 again")
    check("Please add a docstring." in run_row(run)["gate3"], "GitHub comment not recorded")
    check("(+2 line comments)" in run_row(run)["gate3"], f"line comments not counted: {run_row(run)['gate3']}")
    fb = runner_request(f"{run}-build-2")["input"]["feedback"][-1]["comment"]
    check("Please add a docstring." in fb and "Line comments:" in fb and "x_module/models/sale_order.py:42" in fb, f"the build did not get the review's line comments: {fb[:400]}")
    commit = run_row(run)["commit"]
    check(re.fullmatch(r"[0-9a-f]{40}", commit or ""), f"the run's commit: {commit}")
    code, text = github("pull_request", pr_payload(run, "closed", True, sha=commit))
    check("resumed" in text, f"merge: {text[:200]}")
    wait_for(run, "waiting: Gate 4")
    check("(approved by dev-d; the commit Gate 2 checked)" in run_row(run)["gate3"], f"the merge check is not in the record: {run_row(run)['gate3']}")
    check(any(k[0] == "merge verified" for k in kinds(run)), "the verified merge is not in the log")
    page = strip(http("GET", decision_link(run, "gate4")[1])[1])
    check("Approved by dev-d" in page and commit[:12] in page and "could not be verified" not in page, f"Gate 4 page: {page[:400]}")
    check(not mails(run, "needs your attention"), "a verified merge raised an alert")
    code, text = github("pull_request", pr_payload(run, "closed", True))
    check("ignored" in text and "not waiting at Gate 3" in text, f"late event: {text[:200]}")
    check(any(k[0] == "github event ignored" for k in kinds(run)), "ignored event not logged")
    decide(run, "gate4", {"outcome": "Released", "defects": "1", "comment": "One minor defect."})
    to_gate5_and_done(run)
    check(runner_request(f"{run}-remember-1")["input"]["as_built"]["commit"] == commit, "the as-built spec does not name the merged commit")
    check("dev-b" in run_row(run)["gate3"], "GitHub actor not recorded")


def t_github_missed():
    """Webhook deliveries that never arrived: the 10-minute check finds a change request (with its line comments) on
    GitHub and decides Gate 3; an open pull request, or a gate that opened only just now, is left. The merge is then
    found at once with Check GitHub now on the Gate 3 page."""
    run = start("sim-github", "Missed GitHub events")
    wait_for(run, "waiting: Gate 1")
    decide(run, "gate1", {"decision": "Approve", "comment": ""})
    wait_for(run, "waiting: Gate 3")
    github_check({run: "merged"}, grace=10)                       # the gate opened seconds ago: not checked yet
    github_check({run: "open"})                                   # still open on GitHub
    check(run_row(run)["status"] == "waiting: Gate 3", "an open pull request or a fresh gate moved the run")
    github_check({run: "changes_requested"})
    wait_for(run, lambda r: r["status"] == "waiting: Gate 3" and r["rounds_build"] == 2, what="Gate 3 after the caught-up review")
    g3 = run_row(run)["gate3"]
    check("found by the 10-minute check" in g3 and "(+1 line comment)" in g3, f"Gate 3 record: {g3}")
    fb = runner_request(f"{run}-build-2")["input"]["feedback"][-1]["comment"]
    check("credit limit" in fb and "Line comments:" in fb and "x_module/models/sale_order.py:18" in fb, f"build feedback: {fb[:300]}")
    check(("github event caught up", "", "gate3", "Changes requested") in kinds(run), f"not logged: {kinds(run)}")
    # the merge, found at once with Check GitHub now on the Gate 3 page
    _, page = decide(run, "gate3", {"simulate": "merged"})
    check("GitHub confirms: merged" in strip(page) and "by dev-c" in strip(page), f"confirmation page: {strip(page)[:300]}")
    wait_for(run, "waiting: Gate 4")
    g3 = run_row(run)["gate3"].split(" | ")[-1]
    check(g3.startswith("merged") and "confirmed with Check GitHub now" in g3 and "approved by dev-d" in g3, run_row(run)["gate3"])
    decide(run, "gate4", {"outcome": "Released", "defects": "0", "comment": ""})
    to_gate5_and_done(run)


def t_cost_limit():
    """The run's cost limit: reached before review, the Cost limit gate opens; a new limit must be more than spent;
    Continue goes on with the new limit, Stop ends the run as failed: cost limit. Both are recorded and emailed."""
    old = settings().get("max_run_cost_usd")
    try:
        set_settings(max_run_cost_usd=3)                         # analyse 0.84 + build 2.37 = 3.21 before review
        go, stop = start("sim-pass", "Cost limit: continue"), start("sim-pass", "Cost limit: stop")
        gate2 = start("sim-gate2-retry", "Cost limit: at Gate 2")
    finally:
        set_settings(max_run_cost_usd=old if old is not None else 350)
    for run in (go, stop):
        wait_for(run, "waiting: Gate 1")
        decide(run, "gate1", {"decision": "Approve", "comment": ""})
        row = wait_for(run, "waiting: Cost limit")
        check(row["cost_usd"] == 3.21 and row["cost_limit_usd"] == 3, f"cost {row['cost_usd']} limit {row['cost_limit_usd']}")
        check(not any(k[0] == "stage sent" and k[1] == "review" for k in kinds(run)), "review was sent past the limit")
    msg, link = decision_link(go, "budget")
    body = strip(mail_html(msg))
    check("USD 3.21" in body and "review stage has not started" in body and "sample figures" in body, body[:400])
    check(to_of(msg) == [f"requester@{TEST_DOMAIN}"], f"the Cost limit email went to {to_of(msg)}")
    title = "Cost limit: The run has reached"                     # the project name also starts with "Cost limit:"
    mail_waiting(go, title, copies=True)                          # sent just after the email with the link
    copy = mails(go, title, copies=True)
    check(len(copy) == 1 and to_of(copy[0]) == sorted(admins()) and "USD 3.21" in mail_html(copy[0]) and "<a " not in mail_html(copy[0]),
          "the admins' copy of the Cost limit email")
    _, page = decide(go, "budget", {"decision": "Continue", "new_limit": "3", "comment": ""}, expect=400)
    check("must be more than 3.21" in page, "a limit below the amount spent was accepted")
    decide(go, "budget", {"decision": "Continue", "new_limit": "", "comment": ""}, expect=400)
    decide(go, "budget", {"decision": "Continue", "new_limit": "4", "comment": "Large change; approved by the PM."})
    wait_for(go, "waiting: Gate 3")
    check(any(k[0] == "cost limit raised" and k[3] == "USD 4.00" for k in kinds(go)), f"not logged: {kinds(go)}")
    check(notes_of(f"{go}-review-1")[-1][2] == "Large change; approved by the PM.", "the comment did not reach the agent")
    check(run_row(go)["cost_limit_usd"] == 4, f"limit in the record: {run_row(go)['cost_limit_usd']}")
    # the retro takes the run past the limit (USD 4.15): remember calls no agent, so the lessons and the spec are filed all the same
    decide(go, "gate3", {"outcome": "Merged", "comment": ""})
    wait_for(go, "waiting: Gate 4")
    decide(go, "gate4", {"outcome": "Released", "defects": "0", "comment": ""})
    row = to_gate5_and_done(go)
    check(row["cost_usd"] == 4.23 and len([k for k in kinds(go) if k[0] == "gate opened" and k[2] == "budget"]) == 1, f"{row['cost_usd']} {kinds(go)}")
    # reached when a person asks for another build after a failed Gate 2: Continue sends that build, still the same round
    to_gate2(gate2)
    decide(gate2, "gate2", {"decision": "Try again", "comment": "Once more."})
    wait_for(gate2, "waiting: Cost limit")
    check(len(builds_sent(gate2)) == 1, "a build was sent past the limit")
    decide(gate2, "budget", {"decision": "Continue", "new_limit": "20", "comment": ""})
    row = wait_for(gate2, "waiting: Gate 3")
    check(row["rounds_build"] == 1 and runner_request(f"{gate2}-build-2")["input"]["feedback"][-1]["gate"] == "gate2",
          "the build after the Cost limit gate lost what failed, or counted as a round")
    close(gate2)
    decide(stop, "budget", {"decision": "Stop", "new_limit": "", "comment": "Too expensive for this change."})
    row = wait_for(stop, "failed: cost limit")
    check("Too expensive" in row["summary"] and row["finished_at"], row["summary"])
    mail = mails(stop, "stopped at its cost limit")
    check(mail and "USD 3.21" in strip(mail_html(mail[-1])), "no cost limit email with the amount")


def close_run(run_id, **body):
    """Asks CA – scheduler to check one run with n8n now, as a gate link does. Returns (HTTP status, its answer)."""
    code, text = http("POST", f"{N8N}/webhook/{P}/admin/close-run", {"run_id": run_id, **body}, {"X-CA-Admin-Token": ADMIN_TOKEN}, timeout=120)
    return code, json.loads(text or "{}")


def look_for_stops(**body):
    """The check of every 5 minutes, now."""
    code, _ = http("POST", f"{N8N}/webhook/{P}/admin/stopped-runs", body, {"X-CA-Token": CA_TOKEN})
    check(code == 200, f"the stopped runs webhook answered {code}")


def stop_in_n8n(run_id):
    api("POST", f"/executions/{run_row(run_id)['execution_id']}/stop")


def one_closing(run_id, title="The run was stopped in n8n", status="stopped"):
    """The run is closed with exactly one email to the submitter, one copy to the admins and one report. Returns its text."""
    row = wait_for(run_id, status, timeout=90)
    check(row["finished_at"] and not row["gate_token"] and not row["pending_gate"], f"{run_id}: the closed run still has an open gate")
    mail_waiting(run_id, title, timeout=90)
    mail_waiting(run_id, title, copies=True)
    end = time.time() + 60
    while run_row(run_id).get("closing"):
        check(time.time() < end, f"{run_id}: the closing email was never marked as sent")
        time.sleep(1)
    time.sleep(3)                                                 # a second email would come now
    mine, copies = mails(run_id, title), mails(run_id, title, copies=True)
    check(len(mine) == 1 and len(copies) == 1, f"{run_id}: {len(mine)} closing emails and {len(copies)} copies")
    check(to_of(mine[0]) == [f"requester@{TEST_DOMAIN}"] and to_of(copies[0]) == sorted(admins()), f"went to {to_of(mine[0])} and {to_of(copies[0])}")
    check("<a " not in mail_html(copies[0]) and "http" not in strip(mail_html(copies[0])).replace("https://github.com", ""), "the admins' copy has a link")
    name = f"{run_id} run report.html"
    check([a["FileName"] for a in attachments(mine[0])] == [name] == [a["FileName"] for a in attachments(copies[0])], "not exactly one report")
    check(sum(k[0] == "run finished" for k in kinds(run_id)) == 1, f"{run_id}: the end is logged more than once: {kinds(run_id)}")
    text, report = strip(mail_html(mine[0])), strip(attachment_text(mine[0], name))
    for part in (text, report):
        check("undefined" not in part and "NaN" not in part and "[object" not in part, f"a value is missing in: {part[:600]}")
    return text, report


def t_stopped():
    """Stopped at a gate: the check finds it without anybody answering; the submitter gets one email with the report, the old
    link says why, and no reminder goes out. A run that waits, however long, is left alone."""
    run, waits = start("sim-pass", "Stopped at a gate"), start("sim-pass", "Slow but not stopped")
    for r in (run, waits):
        wait_for(r, "waiting: Gate 1")
        decide(r, "gate1", {"decision": "Approve", "comment": "Go on."})
        row = wait_for(r, "waiting: Gate 3")
    _, link = decision_link(run, "gate3")
    code, body = close_run(run)
    check(code == 409 and body["state"] == "open", f"a waiting run: {code} {body}")
    since = datetime.fromisoformat(run_row(run)["pending_since"].replace("Z", "+00:00"))
    stop_in_n8n(run)
    # a reminder is due for both; only the run that still waits gets one
    http("POST", f"{N8N}/webhook/{P}/admin/reminders", {"as_of": (since + timedelta(hours=60)).isoformat()}, {"X-CA-Token": CA_TOKEN})
    decision_link(waits, "gate3", reminder=True)
    time.sleep(3)
    check(not mails(run, "] Reminder ·"), "a reminder for a stopped run")
    look_for_stops()
    text, report = one_closing(run)
    check("stopped in n8n while it waited at Gate 3" in text and "somebody" not in text and "by hand" not in text, text[:600])
    check("Nobody has to answer an earlier email" in text and "stay on GitHub as they are" in text, text[:900])
    row = run_row(run)
    check(row["branch"] == f"run/{run}" and row["branch"] in text and row["pr_url"] in text and row["pr_url"] in report, "branch or pull request missing")
    check("USD 3.82" in text and "at least" not in text and row["cost_usd"] == 3.82, f"cost: {row['cost_usd']} / {text[:900]}")
    check("Approved" in report and "Go on." in report and "Gate 2: automated checks" in report and "Stopped in n8n" in report, report[:900])
    for method in ("GET", "POST"):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(link).query))
        code, page = http(method, link if method == "GET" else link.split("?")[0], form=None if method == "GET" else {**q, "outcome": "Merged"})
        check(code == 410 and "no longer waiting" in page and "stopped in n8n" in page and "<form" not in page, f"old link, {method}: {code} {strip(page)[:300]}")
    # asked again and again: closed stays closed
    check(close_run(run)[1]["state"] == "closed", "asked again")
    look_for_stops()
    time.sleep(8)
    one_closing(run)
    row = run_row(waits)
    check(row["status"] == "waiting: Gate 3" and not row.get("closing") and not mails(waits, "stopped in n8n"), f"a waiting run was touched: {row['status']}")
    close(waits)


def t_stopped_answer():
    """Opening the old link, answering it, and several checks at the same moment: one email, one copy, one report."""
    opened, answered = start("sim-pass", "Stopped, link opened"), start("sim-pass", "Stopped, everybody at once")
    for r in (opened, answered):
        wait_for(r, "waiting: Gate 1")
    links = {r: decision_link(r, "gate1")[1] for r in (opened, answered)}
    stop_in_n8n(opened)
    code, page = http("GET", links[opened])
    check(code == 410 and "no longer waiting" in page and "stopped in n8n" in page, f"{code}: {strip(page)[:300]}")
    one_closing(opened)
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(links[answered]).query))
    stop_in_n8n(answered)
    with cf.ThreadPoolExecutor(8) as pool:
        jobs = [pool.submit(http, "POST", links[answered].split("?")[0], form={**q, "decision": "Approve", "category": "Enhancement", "comment": ""}) for _ in range(2)]
        jobs += [pool.submit(close_run, answered) for _ in range(4)] + [pool.submit(look_for_stops) for _ in range(2)]
        got = [j.result() for j in jobs]
    check(all(c == 410 and "no longer waiting" in page for c, page in got[:2]), f"answers: {[(c, strip(p)[:200]) for c, p in got[:2]]}")
    check(all(c == 200 and b["state"] == "closed" for c, b in got[2:6]), f"checks: {got[2:6]}")
    one_closing(answered)
    check(not any(k[0] == "gate decided" for k in kinds(answered)), "the late answer was recorded")


def t_stopped_stage():
    """Stopped while a stage works, while one waits in the queue, and just after one ended: the runner ends its work, the
    record gets what it cost, and a later stage of the run is refused."""
    busy = start("sim-slow", "Stopped at work")
    end = time.time() + 120
    while runner_job(f"{busy}-analyse-1")["state"] != "running":
        check(time.time() < end, "the stage never started")
        time.sleep(1)
    queued = start("sim-pass", "Stopped in the queue")
    check(runner_job(f"{queued}-analyse-1")["state"] == "queued", "the second stage did not wait")
    check(close_run(busy)[1]["state"] == "open", "a run at work was closed")
    check(run_row(busy)["status"] == "analysing" and runner_job(f"{busy}-analyse-1")["state"] == "running", "a stage at work was stopped")
    stop_in_n8n(queued)
    look_for_stops()
    end = time.time() + 20
    while runner_job(f"{queued}-analyse-1")["state"] != "stopped":
        check(time.time() < end, "the queued stage was not removed")
        time.sleep(1)
    check(runner_job(f"{busy}-analyse-1")["state"] == "running", "the stage of another run was stopped")
    # now, and the emails of both after it: the stage has a limit of 1 minute, then n8n would open the Retry gate
    stop_in_n8n(busy)
    t0 = time.time()
    look_for_stops()
    wait_for(busy, "stopped", timeout=90)
    check(runner_job(f"{busy}-analyse-1")["state"] == "stopped" and time.time() - t0 < 60, "the stage goes on")
    text, _ = one_closing(queued)
    check("still in the queue" in text and "cost nothing" in text and "USD 0.00" in text and "Nothing of this run is on GitHub" in text, text[:900])
    text, _ = one_closing(busy)
    job = runner_job(f"{busy}-analyse-1")
    check("during the analyse stage" in text and "was at work and was stopped" in text, text[:900])
    check(("stage result", "analyse", "", "stopped") in kinds(busy), f"not in the history: {kinds(busy)}")
    refused = {**job["request"], "request_id": f"{busy}-analyse-2", "documents": [spec_doc()[0]]}
    code = f"""import json, sys, urllib.request, urllib.error
req = urllib.request.Request('http://127.0.0.1:8000/stage', data=sys.stdin.buffer.read(), headers={{'X-Runner-Token': open('/run/secrets/runner_token').read().strip(), 'Content-Type': 'application/json'}})
try: print(urllib.request.urlopen(req).status)
except urllib.error.HTTPError as e: print(e.code, e.read().decode())"""
    out = subprocess.run(["docker", "exec", "-i", RUNNER_CONTAINER, "python3", "-c", code], input=json.dumps(refused), capture_output=True, text=True).stdout
    check(out.startswith("409") and "was stopped in n8n" in out, f"a later stage: {out[:300]}")


def lost_run(title, while_waiting=lambda run: None):
    """An open run whose execution n8n deleted. The check of every 5 minutes also runs by itself: when it comes between the
    stop and the deletion, it sees a stopped run and closes it, as it should; then another run is made."""
    for _ in range(3):
        run = start("sim-pass", title)
        execution = wait_for(run, "waiting: Gate 1")["execution_id"]
        while_waiting(run)
        api("POST", f"/executions/{execution}/stop")
        api("DELETE", f"/executions/{execution}")
        time.sleep(15)
        if run_row(run)["status"] == "waiting: Gate 1":
            return run
        wait_for(run, "stopped", timeout=60)
    raise Fail(f"{title}: the check of every 5 minutes closed three runs before n8n had deleted them")


def t_stopped_not():
    """What must stay open: a run started again with n8n's Retry, and a run n8n deleted. The deleted one is closed by an
    admin, with the same single closing email; until then it is in the one daily email."""
    lost = lost_run("Deleted in n8n", lambda run: check(close_run(run, closed_by="admin@code-automation.test")[1]["state"] == "open",
                                                        "an admin could close a waiting run"))
    crashed = lost_run("Deleted in n8n, too")
    _, link = decision_link(lost, "gate1", over=True)
    code, body = close_run(lost)
    check(code == 409 and body["state"] == "lost" and "deleted" in body["message"], f"{code} {body}")
    look_for_stops()
    time.sleep(8)
    check(run_row(lost)["status"] == "waiting: Gate 1", "a deleted execution was taken for a stopped one")
    code, page = http("GET", link)
    check(code == 410 and "no longer waiting" in page and "an admin closes the run" in page, f"{code} {strip(page)[:300]}")
    code, body = close_run(lost, closed_by="admin@code-automation.test")
    check(code == 200 and body["state"] == "closed", f"{code} {body}")
    text, report = one_closing(lost, "The run was closed: n8n lost it", "closed by an admin")
    check("n8n no longer has this run's execution (deleted)" in text and "admin@code-automation.test closed the run" in text, text[:700])
    check("stopped in n8n" not in text and "Closed by an admin" in report, text[:700])
    with cf.ThreadPoolExecutor(4) as pool:
        states = [b["state"] for _, b in pool.map(lambda _: close_run(crashed, closed_by="admin@code-automation.test"), range(4))]
    check(states == ["closed"] * 4, f"four admins at once: {states}")
    one_closing(crashed, "The run was closed: n8n lost it", "closed by an admin")
    check(close_run("R-20200101-1")[0] == 404, "an unknown run")
    check(http("POST", f"{N8N}/webhook/{P}/admin/close-run", {"run_id": lost}, {"X-CA-Token": CA_TOKEN})[0] in (401, 403), "closed without the admin token")


def t_large_spec():
    """A large technical spec draft (about 240 KB) renders in the email and on the page."""
    run = start("sim-pass", "Large spec [large-spec]")
    wait_for(run, "waiting: Gate 1")
    msg, link = decision_link(run, "gate1")
    check(len(mail_html(msg)) > 200_000, "the email does not carry the whole draft")
    code, page = http("GET", link)
    check(code == 200 and len(page) > 200_000, f"page {code} {len(page)}")
    close(run)


def t_reminders():
    """A gate older than reminder_hours gets one reminder, then at most one a day."""
    run = start("sim-pass", "Gate reminders")
    wait_for(run, "waiting: Gate 1")
    since = datetime.fromisoformat(run_row(run)["pending_since"].replace("Z", "+00:00"))
    remind = lambda h: http("POST", f"{N8N}/webhook/{P}/admin/reminders",
                            {"as_of": (since + timedelta(hours=h)).isoformat()}, {"X-CA-Token": CA_TOKEN})
    remind(10)
    time.sleep(8)
    check(not mails(run, "] Reminder ·"), "a reminder came too early")
    remind(49)
    _, link = decision_link(run, "gate1", reminder=True)
    # n8n notes the reminder after it has sent it. (Its own checks are 15 minutes apart.)
    noted = lambda n: sum(k[0] == "reminder sent" for k in kinds(run)) == n                                                # noqa: E731
    wait_until(lambda: noted(1) and run_row(run)["reminded_at"], "the reminder was not noted")
    remind(60)
    time.sleep(8)
    check(len(mails(run, "] Reminder ·")) == 1, "a second reminder within 24 hours")
    remind(74)
    wait_until(lambda: len(mails(run, "] Reminder ·")) >= 2, "no reminder after 24 more hours")
    wait_until(lambda: noted(2), "reminders not logged")
    wait_until(lambda: len(mails(run, "Reminder ·", copies=True)) >= 2, "no admin copies of the reminders")
    check(len(mails(run, "] Reminder ·")) == 2, "more than one reminder after 24 more hours")
    check(http("GET", link)[0] == 200, "the reminder link does not work")
    time.sleep(5)
    copies = mails(run, "Reminder ·", copies=True)
    check(len(copies) == 2 and all(to_of(m) == sorted(admins()) and "<a " not in mail_html(m) and run_row(run)["gate_token"] not in mail_html(m)
                                   for m in copies), f"{len(copies)} admin copies of 2 reminders, or one with a link")
    close(run)


def t_expiry():
    """A gate nobody answers expires: the link says so and the run closes as expired."""
    old = settings().get("gate_expiry_hours")
    set_settings(gate_expiry_hours=0.01)                           # 36 seconds
    try:
        run = start("sim-pass", "Expiry")
        wait_for(run, "waiting: Gate 1")
    finally:
        set_settings(gate_expiry_hours=old or 336)
    _, link = decision_link(run, "gate1")
    time.sleep(40)
    code, page = http("GET", link)
    check(code == 410 and "expired" in page, f"expired link answered {code}")
    row = wait_for(run, "expired: Gate 1", timeout=180)
    check(row["finished_at"], "not finished")
    check(mails(run, "Nobody answered Gate 1"), "no expiry email")


def t_form():
    """The generated intake forms: no base branch field; run mode on the laptop form only; the API takes a branch."""
    for target in ("laptop", "server"):
        wf = json.load(open(os.path.join(ROOT, "n8n", "workflows", target, "ca-code-run.json"), encoding="utf-8"))
        form = next(n for n in wf["nodes"] if n["type"] == "n8n-nodes-base.formTrigger")
        names = [f["fieldName"] for f in form["parameters"]["formFields"]["values"]]
        check(names[0] == "email" and form["parameters"]["formFields"]["values"][0]["requiredField"], f"{target} form: no required email field first")
        check("base_branch" not in names, f"{target} form still asks for the base branch")
        check(("mode" in names) == (target == "laptop"), f"{target} form: run mode field {'missing' if target == 'laptop' else 'shown'}")
        check(any(f["fieldLabel"] == "Project name" for f in form["parameters"]["formFields"]["values"]), "no 'Project name' field")
        module = form["parameters"]["formFields"]["values"][names.index("project") + 1]
        check((module["fieldName"], module["fieldLabel"], module["requiredField"]) == ("module_name", "Module name, optional", False), f"{target} form: {module}")
        check("<b>Module name</b>: the module's technical name in Odoo" in form["parameters"]["formDescription"], f"{target} form does not explain the module name")
        # the categories of the contract, each explained, and the agent's help for who is not sure
        contract = json.load(open(os.path.join(ROOT, "contract", "request.schema.json"), encoding="utf-8"))["properties"]["category"]["enum"]
        cat = next(f for f in form["parameters"]["formFields"]["values"] if f["fieldName"] == "category")
        offered = [o["option"] for o in cat["fieldOptions"]["values"]]
        check(offered == [*CATEGORIES, "Not sure, let the AI suggest"], f"{target} form offers the categories {offered}")
        check([o.lower() for o in offered[:-1]] + ["auto"] == contract, f"{target} form and contract differ: {offered}, {contract}")
        check(cat["defaultValue"] in offered, f"{target} form: the default category is not in the list")
        for o in offered[:-1]:
            check(f"<b>{o}</b>:" in form["parameters"]["formDescription"], f"{target} form does not explain the category {o}")
        clients = json.load(open(os.path.join(ROOT, "n8n", "workflows", target, "ca-clients.json"), encoding="utf-8"))
        add = next(n for n in clients["nodes"] if n["type"] == "n8n-nodes-base.formTrigger")
        check([f["fieldName"] for f in add["parameters"]["formFields"]["values"]] ==
              ["email", "display_name", "client", "code_repo", "memory_repo", "default_branch", "version", "edition", "oca_repos"],
              f"{target}: Add a client form fields changed")
        oca = next(n for n in clients["nodes"] if n["name"] == "Change OCA repositories form")
        check([f["fieldName"] for f in oca["parameters"]["formFields"]["values"]] == ["email", "client", "oca_repos"]
              and oca["parameters"]["authentication"] == "n8nUserAuth", f"{target}: the Change OCA repositories form")
        upd = next(n for n in clients["nodes"] if n["name"] == "Update OCA versions form")
        check([f["fieldName"] for f in upd["parameters"]["formFields"]["values"]] == ["email", "client", "oca_repos"]
              and upd["parameters"]["authentication"] == "n8nUserAuth", f"{target}: the Update OCA versions form")
        check(add["parameters"]["authentication"] == "n8nUserAuth", f"{target}: Add a client form is open to anyone")
        versions = [o["option"] for f in add["parameters"]["formFields"]["values"] if f["fieldName"] == "version"
                    for o in f["fieldOptions"]["values"]]
        check(versions == ["20.0", "16.0"], f"{target}: the Add a client form offers Odoo {versions}, not the runner's 20.0 and 16.0")
        check(not any("token" in f["fieldName"] or f["fieldType"] == "password" for f in add["parameters"]["formFields"]["values"]),
              f"{target}: Add a client form asks for a secret")
    # the deployed intake form lists the registered clients (written from ca_clients)
    wf = api("GET", f"/workflows/{CODE_RUN_WF}")
    form = next(n for n in wf["nodes"] if n["type"] == "n8n-nodes-base.formTrigger" and n["name"].endswith("Intake form"))
    listed = [o["option"] for f in form["parameters"]["formFields"]["values"] if f["fieldName"] == "client"
              for o in f["fieldOptions"]["values"]]
    active = [r for r in rows("ca_clients") if r.get("active") is not False]
    check(sorted(listed) == sorted(f"{r['display_name']} ({r['client']})" for r in active), f"intake form lists {listed}")
    run = start("sim-pass", "Own base branch", base_branch="release/16.0")
    check(new_row(run)["base_branch"] == "release/16.0", "the API's base branch was not used")
    close(run)


def admin(body, token=None):
    return http("POST", f"{N8N}/webhook/{P}/clients", body, {"X-CA-Admin-Token": token or ADMIN_TOKEN}, timeout=180)


def intake_options():
    wf = api("GET", f"/workflows/{CODE_RUN_WF}")
    form = next(n for n in wf["nodes"] if n["type"] == "n8n-nodes-base.formTrigger" and n["name"].endswith("Intake form"))
    return [o["option"] for f in form["parameters"]["formFields"]["values"] if f["fieldName"] == "client"
            for o in f["fieldOptions"]["values"]]


def client_mails(key):
    q = f'subject:"({key})"'
    res = json.loads(http("GET", f"{MAILPIT}/api/v1/search?" + urllib.parse.urlencode({"query": q, "limit": 50}))[1])
    return sorted(res.get("messages", []), key=lambda m: m["Created"])


def delete_client(key):
    flt = {"type": "and", "filters": [{"columnName": "client", "condition": "eq", "value": key}]}
    for tname in ("ca_client_events", "ca_clients"):        # a test client leaves no history either
        api("DELETE", f"/data-tables/{table_id(tname)}/rows/delete", query={"filter": json.dumps(flt)})


def t_clients():
    """Add a client: admin token required; every bad field listed; duplicates refused; the GitHub App check decides;
    a new client is saved, listed on the intake form, confirmed by email and can start runs from its own branch with
    its own profile; deactivated, it is off the form and refused at intake."""
    key = "t" + uuid.uuid4().hex[:8]
    code, _ = admin({"action": "add", "client": key}, token="wrong")
    check(code in (401, 403), f"clients API with a wrong token answered {code}")
    code, text = admin({"action": "add", "client": "Bad Name!", "display_name": "x", "code_repo": "not a repo",
                        "memory_repo": "", "version": "9.0", "edition": "x"})
    errors = json.loads(text).get("errors", [])
    check(code == 400 and len(errors) >= 6, f"bad request: {code} {errors}")
    good = {"action": "add", "client": key, "display_name": f"Test client {key}", "code_repo": f"test-owner/{key}-addons",
            "memory_repo": f"https://github.com/test-owner/memory-{key}.git", "default_branch": "develop",
            "version": "20.0", "edition": "Enterprise", "actor": "admin@code-automation.test"}
    code, text = admin({**good, "version": "17.0", "simulate": "ok"})
    check(code == 400 and "Odoo version must be 20.0 or 16.0: the runner builds and tests on these versions only for now" in text,
          f"a version the runner cannot build: {code} {text[:300]}")
    for wrong, why in (("someone@example.com", "Company email must end with"), ("", "Company email is required"), ("x", "must be one email address")):
        code, text = admin({**good, "email": wrong, "simulate": "ok"})           # as the form sends it
        check(code == 400 and why in text, f"company email {wrong!r}: {code} {text[:300]}")
    pilot = rows("ca_clients", client="pilot")[0]
    code, text = admin({**good, "client": "pilot"})
    check(code == 409 and "already exists" in text, f"duplicate short name: {code} {text[:200]}")
    code, text = admin({**good, "code_repo": pilot["code_repo"]})
    check(code == 409 and "already the code repository of client pilot" in text, f"repo used twice: {code} {text[:200]}")
    code, text = admin({**good, "simulate": "not_installed"})
    check(code == 422 and f"not installed on test-owner/memory-{key}" in text, f"app not installed: {code} {text[:300]}")
    check(not rows("ca_clients", client=key), "a client the app cannot reach was saved")
    try:
        code, text = admin({**good, "simulate": "ok"})
        body = json.loads(text)
        check(code == 201 and body["ok"] and body["client"] == key, f"add: {code} {text[:300]}")
        check(body["forms_updated"] and not body["forms_failed"], f"intake forms not refreshed: {body}")
        row = rows("ca_clients", client=key)[0]
        check(row["code_repo"] == f"https://github.com/test-owner/{key}-addons.git" and row["active"] is True
              and row["edition"] == "enterprise" and row["added_by"] == "admin@code-automation.test", f"saved row: {row}")
        check(f"Test client {key} ({key})" in intake_options(), "the intake form does not list the new client")
        mail = [m for m in client_mails(key) if "Client added" in m["Subject"]]
        text = strip(mail_html(mail[-1])) if mail else ""
        check("Simulated" in text, "no 'Client added' email")
        check("Client's glossary Found Checked" in text and "What to do next" not in text, f"a client with a glossary has nothing to do: {text[:900]}")
        check(len(mail) == 1 and to_of(mail[0]) == sorted({f"admin@{TEST_DOMAIN}", *admins()}), f"'Client added' went to {[to_of(m) for m in mail]}")
        check("Odoo Enterprise for the checks Not available" in text and "checked with Odoo Community only" in text
              and "secrets/odoo-enterprise/token" in text, f"the Enterprise client's email: {text[:600]}")
        code, text = admin({**good, "simulate": "ok"})
        check(code == 409, f"adding the same client twice answered {code}")
        run = start("sim-pass", "First run of a new client", client=key)
        r = new_row(run)
        check(r["base_branch"] == "develop" and r["code_repo"] == row["code_repo"], f"new client's run: {r}")
        check(runner_request(f"{run}-analyse-1")["client_profile"] == {
            "code_repo": row["code_repo"], "memory_repo": row["memory_repo"], "system": "odoo", "version": "20.0",
            "edition": "enterprise"}, "the stage request does not carry the new client's profile")
        close(run)
        code, text = admin({"action": "deactivate", "client": key, "actor": "admin@code-automation.test"})
        check(code == 200 and json.loads(text)["ok"], f"deactivate: {code} {text[:200]}")
        check(f"Test client {key} ({key})" not in intake_options(), "a deactivated client is still on the intake form")
        check(rows("ca_clients", client=key)[0]["active"] is False, "not marked inactive")
        doc, _ = spec_doc()
        code, text = http("POST", f"{N8N}/webhook/{P}/runs", {"client": key, "project": "After deactivation", "category": "report",
                                                              "mode": "sim-pass", "documents": [doc]}, {"X-CA-Token": CA_TOKEN})
        check(code == 400 and "Client must be one of" in text, f"a deactivated client could start a run: {code}")
        code, _ = admin({"action": "deactivate", "client": key})
        check(code == 409, f"deactivating twice answered {code}")
        code, _ = admin({"action": "deactivate", "client": "no-such-client"})
        check(code == 404, f"deactivating an unknown client answered {code}")
    finally:
        delete_client(key)


def remove_client(key):
    """Takes a test client off the intake forms (deactivate, which refreshes them) and out of the table."""
    if any(r.get("active") is not False for r in rows("ca_clients", client=key)):
        admin({"action": "deactivate", "client": key, "actor": "run_tests.py"})
    delete_client(key)


def new_client(key, oca="", version="20.0", memory=""):
    """A test client registered through the clients API (simulated GitHub check). memory: the end of its memory repository's name."""
    code, text = admin({"action": "add", "client": key, "display_name": f"OCA test {key}", "code_repo": f"test-owner/{key}-addons",
                        "memory_repo": f"test-owner/memory-{key}{memory}", "version": version, "edition": "community",
                        "oca_repos": oca, "actor": "admin@code-automation.test", "simulate": "ok"})
    check(code == 201, f"adding client {key}: {code} {text[:300]}")
    return json.loads(text)


def t_glossary():
    """A client without a glossary, or with the untouched starter: the "Client added" email says what to do, with the starter and a link that brings
    it; the first draft at Gate 1 has one line about it, the second none. Examples left in a glossary are named, one that cannot be read refuses
    no client. (A client with its own words: the clients scenario; a run from before the runner looked: the requirements scenario.)"""
    keys = {end: "t" + uuid.uuid4().hex[:8] for end in ("no", "starter", "mixed", "unread")}
    says = {"no": ("Client's glossary Not there yet See below.", "None yet, so the agent asks when a word is unclear. Add one on GitHub for this client's later runs", "/new/main?filename=client%2Fglossary.md"),
            "starter": ("Client's glossary Not filled in yet See below.", "Not filled in yet, so the agent asks when a word is unclear. Fill it in on GitHub", "/edit/main/client/glossary.md"),
            "mixed": ("Client's glossary Found Examples of the starter are still in it (Job, Site). The agent does not see them. Take them out on GitHub", "Examples of the starter are still in it (Job, Site).",
                      "/edit/main/client/glossary.md"),
            "unread": ("Client's glossary Not known client/glossary.md in the memory repository could not be read (GitHub answered HTTP 500 (simulated)).", "", "")}
    try:
        for end, key in keys.items():
            new_client(key, memory=f"-{end}-glossary")
            mail = mail_html([m for m in client_mails(key) if "Client added" in m["Subject"]][-1])
            text = strip(mail)
            check(says[end][0] in text, f"{end}: the email: {text[:1800]}")
            check(f"test-owner/memory-{key}-{end}-glossary{says[end][2]}" in html.unescape(mail) or end == "unread", f"{end}: no link to the file on GitHub")
            for part in ("What to do next: the client's glossary", "Replace the two example rows with the client's own words", "| Job | A customer order for work on site"):
                check((part in text) == (end in ("no", "starter")), f"{end}: {part!r} in the email: {text[:1800]}")
        runs = {end: start("sim-pass", f"Glossary {end}", client=key) for end, key in keys.items()}
        for end, run in runs.items():
            wait_for(run, "waiting: Gate 1")
            msg, link = decision_link(run, "gate1")
            for page in (mail_html(msg), http("GET", link)[1]):
                line = strip(page).partition("Client's glossary ")[2][:200]
                check(line.startswith(says[end][1]) if says[end][1] else not line, f"{end}: Gate 1 says {line!r}")
                check(not says[end][2] or f"test-owner/memory-{keys[end]}-{end}-glossary{says[end][2]}" in html.unescape(page), f"{end}: Gate 1 has no link to the file")
        decide(runs["no"], "gate1", {"decision": "Request changes", "comment": "One more criterion."})
        wait_for(runs["no"], lambda r: r["status"] == "waiting: Gate 1" and r["rounds_analyse"] == 2, what="the second draft")
        _, link = decision_link(runs["no"], "gate1")
        page = strip(http("GET", link)[1])
        check("draft v2" in page and "Client's glossary" not in page, f"it is said again at the second draft: {page[:800]}")
        for run in runs.values():
            close(run)
    finally:
        for key in keys.values():
            remove_client(key)


def oca_now(repo, series="20.0"):
    """The current commit of an OCA repository, as the runner's simulated GitHub check gives it."""
    return hashlib.sha1(f"{repo}@{series}".encode()).hexdigest()


def oca_seen(repo):
    """The commit a simulated analyse reports: for a client without fixed commits, and for a proposal."""
    return hashlib.sha1(repo.encode()).hexdigest()


def client_events(key):
    """What the log of client changes says: [(kind, repo, commit before, commit after)], oldest first."""
    return [(r["kind"], r["repo"], r["commit_before"] or "", r["commit_after"] or "")
            for r in sorted(rows("ca_client_events", client=key), key=lambda r: r["id"])]


def wait_events(key, n):
    end = time.time() + 30
    while time.time() < end and len(client_events(key)) < n:
        time.sleep(1)
    return client_events(key)


def t_oca_client():
    """A client's OCA repositories: on the Add a client form, each checked on GitHub (a 20.0 branch) and fixed at a commit,
    saved, logged, emailed, sent to the runner with every stage, changed with set_oca; the run report names the OCA
    dependencies. One commit everywhere: register, requests, Gate 1, Gate 3, run record and report."""
    PC, UX = f"partner-contact@{oca_now('partner-contact')}", f"server-ux@{oca_now('server-ux')}"
    key = "o" + uuid.uuid4().hex[:8]
    base = {"action": "add", "client": key, "display_name": f"OCA test {key}", "code_repo": f"test-owner/{key}-addons",
            "memory_repo": f"test-owner/memory-{key}", "version": "20.0", "edition": "community",
            "actor": "admin@code-automation.test", "simulate": "ok"}
    try:
        code, text = admin({**base, "oca_repos": "partner-contact, bad name!, ../etc"})
        check(code == 400 and "not a repository name: name!, ../etc" in text, f"bad OCA names: {code} {text[:300]}")
        code, text = admin({**base, "version": "17.0", "oca_repos": "partner-contact"})
        check(code == 400 and "Odoo version must be 20.0 or 16.0" in text, f"Odoo 17 with OCA: {code} {text[:300]}")
        code, text = admin({**base, "oca_repos": "partner-contact, web-unported"})
        check(code == 422 and "OCA/web-unported: OCA/web-unported has no 20.0 branch yet" in text, f"unported repo: {code} {text[:300]}")
        check(not rows("ca_clients", client=key), "a client with an unported OCA repository was saved")
        body = new_client(key, "OCA/partner-contact, https://github.com/OCA/server-ux.git, partner-contact")
        check(body["oca_repos"] == [PC, UX], f"OCA list not cleaned, or without the current commits: {body['oca_repos']}")
        check([r["repo"] for r in body["check"]["oca_repos"]] == ["partner-contact", "server-ux"], "the OCA check result is not returned")
        row = rows("ca_clients", client=key)[0]
        check(row["oca_repos"] == f"{PC}, {UX}", f"saved OCA list: {row['oca_repos']!r}")
        check(wait_events(key, 2) == [("added", "partner-contact", "", PC[-40:]), ("added", "server-ux", "", UX[-40:])],
              f"the log of the new client: {client_events(key)}")
        mail = [m for m in client_mails(key) if "Client added" in m["Subject"]]
        text = strip(mail_html(mail[-1])).replace(" ,", ",") if mail else ""
        check(f"OCA/partner-contact at {PC[-40:-28]}, OCA/server-ux at {UX[-40:-28]}" in text and "Found, branch 20.0" in text,
              f"the email lacks the OCA check: {text[:600]}")
        # the list travels with the run: in every stage request, and in the run's record
        run = start("sim-pass", "OCA client run", client=key)
        profile = runner_request(f"{run}-analyse-1")["client_profile"]
        check(profile.get("oca_repos") == [PC, UX], f"the runner got {profile}")
        check(run_row(run)["oca_repos"] == f"{PC}, {UX}", "the run record lacks the OCA list")
        msg, link = decision_link(run, "gate1")
        page = strip(http("GET", link)[1])
        check("OCA modules" in page and f"Client's OCA repositories OCA/partner-contact at {PC[-40:-28]}" in page and "OCA/server-ux" in page,
              "Gate 1 lacks the client's OCA repositories with their commits")
        check('name="oca__' not in http("GET", link)[1], "Gate 1 asks about OCA although nothing was proposed")
        # an LGPL-3 module on AGPL-3 ones: said at Gate 1 (page and email), at Gate 3 and in the report, and nothing is asked or stopped
        licence = "x_oca_client_run is under LGPL-3 and depends on partner_firstname (AGPL-3, OCA/partner-contact), so it may have to be under AGPL-3 too."
        for where, text in (("page", page), ("email", strip(mail_html(msg)))):
            check("Licence of the module LGPL-3" in text and "Licences to check. This is a warning, not legal advice" in text and licence in text
                  and "base_tier_validation (AGPL-3, OCA/server-ux)" in text, f"the Gate 1 {where} lacks the licence warning: {text[:2500]}")
        decide(run, "gate1", {"decision": "Approve", "comment": ""})
        row = wait_for(run, "waiting: Gate 3")
        check(runner_request(f"{run}-build-1")["client_profile"]["oca_repos"] == [PC, UX], "build lacks the OCA list")
        check(f"partner_firstname (OCA/partner-contact {PC[-40:-28]})" in row["oca_dependencies"], f"run record: {row['oca_dependencies']!r}")
        page = strip(http("GET", decision_link(run, "gate3")[1])[1])
        check("OCA dependencies" in page and "partner_firstname" in page and "same commits" in page and PC[-40:-28] in page, "Gate 3 lacks the OCA dependencies")
        check("Licences to check." in page and licence in page and "decide before the merge" in page, "Gate 3 lacks the licence warning")
        decide(run, "gate3", {"outcome": "Closed without merging", "comment": "End of test."})
        wait_for(run, "closed: not merged")
        closed = mail_waiting(run, "closed")
        report = strip(attachment_text(closed, f"{run} run report.html"))
        check("OCA modules" in report and "partner_firstname" in report and "OCA/partner-contact" in report
              and "OCA dependencies" in report, "the run report lacks the OCA dependencies")
        check("Licences to check Warnings for the person responsible for licences." in report and licence in report, "the run report lacks the licence warning")
        check(f"OCA repositories for this run: OCA/partner-contact at {PC[-40:-28]}" in report.replace(" ,", ","), "the run report lacks the commits")
        # set_oca: change the list (checked), refuse an unported one, empty it (no check needed)
        code, text = admin({"action": "set_oca", "client": key, "oca_repos": "server-ux, sale-workflow", "simulate": "ok",
                            "actor": "admin@code-automation.test"})
        now = [UX, f"sale-workflow@{oca_now('sale-workflow')}"]
        check(code == 200 and json.loads(text)["oca_repos"] == now, f"set_oca: {code} {text[:300]}")
        check(rows("ca_clients", client=key)[0]["oca_repos"] == ", ".join(now), "set_oca not saved")
        check(wait_events(key, 4)[2:] == [("removed", "partner-contact", PC[-40:], ""), ("added", "sale-workflow", "", now[1][-40:])],
              f"the log of set_oca: {client_events(key)}")
        mail = [m for m in client_mails(key) if "OCA repositories changed" in m["Subject"]]
        text = strip(mail_html(mail[-1])).replace(" ,", ",") if mail else ""
        check(f"OCA repositories before OCA/partner-contact at {PC[-40:-28]}, OCA/server-ux at" in text
              and f"OCA repositories now OCA/server-ux at {UX[-40:-28]}, OCA/sale-workflow at" in text, f"set_oca email: {text[:500]}")
        code, text = admin({"action": "set_oca", "client": key, "oca_repos": "x-unported", "simulate": "ok"})
        check(code == 422 and "no 20.0 branch" in text, f"set_oca unported: {code} {text[:200]}")
        check(rows("ca_clients", client=key)[0]["oca_repos"] == ", ".join(now), "a refused list was saved")
        code, _ = admin({"action": "set_oca", "client": "no-such-client", "oca_repos": "web"})
        check(code == 404, f"set_oca for an unknown client answered {code}")
        code, text = admin({"action": "set_oca", "client": key, "oca_repos": "", "simulate": "ok"})
        check(code == 200 and rows("ca_clients", client=key)[0]["oca_repos"] == "", f"emptying the list: {code} {text[:200]}")
        run = start("sim-pass", "OCA list emptied", client=key)
        check("oca_repos" not in runner_request(f"{run}-analyse-1")["client_profile"], "an emptied OCA list still reaches the runner")
        close(run)
    finally:
        remove_client(key)


def t_oca_versions():
    """The commits of a client's OCA repositories: typed when a repository is added, moved only by update_oca (old and new
    commit logged and emailed), never by set_oca; a wrong, short or unknown commit is refused and nothing is saved. A client
    of before commits were fixed keeps working: its run is fixed at analyse, and the weekly sync fixes the client once."""
    key, old = "p" + uuid.uuid4().hex[:8], "p" + uuid.uuid4().hex[:8]
    A, B, zero = "a" * 40, "b" * 40, "0" * 40
    cur = oca_now("partner-contact")
    ask = lambda action, repos, who=key: admin({"action": action, "client": who, "oca_repos": repos, "simulate": "ok",      # noqa: E731
                                                "actor": "admin@code-automation.test"})
    saved = lambda who=key: rows("ca_clients", client=who)[0]["oca_repos"]                                                  # noqa: E731
    try:
        body = new_client(key, f"partner-contact@{A.upper()}, server-ux")
        first = f"partner-contact@{A}, server-ux@{oca_now('server-ux')}"
        check(saved() == first and body["check"]["oca_repos"][0]["latest"] == cur, f"the typed commit was not saved: {saved()}")
        # refused, each with its reason, and nothing changes
        for action, repos, status, reason in (
                ("set_oca", "partner-contact@9c28e78", 400, "not a full commit: partner-contact: 9c28e78"),
                ("set_oca", f"web@{A}, web@{B}", 400, "web is named with two commits"),
                ("set_oca", f"partner-contact@{B}, server-ux", 400, f"partner-contact is fixed at {A[:12]}"),
                ("set_oca", f"web@{zero}", 422, f"OCA/web has no commit {zero} on its 20.0 branch"),
                ("update_oca", f"partner-contact@{zero}", 422, "has no commit"),
                ("update_oca", "partner-contact@main", 400, "not a full commit"),
                ("update_oca", "web", 400, "Not among"),
                ("update_oca", f"partner-contact@{A}", 409, "Nothing to update")):
            code, text = ask(action, repos)
            check(code == status and reason in text, f"{action} {repos[:40]}: {code} {text[:300]}")
        check(saved() == first and len(client_events(key)) == 2, f"a refused change left something: {saved()} {client_events(key)}")
        code, _ = ask("update_oca", "", "no-such-client")
        check(code == 404, f"update_oca for an unknown client answered {code}")
        # set_oca keeps the commit of a repository the client has
        code, text = ask("set_oca", "partner-contact, server-ux, web")
        check(code == 200 and saved() == f"{first}, web@{oca_now('web')}", f"set_oca moved a commit: {saved()}")
        # one repository to the production commit, then all of them to the current one
        code, text = ask("update_oca", f"partner-contact@{B}")
        check(code == 200 and json.loads(text)["oca_changes"] == [{"repo": "partner-contact", "kind": "updated", "commit_before": A,
              "commit_after": B}] and f"partner-contact@{B}" in saved() and "server-ux@" in saved(), f"update_oca: {code} {text[:400]}")
        check(f"moved from {A[:12]} to {B[:12]}" in json.loads(text)["message"], f"the answer: {text[:300]}")
        mail = [m for m in client_mails(key) if "OCA versions updated" in m["Subject"]]
        text = strip(mail_html(mail[-1])).replace(" ,", ",") if mail else ""
        check(f"OCA/partner-contact {A[:12]} {B[:12]} Compare on GitHub" in text and "Runs already started keep theirs" in text, f"update_oca email: {text[:900]}")
        code, text = ask("update_oca", "")
        check(code == 200 and saved() == f"partner-contact@{cur}, server-ux@{oca_now('server-ux')}, web@{oca_now('web')}", f"update all: {code} {saved()}")
        check(wait_events(key, 5)[3:] == [("updated", "partner-contact", A, B), ("updated", "partner-contact", B, cur)], f"the log: {client_events(key)}")
        row = rows("ca_client_events", client=key)[-1]
        check(row["actor"] == "admin@code-automation.test" and row["at"], f"who and when: {row}")
        # a run keeps the commits it started with, also when an admin updates the client in between
        run = start("sim-pass", "Commits stay", client=key)
        wait_for(run, "waiting: Gate 1")
        ask("update_oca", f"partner-contact@{B}")
        check(f"partner-contact@{B}" in saved(), "the client was not updated")
        decide(run, "gate1", {"decision": "Approve", "comment": ""})
        row = wait_for(run, "waiting: Gate 3")
        for stage in ("analyse", "build", "review"):
            check(runner_request(f"{run}-{stage}-1")["client_profile"]["oca_repos"][0] == f"partner-contact@{cur}", f"{stage} got another commit")
        check(row["oca_repos"].startswith(f"partner-contact@{cur}") and f"(OCA/partner-contact {cur[:12]})" in row["oca_dependencies"], f"run record: {row['oca_repos']}")
        close(run)
        # a client of before: names only
        api("POST", f"/data-tables/{table_id('ca_clients')}/rows", {"data": [{
            "client": old, "display_name": f"OCA test {old}", "code_repo": f"https://github.com/test-owner/{old}.git",
            "memory_repo": f"https://github.com/test-owner/memory-{old}.git", "default_branch": "main", "system": "odoo", "version": "20.0",
            "edition": "community", "active": True, "oca_repos": "partner-contact, server-ux", "added_by": "run_tests.py"}], "returnType": "count"})
        run = start("sim-pass", "Client without commits", client=old)
        wait_for(run, "waiting: Gate 1")
        check(runner_request(f"{run}-analyse-1")["client_profile"]["oca_repos"] == ["partner-contact", "server-ux"], "the names alone are sent")
        fixed = f"partner-contact@{oca_seen('partner-contact')}, server-ux@{oca_seen('server-ux')}"
        check(run_row(run)["oca_repos"] == fixed, f"the run record lacks the commits of analyse: {run_row(run)['oca_repos']}")
        decide(run, "gate1", {"decision": "Approve", "comment": ""})
        wait_for(run, "waiting: Gate 3")
        check(runner_request(f"{run}-build-1")["client_profile"]["oca_repos"] == fixed.split(", "), "the build got other commits than analyse")
        close(run)
        check(saved(old) == "partner-contact, server-ux", "a run changed the client's register")
        others = {r["client"]: r["oca_repos"] for r in rows("ca_clients") if r["client"] != old}
        before = oca_mails()
        http("POST", f"{N8N}/webhook/{P}/admin/oca-sync", {"simulate": True, "fix_clients": [old]}, {"X-CA-Token": CA_TOKEN})
        want = [("commit fixed", r, "", oca_now(r)) for r in ("partner-contact", "server-ux")]
        check(wait_events(old, 2) == want, f"the weekly sync did not fix the client: {client_events(old)}")
        check(saved(old) == ", ".join(f"{r}@{oca_now(r)}" for r in ("partner-contact", "server-ux")), f"the register: {saved(old)}")
        end, new = time.time() + 30, []
        while time.time() < end and not new:
            new = [m for i, m in oca_mails().items() if i not in before]
            time.sleep(1)
        text = strip(mail_html(new[0])) if new else ""
        check("OCA repositories are now fixed at a commit" in text and f"OCA/partner-contact not fixed {oca_now('partner-contact')[:12]}" in text,
              f"the email about the fixed commits: {text[:700]}")
        # the sync never moves a commit that is there
        api_rows = lambda: {r["client"]: r["oca_repos"] for r in rows("ca_clients") if r["client"] != old}               # noqa: E731
        ask("update_oca", f"partner-contact@{A}", old)
        http("POST", f"{N8N}/webhook/{P}/admin/oca-sync", {"simulate": True, "fix_clients": [old]}, {"X-CA-Token": CA_TOKEN})
        time.sleep(15)
        check(saved(old).startswith(f"partner-contact@{A},"), f"the weekly sync moved a commit: {saved(old)}")
        check(api_rows() == others, "the sync of one test client changed another client")
    finally:
        remove_client(key)
        remove_client(old)


def t_odoo16():
    """An Odoo 16.0 Enterprise client: OCA repositories checked on their 16.0 branch (an unported one refused with the
    16.0 reason), the email says whether Odoo Enterprise is available to the checks, runs reach the runner with Odoo
    16.0 Enterprise and the OCA list, Gate 1 shows proposals checked for 16.0, and set_oca checks on 16.0."""
    key = "v" + uuid.uuid4().hex[:8]
    base = {"action": "add", "client": key, "display_name": f"Odoo 16 test {key}", "code_repo": f"test-owner/{key}-addons",
            "memory_repo": f"test-owner/memory-{key}", "version": "16.0", "edition": "Enterprise",
            "actor": "admin@code-automation.test", "simulate": "ok"}
    try:
        code, text = admin({**base, "oca_repos": "partner-contact, web-unported"})
        check(code == 422 and "OCA/web-unported: OCA/web-unported has no 16.0 branch yet: its modules are not ported to "
              "Odoo 16.0" in text, f"unported on 16.0: {code} {text[:300]}")
        code, text = admin({**base, "oca_repos": "partner-contact"})
        body = json.loads(text)
        check(code == 201 and body["check"]["series"] == "16.0", f"add a 16.0 client: {code} {text[:300]}")
        row = rows("ca_clients", client=key)[0]
        check(row["version"] == "16.0" and row["edition"] == "enterprise" and row["oca_repos"] == f"partner-contact@{oca_now('partner-contact', '16.0')}", f"saved: {row}")
        mail = [m for m in client_mails(key) if "Client added" in m["Subject"]]
        text = strip(mail_html(mail[-1])) if mail else ""
        check("Odoo 16.0 Enterprise" in text and "Found, branch 16.0" in text
              and "Odoo Enterprise for the checks Not available" in text, f"the 16.0 client's email: {text[:600]}")
        run = start("sim-pass", "Odoo 16 client run", client=key)
        profile = runner_request(f"{run}-analyse-1")["client_profile"]
        check(profile["version"] == "16.0" and profile["edition"] == "enterprise" and profile["oca_repos"] == [f"partner-contact@{oca_now('partner-contact', '16.0')}"],
              f"the runner got {profile}")
        page = strip(http("GET", decision_link(run, "gate1")[1])[1])
        check("Client's OCA repositories OCA/partner-contact" in page, "Gate 1 lacks the 16.0 client's OCA repositories")
        close(run)
        code, text = admin({"action": "set_oca", "client": key, "oca_repos": "x-unported", "simulate": "ok"})
        check(code == 422 and "no 16.0 branch" in text, f"set_oca on a 16.0 client: {code} {text[:200]}")
        code, text = admin({"action": "set_oca", "client": key, "oca_repos": "", "simulate": "ok"})
        check(code == 200, f"emptying the 16.0 client's list: {code} {text[:200]}")
        run = start("sim-pass", "Odoo 16 proposal [oca]", client=key)     # [oca]: the simulated agent proposes one
        page = strip(http("GET", decision_link(run, "gate1")[1])[1])
        check("OCA/partner-contact" in page and "Available on 16.0" in page, "Gate 1 does not show the proposal as checked for 16.0")
        decide(run, "gate1", {"decision": "Approve", "oca__partner-contact": "Do not add", "comment": ""})
        close(run)
    finally:
        remove_client(key)


def t_oca_gate1():
    """The agent proposes an OCA repository: Gate 1 shows it (checked for 20.0) and asks Add or Do not add with Approve.
    Declined, the build gets the decision and the client is unchanged; added, it joins the client's OCA repositories at the
    commit the page showed,
    the build may use it, later runs start with it, and the run report records the decision."""
    key = "g" + uuid.uuid4().hex[:8]
    PC = f"partner-contact@{oca_seen('partner-contact')}"
    try:
        new_client(key)
        # 1. declined
        run = start("sim-pass", "Partner names [oca]", client=key)
        wait_for(run, "waiting: Gate 1")
        msg, link = decision_link(run, "gate1")
        raw = http("GET", link)[1]
        page = strip(raw)
        check("The agent proposes adding these OCA repositories" in page and "OCA/partner-contact" in page
              and "Available on 20.0" in page and "OCA/l10n-malaysia" in page and "Cannot be added" in page,
              f"Gate 1 does not show the proposals: {page[:600]}")
        check("OCA/partner-contact" in strip(mail_html(msg)), "the Gate 1 email lacks the proposal")
        check("A licence to check." in page and "If you add OCA/partner-contact: x_partner_names_oca is under LGPL-3 and depends on partner_firstname (AGPL-3" in page,
              "Gate 1 does not say what adding the proposal means for the licence")
        check('name="oca__partner-contact"' in raw and 'name="oca__l10n-malaysia"' not in raw,
              "only a proposal checked for 20.0 can be added")
        _, page = decide(run, "gate1", {"decision": "Approve", "comment": ""}, expect=400)
        check("is required for this choice" in strip(page), "Approve without the OCA decision was accepted")
        decide(run, "gate1", {"decision": "Approve", "oca__partner-contact": "Do not add", "comment": ""})
        row = wait_for(run, "waiting: Gate 3")
        check("(OCA: partner-contact not added)" in row["gate1"], f"Gate 1 record: {row['gate1']}")
        build = runner_request(f"{run}-build-1")
        check(build["input"].get("oca_decisions") == [{"repo": "partner-contact", "modules": ["partner_firstname"], "added": False,
              "decided_by": "requester@code-automation.test"}], f"build input: {build['input'].get('oca_decisions')}")
        check("oca_repos" not in build["client_profile"], "a declined repository reached the runner")
        check(rows("ca_clients", client=key)[0]["oca_repos"] in ("", None), "a declined repository was added to the client")
        check(("oca repo declined", "analyse", "gate1", "OCA/partner-contact") in kinds(run), "no 'oca repo declined' event")
        check(not [m for m in client_mails(key) if "OCA repositories changed" in m["Subject"]],
              "the admins were emailed although nothing was added")
        close(run)
        report = strip(attachment_text(mail_waiting(run, "closed"), f"{run} run report.html"))
        check("OCA repositories for this run: none." in report and "Every stage used these commits" not in report, "the report speaks of commits of no repository")
        check("to check" not in report, "the report warns about a licence, but the repository was not added")
        # 2. added
        run = start("sim-pass", "Partner names again [oca]", client=key)
        wait_for(run, "waiting: Gate 1")
        decide(run, "gate1", {"decision": "Approve", "oca__partner-contact": "Add to the client", "comment": ""})
        row = wait_for(run, "waiting: Gate 3")
        check("(OCA: partner-contact added)" in row["gate1"] and row["oca_repos"] == PC, f"run record: {row['gate1']} / {row['oca_repos']}")
        build = runner_request(f"{run}-build-1")
        check(build["client_profile"].get("oca_repos") == [PC], f"build profile: {build['client_profile']}")
        check(wait_events(key, 1) == [("added", "partner-contact", "", PC[-40:])] and rows("ca_client_events", client=key)[0]["run_id"] == run,
              f"the log of the addition: {client_events(key)}")
        check(build["input"]["oca_decisions"][0]["added"] is True, "build input lacks the decision")
        check(runner_request(f"{run}-review-1")["input"]["oca_decisions"][0]["repo"] == "partner-contact", "review lacks the decision")
        client = rows("ca_clients", client=key)[0]
        check(client["oca_repos"] == PC and f"Gate 1 of run {run}" in client["changed_by"], f"client row: {client}")
        check(("oca repo added", "analyse", "gate1", "OCA/partner-contact") in kinds(run), "no 'oca repo added' event")
        end, mail = time.time() + 60, []
        while not mail and time.time() < end:
            mail = [m for m in client_mails(key) if "OCA repositories changed" in m["Subject"]]
            time.sleep(2)
        check(mail, "the admins were not emailed about the OCA repository added at Gate 1")
        text = strip(mail_html(mail[-1])).replace(" ,", ",")
        check(f"during run {run}" in text and f"Added at Gate 1 OCA/partner-contact at {PC[-40:-28]} (partner_firstname)" in text
              and "OCA repositories before none" in text and "OCA repositories now OCA/partner-contact" in text
              and "Decided by requester@code-automation.test" in text and "Test run (simulated)" in text
              and "Change OCA repositories form" in text, f"the Gate 1 OCA email: {text[:600]}")
        check(mail[-1]["To"] and all(t["Address"] for t in mail[-1]["To"]), "the Gate 1 OCA email has no recipient")
        check(to_of(mail[-1]) == sorted({f"requester@{TEST_DOMAIN}", *admins()}), f"the Gate 1 OCA email went to {to_of(mail[-1])}")
        decide(run, "gate3", {"outcome": "Closed without merging", "comment": "End of test."})
        wait_for(run, "closed: not merged")
        report = strip(attachment_text(mail_waiting(run, "closed"), f"{run} run report.html"))
        check("Proposed at Gate 1" in report and "Added to the client" in report, "the run report lacks the Gate 1 OCA decision")
        # 3. a later run starts with it, and is not asked again
        run = start("sim-pass", "Later run [oca] [agpl]", client=key)      # [agpl]: the module is under AGPL-3 itself
        check(runner_request(f"{run}-analyse-1")["client_profile"].get("oca_repos") == [PC], "a later run lacks the added repository")
        wait_for(run, "waiting: Gate 1")
        raw = http("GET", decision_link(run, "gate1")[1])[1]
        check('name="oca__' not in raw, "Gate 1 asks again about a repository the client already has")
        check("Licence of the module AGPL-3" in strip(raw) and "to check." not in strip(raw), "Gate 1 warns about AGPL-3 on AGPL-3")
        close(run)
    finally:
        remove_client(key)


def oca_mails():
    q = 'subject:"[OCA library]"'
    res = json.loads(http("GET", f"{MAILPIT}/api/v1/search?" + urllib.parse.urlencode({"query": q, "limit": 50}))[1])
    return {m["ID"]: m for m in res.get("messages", [])}


def t_oca_sync():
    """The weekly OCA library sync (run on demand here): every active client's OCA repositories; a repository that
    cannot be synced is emailed to the admins with the reason; nothing to report sends nothing."""
    key = "s" + uuid.uuid4().hex[:8]
    api("POST", f"/data-tables/{table_id('ca_clients')}/rows", {"data": [{
        "client": key, "display_name": f"OCA sync test {key}", "code_repo": f"https://github.com/test-owner/{key}.git",
        "memory_repo": f"https://github.com/test-owner/memory-{key}.git", "default_branch": "main", "system": "odoo",
        "version": "20.0", "edition": "community", "active": True, "oca_repos": "partner-contact, web-unported",
        "added_by": "run_tests.py"}, {
        "client": key + "-16", "display_name": f"OCA sync test {key} 16", "code_repo": f"https://github.com/test-owner/{key}-16.git",
        "memory_repo": f"https://github.com/test-owner/memory-{key}-16.git", "default_branch": "main", "system": "odoo",
        "version": "16.0", "edition": "enterprise", "active": True, "oca_repos": "server-ux, web16-unported",
        "added_by": "run_tests.py"}], "returnType": "count"})
    try:
        before = oca_mails()
        code, _ = http("POST", f"{N8N}/webhook/{P}/admin/oca-sync", {"simulate": True}, {"X-CA-Token": CA_TOKEN})
        check(code == 200, f"the OCA sync webhook answered {code}")
        end, new = time.time() + 60, []
        while time.time() < end and not new:
            new = [m for i, m in oca_mails().items() if i not in before]
            time.sleep(2)
        check(new, "no email about the repository that could not be synced")
        text = strip(mail_html(new[0]))
        check("Some OCA repositories need attention" in text and "OCA/web-unported" in text and "no 20.0 branch" in text
              and "partner-contact" in text and "Simulated" in text, f"the sync email: {text[:500]}")
        # one sync per Odoo version, each with its own clients' repositories, in one email
        check(len(new) == 1, f"{len(new)} emails for one sync")
        v16 = text[text.find("Odoo 16.0"):]
        check("Odoo 20.0" in text and "Odoo 16.0" in text and "OCA/web16-unported" in v16 and "no 16.0 branch" in v16
              and "server-ux" in v16 and "web-unported " not in v16.replace("web16-unported", ""),
              f"the sync email does not separate the versions: {text[:900]}")
        code, _ = http("POST", f"{N8N}/webhook/{P}/admin/oca-sync", {"simulate": True}, {"X-CA-Token": "wrong"})
        check(code in (401, 403), f"the OCA sync webhook without its token answered {code}")
    finally:
        delete_client(key)
        delete_client(key + "-16")
    before = oca_mails()
    code, _ = http("POST", f"{N8N}/webhook/{P}/admin/oca-sync", {"simulate": True}, {"X-CA-Token": CA_TOKEN})
    check(code == 200, f"the OCA sync webhook answered {code}")
    time.sleep(20)
    check(not [i for i in oca_mails() if i not in before], "an email was sent although every repository synced")


def runner_request(request_id):
    """The stage request the runner received."""
    return runner_job(request_id)["request"]


def runner_job(request_id):
    """The runner's job file for a stage request (waits up to 60 s for it to arrive)."""
    end = time.time() + 60
    while True:
        out = subprocess.run(["docker", "exec", RUNNER_CONTAINER, "cat", f"/work/jobs/{request_id}.json"],
                             capture_output=True, text=True)
        if out.returncode == 0 and out.stdout.strip():
            return json.loads(out.stdout)
        check(time.time() < end, f"the runner has no job {request_id}")
        time.sleep(2)


def t_module_name():
    """The optional module name: tidied and shown as it will be, used by every stage, in the emails, the record, the report and the as-built spec; another name a person
    asks for at Gate 1 counts more, and the page says why; a module the client has; a name that cannot work ends the run before it costs anything; without a name
    nothing speaks of one. (What a name may look like: intake_checks. What the real stage checks: the runner's tests.)"""
    typed, name = "TM Sale Credit Limit", "tm_sale_credit_limit"
    run, plain = start("sim-pass", "Named module", module_name=typed), start("sim-pass", "Module without a name")
    there, taken = start("sim-pass", "Named module of the client [there]", module_name="x_there"), start("sim-pass", "A name that is taken", module_name="sale")

    def gate1(r):
        wait_for(r, "waiting: Gate 1")
        msg, link = decision_link(r, "gate1")
        return (("email", strip(mail_html(msg))), ("page", strip(http("GET", link)[1])))

    row = wait_for(run, "waiting: Gate 1")
    check((row["module_asked"], row["module"]) == (name, name), f"the record: {row['module_asked']!r} {row['module']!r}")
    check(runner_request(f"{run}-analyse-1")["module_name"] == name, "analyse did not get the name")
    check(f'Module name {name} , written by you as "{typed}"' in strip(mail_html(mails(run, "Your run has started")[0])), "the start email does not show the tidied name")
    check(any(e["kind"] == "run started" and e["detail"].endswith(f". Module name asked for: {name}") for e in events(run)), "the log does not have the name")
    for where, text in gate1(run):
        check(f"Module {name} · the name asked for. A new module." in text, f"the Gate 1 {where}: {text[:900]}")
    # a person asks for another name at Gate 1
    decide(run, "gate1", {"decision": "Request changes", "comment": "Please name the module tm_credit_guard instead."})
    row = wait_for(run, lambda r: r["status"] == "waiting: Gate 1" and r["rounds_analyse"] == 2, what="the second draft")
    check((row["module_asked"], row["module"]) == (name, "tm_credit_guard"), f"the record after the change: {row['module_asked']!r} {row['module']!r}")
    for where, text in gate1(run):
        check(f"Module tm_credit_guard · not {name} , which was asked for at the start: Asked for in the change request at Gate 1 (simulated). A new module." in text, f"the second Gate 1 {where}: {text[:900]}")
    decide(run, "gate1", {"decision": "Approve", "comment": ""})
    wait_for(run, "waiting: Gate 3")
    check(all(runner_request(f"{run}-{x}-1")["module_name"] == "tm_credit_guard" for x in ("build", "review")), "a later stage got another name than the approved one")
    check("tm_credit_guard/__manifest__.py" in run_row(run)["files_changed"], f"built: {run_row(run)['files_changed']}")
    decide(run, "gate3", {"outcome": "Merged", "comment": ""})
    wait_for(run, "waiting: Gate 4")
    decide(run, "gate4", {"outcome": "Released", "defects": "0", "comment": ""})
    row = to_gate5_and_done(run)
    check(row["module"] == "tm_credit_guard" and runner_request(f"{run}-remember-1")["input"]["as_built"]["module"] == "tm_credit_guard", "the as-built spec names another module")
    report = strip(attachment_text(mails(run, "The run is complete")[-1], f"{run} run report.html"))
    check(f"Module tm_credit_guard, instead of {name}, which was asked for at the start" in report and "Module: tm_credit_guard , version" in report, f"the report: {report[:1500]}")

    for where, text in gate1(there):
        check("Module x_there · the name asked for. The client has this module already, so this run changes it." in text, f"the Gate 1 {where} of a module the client has: {text[:900]}")
    decide(there, "gate1", {"decision": "Reject", "comment": "End of test."})
    wait_for(there, "rejected: Gate 1")
    check("Module x_there Outcome" in strip(attachment_text(mails(there, "rejected at Gate 1")[-1], f"{there} run report.html")), "the report of a rejected run lacks the module")

    row = wait_for(taken, "failed: analyse")
    check("sale is a module of standard Odoo 20.0. Nothing was built and nothing was spent." in row["summary"] and not row["cost_usd"], f"{row['summary']} {row['cost_usd']}")
    check(not any(k[0] == "gate opened" for k in kinds(taken)), "a name that cannot work was offered for retry")
    check("Start a new run with another name" in strip(mail_html(mails(taken, "stopped at the analyse stage")[-1])), "the email does not say what to do")

    row = wait_for(plain, "waiting: Gate 1")
    check(not row["module_asked"] and row["module"] == "x_module_without_a_name" and "module_name" not in runner_request(f"{plain}-analyse-1"), f"without a name: {row['module_asked']!r} {row['module']!r}")
    for where, text in (*gate1(plain), ("start email", strip(mail_html(mails(plain, "Your run has started")[0])))):
        check("the name asked for" not in text and "Module name" not in text, f"the {where} speaks of a name nobody asked for")
    close(plain)
    report = strip(attachment_text(mails(plain, "closed at Gate 3")[-1], f"{plain} run report.html"))
    table = report[report.index(f"Run {plain}"):report.index("Outcome")]                 # below the title, which is the project's name
    check("Category Enhancement" in table and "Module" not in table, f"the report speaks of a name nobody asked for: {report[:600]}")


def t_category():
    """'Not sure': the agent suggests the category, Gate 1 shows why and preselects it, the approver changes it, and the
    build is sent the confirmed category. A chosen category is shown as the requester's, with the agent's view."""
    run = start("sim-pass", "Sales report by region", category="auto")
    check(runner_request(f"{run}-analyse-1")["category"] == "auto", "analyse was not told the category is open")
    row = wait_for(run, "waiting: Gate 1")
    check(row["category"] == "report", f"after analyse the category is {row['category']!r}, expected the suggestion 'report'")
    _, link = decision_link(run, "gate1")
    _, page = http("GET", link)
    check("suggested by the agent" in strip(page), "Gate 1 does not say the agent suggested the category")
    check(re.search(r'name="category" value="Report"[^>]*checked', page), "the suggested category is not preselected")
    decide(run, "gate1", {"decision": "Approve", "category": "Enhancement", "comment": "It changes behaviour."})
    row = wait_for(run, "waiting: Gate 3")
    check(row["category"] == "enhancement", f"after Gate 1 the category is {row['category']!r}")
    check("(category: Enhancement)" in row["gate1"], f"Gate 1 record lacks the category: {row['gate1']}")
    k = kinds(run)
    check(("category suggested", "analyse", "", "report") in k, f"no 'category suggested' event: {k}")
    check(("category changed", "", "gate1", "enhancement") in k, f"no 'category changed' event: {k}")
    check(runner_request(f"{run}-build-1")["category"] == "enhancement", "the build was not sent the confirmed category")
    close(run)
    own = start("sim-pass", "Delivery slip report", category="report")
    wait_for(own, "waiting: Gate 1")
    _, page = http("GET", decision_link(own, "gate1")[1])
    check("chosen by the requester; the agent agrees" in strip(page), "a chosen category is not shown as the requester's")
    check('name="category"' not in page, "Gate 1 asks for the category although requester and agent agree")
    close(own)
    # the agent disagrees with the requester: the approver decides, the requester's choice preselected
    odd = start("sim-pass", "Monthly sales report", category="enhancement")
    wait_for(odd, "waiting: Gate 1")
    _, page = http("GET", decision_link(odd, "gate1")[1])
    check("but the agent thinks it is Report" in strip(page), "the agent's different view is not shown")
    check(re.search(r'name="category" value="Enhancement"[^>]*checked', page), "a disputed category is not asked, with the requester's preselected")
    close(odd)


def category_every_way(label, chosen, open_project, disputed):
    """A category on every way into a run: chosen by the requester (project name chosen), suggested by the agent and confirmed (open_project),
    chosen instead of another one at Gate 1 (disputed). The build is sent it, and emails and pages show it. The simulated agent reads the category
    from the project's name (runner/simulate.py)."""
    value = label.lower()
    # chosen by the requester (any case, as the API allows), the agent agrees: a fact, not a field
    own = start("sim-pass", chosen, category=label)
    row = wait_for(own, "waiting: Gate 1")
    check(row["category"] == value, f"a run started as {label} has the category {row['category']!r}")
    msg, link = decision_link(own, "gate1")
    _, page = http("GET", link)
    check("chosen by the requester; the agent agrees" in strip(page) and 'name="category"' not in page, f"{label} chosen and agreed is asked again")
    check(re.search(rf"Category\s*{label}\b", strip(page)), f"the page does not show the category {label}")
    check(re.search(rf"Category\s*{label}\b", strip(mail_html(msg))), f"the Gate 1 email does not show the category {label}")
    decide(own, "gate1", {"decision": "Approve", "comment": ""})
    wait_for(own, "waiting: Gate 3")
    check(runner_request(f"{own}-build-1")["category"] == value, f"the build of a run started as {label} was not sent it")
    close(own)
    report = strip(attachment_text(mails(own, "closed at Gate 3")[-1], f"{own} run report.html"))
    check(f"Category {label}" in report, f"the run report does not show the category {label}")
    # not sure: the agent suggests it
    run = start("sim-pass", open_project, category="auto")
    row = wait_for(run, "waiting: Gate 1")
    check(row["category"] == value, f"after analyse the category is {row['category']!r}, expected the suggestion {value!r}")
    _, page = http("GET", decision_link(run, "gate1")[1])
    check(re.findall(r'name="category" value="([^"]*)"', page) == CATEGORIES, "Gate 1 does not offer every category")
    check(re.search(rf'name="category" value="{label}"[^>]*checked', page), f"the suggested category {label} is not preselected")
    decide(run, "gate1", {"decision": "Approve", "category": label, "comment": ""})
    row = wait_for(run, "waiting: Gate 3")
    check(row["category"] == value and f"(category: {label})" in row["gate1"], f"the record after Gate 1: {row['category']!r}, {row['gate1']}")
    check(runner_request(f"{run}-build-1")["category"] == value, f"the build was not sent the category {value}")
    k = kinds(run)
    check(("category suggested", "analyse", "", value) in k, f"no 'category suggested' event: {k}")
    check(not [e for e in k if e[0] == "category changed"], f"a confirmed suggestion is recorded as a change: {k}")
    close(run)
    # the agent thinks it is this one, the requester chose another category; the approver follows the agent
    odd = start("sim-pass", disputed, category="enhancement")
    wait_for(odd, "waiting: Gate 1")
    _, page = http("GET", decision_link(odd, "gate1")[1])
    check(f"but the agent thinks it is {label}" in strip(page), f"the agent's view that it is {label} is not shown")
    check(re.search(r'name="category" value="Enhancement"[^>]*checked', page), "the requester's category is not preselected")
    decide(odd, "gate1", {"decision": "Approve", "category": label, "comment": ""})
    wait_for(odd, "waiting: Gate 3")
    check(("category changed", "", "gate1", value) in kinds(odd), f"the change to {label} is not recorded")
    check(runner_request(f"{odd}-build-1")["category"] == value, "the build was not sent the changed category")
    close(odd)


def t_category_form():
    """The category Form, on every way into a run."""
    category_every_way("Form", "Delivery slip form", "Printed form for the warehouse", "Delivery slip form with a barcode")


def t_category_workflow():
    """The category Workflow, on every way into a run."""
    category_every_way("Workflow", "Approval of vehicle requests", "Workflow for site visits", "Approval workflow with a reminder")


def t_category_interface():
    """The category Interface, on every way into a run."""
    category_every_way("Interface", "Carrier interface", "Exchange of orders with the web shop", "Interface for shipment messages")


def t_category_conversion():
    """The category Conversion, on every way into a run."""
    category_every_way("Conversion", "Conversion of the customer list", "Opening stock from the old system", "Migration of open orders")


def t_priority():
    """The runner is busy: a high-priority stage that arrives later starts before a waiting low-priority one."""
    busy = start("sim-slow", "Priority: keeps the runner busy")
    end = time.time() + 60
    while runner_job(f"{busy}-analyse-1")["state"] != "running":
        check(time.time() < end, "the busy stage never started")
        time.sleep(1)
    low = start("sim-pass", "Priority: low, arrived first", priority="low")
    check(runner_job(f"{low}-analyse-1")["state"] == "queued", "the low-priority stage did not wait")
    high = start("sim-pass", "Priority: high, arrived second", priority="high")
    check(runner_job(f"{high}-analyse-1")["state"] == "queued", "the high-priority stage did not wait")
    wait_for(low, "waiting: Gate 1", timeout=240)
    wait_for(high, "waiting: Gate 1", timeout=60)
    lo, hi = runner_job(f"{low}-analyse-1"), runner_job(f"{high}-analyse-1")
    check(hi["accepted_at"] >= lo["accepted_at"], "the test sent the stages in the wrong order")
    check(hi["started_at"] < lo["started_at"], f"high started {hi['started_at']}, low started {lo['started_at']}: not by priority")
    wait_for(busy, "waiting: Retry", timeout=240)
    decide(busy, "retry", {"decision": "Stop"})
    wait_for(busy, "failed: analyse")
    close(low)
    close(high)


SCENARIOS = {f.__name__[2:]: f for f in [t_form, t_clients, t_glossary, t_category, t_category_form, t_category_workflow, t_category_interface, t_category_conversion, t_module_name, t_happy, t_questions_reject, t_gate1_reject, t_requirements,
                                         t_notes, t_build_loops, t_round_limit, t_gate2_fail, t_gate2_retry,
                                         t_secret_stop,
                                         t_retry, t_slow, t_live_preflight, t_security, t_github, t_stopped, t_stopped_answer, t_stopped_not, t_stopped_stage,
                                         t_github_missed, t_large_spec, t_reminders, t_priority, t_expiry, t_drive,
                                         t_cost_limit, t_oca_client, t_oca_versions, t_oca_gate1, t_oca_sync, t_odoo16]}
ALONE = {"stopped", "stopped_stage", "priority", "expiry", "clients", "glossary", "drive", "cost_limit", "oca_client", "oca_versions", "oca_gate1", "oca_sync", "odoo16"}
# stopped counts reminders, which the reminders scenario sends to every open run; priority and stopped_stage need the runner to themselves; expiry and drive change settings; clients, glossary and the OCA scenarios add clients,
# which republishes the intake workflow (webhooks blink), and oca_sync adds a client row the intake form does not list


def runner_free():
    """Waits until the runner has nothing to do. The last suite may have left slow stages in its queue, and a full queue refuses new ones. A live run
    counts too: the tests never run next to one."""
    def jobs():
        out = subprocess.run(["docker", "exec", RUNNER_CONTAINER, "python3", "-c",
                              "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8000/health').read().decode())"], capture_output=True, text=True).stdout
        return json.loads(out)["jobs"]
    end, now = time.time() + 1200, jobs()
    if now["running"] or now["queued"]:
        print(f"Waiting for the runner: {now['running']} stage(s) at work, {now['queued']} in its queue", flush=True)
    while now["running"] or now["queued"]:
        if time.time() > end:
            raise SystemExit(f"The runner is still busy after 20 minutes ({now}): look at docker compose logs runner. No test was started.")
        time.sleep(3)
        now = jobs()


def run_one(name):
    t0 = time.time()
    try:
        SCENARIOS[name]()
        result = ("PASS", "")
    except Fail as e:
        result = ("FAIL", str(e))
    except Exception as e:  # noqa: BLE001
        result = ("ERROR", f"{e.__class__.__name__}: {e}\n{traceback.format_exc(limit=3)}")
    with PRINT:
        print(f"{result[0]:5}  {name:18} {time.time() - t0:6.0f} s  {result[1][:400]}", flush=True)
    return name, result


def main():
    names = sys.argv[1:] or list(SCENARIOS)
    unknown = [n for n in names if n not in SCENARIOS]
    if unknown:
        raise SystemExit(f"unknown scenario(s): {', '.join(unknown)}; known: {', '.join(SCENARIOS)}")
    runner_free()
    print(f"Running {len(names)} scenario(s) against {N8N} ({LAYOUT} layout: /webhook/{P}/...)")
    results = []
    # Test runs never write to the real Google Drive: Drive is off while they start (the drive scenario turns it on
    # for its own runs only), and the setting is put back afterwards.
    before = test_settings()
    try:
        with cf.ThreadPoolExecutor(max_workers=8) as pool:
            results += pool.map(run_one, [n for n in names if n not in ALONE])
        results += [run_one(n) for n in names if n in ALONE]
    finally:
        set_settings(**before)
    left = [r["run_id"] for r in rows("ca_runs") if not r.get("finished_at") and r.get("requested_by") == "requester@code-automation.test"]
    if left:
        print(f"Test runs still open (a failed scenario left them): {', '.join(left)}")
    failed = [n for n, (s, _) in results if s != "PASS"]
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed" + (f": {', '.join(failed)}" if failed else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
