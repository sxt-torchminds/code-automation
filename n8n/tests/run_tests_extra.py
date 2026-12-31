"""
More end-to-end paths of the CA workflows: the branches run_tests.py does not reach. Same stack, same helpers, no AI, no cost.

    python n8n/tests/run_tests_extra.py                  # every scenario (about 40 minutes)
    python n8n/tests/run_tests_extra.py expiries delivered   # only the named scenarios

Never run it at the same time as run_tests.py: both change ca_settings for a moment and need the runner's queue.

Results the simulation cannot give (retries used up, no lessons, a result n8n cannot use) are delivered to the waiting
run by this script, as the runner would (same resume URL, X-Runner-Token, contract/result.schema.json), while a slow
simulated stage keeps the runner itself busy.
"""
import base64
import concurrent.futures as cf
import json
import os
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import run_tests as t
from run_tests import Fail, check, close, decide, decision_link, github, http, kinds, mail_html, mails, pr_payload, \
    run_row, start, strip, wait_for, wait_until

RUNNER_TOKEN = t.secret("runner_token")
N8N_CONTAINER = os.environ.get("N8N_CONTAINER", "n8n-local-n8n-1")


# ---------------------------------------------------------------- helpers

def start_with(settings, *runs):
    """Starts runs while ca_settings has these values, and puts the old values back once each run has read them."""
    old = {k: t.settings().get(k) for k in settings}
    t.set_settings(**settings)
    try:
        ids = [start(*r[:2], **(r[2] if len(r) > 2 else {})) for r in runs]
        end = time.time() + 60
        while not all(run_row(i) for i in ids):                # the row is written after the settings are read
            check(time.time() < end, "a run was accepted but never recorded")
            time.sleep(1)
    finally:
        t.set_settings(**old)
    return ids


def deliver(run_id, stage, attempt, status, **fields):
    """Posts a stage result to the waiting run, as the runner does."""
    request_id = f"{run_id}-{stage}-{attempt}"
    url = t.N8N + urllib.parse.urlsplit(t.runner_request(request_id)["resume_url"])._replace(scheme="", netloc="").geturl()
    body = {"contract_version": "1", "request_id": request_id, "run_id": run_id, "stage": stage, "status": status,
            "summary": f"Delivered by run_tests_extra.py ({status}).", "runner_version": "test",
            "finished_at": datetime.now(timezone.utc).isoformat(), **fields}
    end = time.time() + 30
    while True:
        code, text = http("POST", url, body, {"X-Runner-Token": RUNNER_TOKEN})
        if code < 300:
            return
        check(time.time() < end, f"{request_id}: the run did not take the result: {code} {text[:200]}")
        time.sleep(1)


def together(*jobs):
    """Runs the functions at the same time; raises the first failure after all have ended."""
    with cf.ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = [pool.submit(j) for j in jobs]
    errors = [str(f.exception()) for f in futures if f.exception()]
    if errors:
        raise Fail(" || ".join(errors))


def to_gate3(run):
    wait_for(run, "waiting: Gate 1")
    decide(run, "gate1", {"decision": "Approve", "comment": ""})
    wait_for(run, "waiting: Gate 3")


def to_gate4(run):
    to_gate3(run)
    decide(run, "gate3", {"outcome": "Merged", "comment": ""})
    wait_for(run, "waiting: Gate 4")


def post_run(**over):
    doc, _ = t.spec_doc()
    body = {"client": "pilot", "project": "Intake checks", "category": "enhancement", "mode": "sim-pass",
            "requested_by": "requester@code-automation.test", "documents": [doc]}
    body.update(over)
    code, text = http("POST", f"{t.N8N}/webhook/{t.P}/runs", body, {"X-CA-Token": t.CA_TOKEN}, timeout=120)
    try:
        return code, json.loads(text)
    except ValueError:
        return code, {"errors": [text[:300]]}


def doc_of(kind, name, size=None, raw=b"# Spec\n"):
    raw = raw if size is None else b"x" * size
    return {"kind": kind, "name": name, "media_type": "text/markdown", "content_base64": base64.b64encode(raw).decode()}


# ---------------------------------------------------------------- scenarios

def t_build_round_limit():
    """A fourth build round fails the run: the pull request is sent back three times."""
    run = start("sim-pass", "Build round limit")
    to_gate3(run)
    for i in range(3):
        wait_for(run, lambda r, i=i: r["status"] == "waiting: Gate 3" and r["rounds_build"] == i + 1, what=f"Gate 3 round {i + 1}")
        decide(run, "gate3", {"outcome": "Changes requested", "comment": f"Round {i + 1}: still wrong."})
    row = wait_for(run, "failed: build")
    check("needed more than 3 rounds" in row["summary"] and row["gate3"].count("changes requested") == 3, f"{row['summary']} / {row['gate3']}")
    check(t.mail_waiting(run, "stopped at the build stage", 60), "no failure email")


def t_gate4_off_no_limit():
    """gate4_enabled off: Merged goes straight to the retro. max_run_cost_usd 0: no cost limit."""
    run, = start_with({"gate4_enabled": False, "max_run_cost_usd": 0}, ("sim-pass", "Gate 4 off, no cost limit"))
    to_gate3(run)
    decide(run, "gate3", {"outcome": "Merged", "comment": ""})
    row = t.to_gate5_and_done(run)
    gates = [k[2] for k in kinds(run) if k[0] == "gate opened"]
    check(gates == ["gate1", "gate3", "gate5"], f"gates opened: {gates}")
    check(not row["gate4"] and not row["cost_limit_usd"], f"gate4 {row['gate4']!r}, limit {row['cost_limit_usd']}")


def t_expiries():
    """Every gate nobody answers: Questions, Gate 3, Gate 4 and Gate 5 close the run as expired; an unanswered Retry,
    Gate 2 or Cost limit gate ends it as failed, saying so."""
    short = {"gate_expiry_hours": 0.03}                           # 108 seconds per gate
    questions, retry, gate2, g3, g4, g5 = start_with(short, ("sim-questions", "Expiry: questions"), ("sim-review-retry", "Expiry: retry"),
                                              ("sim-gate2-fail", "Expiry: failed checks"),
                                              *[("sim-pass", f"Expiry: Gate {n}") for n in (3, 4, 5)])
    budget, = start_with({**short, "max_run_cost_usd": 3}, ("sim-pass", "Expiry: cost limit"))

    def ends(run, status, text, subject):
        row = wait_for(run, status, timeout=240)
        check(text in row["summary"] and row["finished_at"] and not row["gate_token"], f"{status}: {row['summary']}")
        check(t.mail_waiting(run, subject, 60), f"{status}: no email")
        check(any(k[0] == "gate expired" for k in kinds(run)), f"{status}: 'gate expired' not logged")

    def approve_then(run, status, text, subject):
        wait_for(run, "waiting: Gate 1")
        decide(run, "gate1", {"decision": "Approve", "comment": ""})
        ends(run, status, text, subject)

    def gate5():
        to_gate4(g5)
        decide(g5, "gate4", {"outcome": "Released", "defects": "0", "comment": ""})
        # the as-built spec does not wait for a decision about the lessons
        ends(g5, "expired: Gate 5", "No lesson was kept. The as-built spec was committed", "Nobody answered Gate 5")
        check(t.runner_request(f"{g5}-remember-1")["input"]["entries"] == [], "a lesson nobody kept was filed")
        text = strip(mail_html(t.mail_waiting(g5, "Nobody answered Gate 5")))
        check("The change itself is finished" in text and "Start a new run" not in text, f"the Gate 5 expiry email: {text[:600]}")

    def gate4():
        to_gate4(g4)
        ends(g4, "expired: Gate 4", "was not answered within", "Nobody answered Gate 4")

    together(lambda: ends(questions, "expired: Questions", "was not answered within", "Nobody answered"),
             lambda: approve_then(retry, "failed: review", "Nobody asked for a retry", "stopped at the review stage"),
             lambda: approve_then(gate2, "failed: Gate 2", "Nobody decided at Gate 2", "failed Gate 2"),
             lambda: approve_then(budget, "failed: cost limit", "Nobody raised the limit", "stopped at its cost limit"),
             lambda: approve_then(g3, "expired: Gate 3", "was not answered within", "Nobody answered Gate 3"), gate4, gate5)


def t_github_closed():
    """A pull request closed without merging ends the run, whichever way it is learned: the signed webhook, the
    10-minute check, Check GitHub now. Check GitHub now also brings a change request."""
    hook, missed, button = (start("sim-github", f"PR closed: {w}") for w in ("webhook", "missed", "button"))
    together(*[lambda r=r: to_gate3(r) for r in (hook, missed, button)])
    # an event for a run of another client is not trusted (that client's repository, as it is registered here)
    other = next(c["code_repo"] for c in t.rows("ca_clients") if c["client"] == "test-client")
    other = other.removeprefix("https://github.com/").removesuffix(".git")
    code, text = github("pull_request", pr_payload(hook, "closed", True, repo=other))
    check(code == 200 and "belongs to client pilot, not to test-client" in text, f"another client's repo: {code} {text[:200]}")
    code, text = github("pull_request_review", t.review_payload(hook, "commented", "Just a remark."))
    check("does not decide" in text, f"a comment review: {text[:200]}")
    check(run_row(hook)["status"] == "waiting: Gate 3", "an ignored event moved the run")
    code, text = github("pull_request", pr_payload(hook, "closed", False))
    check(code == 200 and "resumed" in text, f"closed event: {code} {text[:200]}")
    t.github_check({missed: "closed"})
    _, page = decide(button, "gate3", {"simulate": "changes_requested"})
    check("GitHub confirms: changes requested" in strip(page), strip(page)[:300])
    wait_for(button, lambda r: r["status"] == "waiting: Gate 3" and r["rounds_build"] == 2, what="Gate 3, build round 2")
    _, page = decide(button, "gate3", {"simulate": "closed"})
    check("GitHub confirms: closed" in strip(page) and "The run is closed" in strip(page), strip(page)[:300])
    for run in (hook, missed, button):
        row = wait_for(run, "closed: not merged")
        check("closed without merging" in row["gate3"], row["gate3"])
        check(t.mail_waiting(run, "closed at Gate 3", 60), "no closing email")


def t_merge_not_verified():
    """A merge nobody approved, or of a commit added after the checks, whichever way it is learned (the signed webhook,
    the 10-minute check, Check GitHub now): the run goes on, but the record, the log and the Gate 4 page say so and the
    admins get an email without any link to decide."""
    hook, missed, button = (start("sim-github", f"Merge not verified: {w}") for w in ("webhook", "missed", "button"))
    together(*[lambda r=r: to_gate3(r) for r in (hook, missed, button)])
    # a merge that cannot be checked at this moment (here: the runner refuses the question) decides nothing
    unknown = pr_payload(hook, "closed", True)
    unknown["pull_request"]["html_url"] = ""
    code, text = github("pull_request", unknown)
    check(code == 200 and "waiting" in text and "10-minute check decides" in text, f"unchecked merge: {code} {text[:300]}")
    check(run_row(hook)["status"] == "waiting: Gate 3", "a merge that could not be checked moved the run")
    check(any(k[0] == "github check failed" for k in t.kinds(hook)), f"not logged: {t.kinds(hook)}")
    code, text = github("pull_request", pr_payload(hook, "closed", True, sha="f" * 40))
    check(code == 200 and "resumed" in text, f"merged event: {code} {text[:200]}")
    t.github_check({missed: "merged_unverified"})
    _, page = decide(button, "gate3", {"simulate": "merged_unverified"})
    check("GitHub confirms: merged" in strip(page) and "The merge could not be verified" in strip(page), strip(page)[:400])

    def reported(run):
        row = wait_for(run, "waiting: Gate 4")
        for part in ("NOT VERIFIED", "is not the commit Gate 2 checked", "nobody approved it in a GitHub review"):
            check(part in row["gate3"], f"{part!r} is not in the record: {row['gate3']}")
        check(any(k[0] == "merge not verified" and k[3] == "needs attention" for k in t.kinds(run)), f"not logged: {t.kinds(run)}")
        page = strip(http("GET", t.decision_link(run, "gate4")[1])[1])
        check("The merge could not be verified" in page and "Nobody approved it" in page, f"Gate 4 page: {page[:500]}")
        check(t.mail_waiting(run, "The merged change needs your attention", 60), "the admins got no email")
        found = t.mails(run, "The merged change needs your attention")
        check(len(found) == 1, f"{len(found)} alerts instead of one")
        to = {a["Address"].lower() for a in found[0]["To"]}
        check(to == {a.lower() for a in t.admins()}, f"the alert went to {to}, not to the admins")
        body = t.mail_html(found[0])
        check("/decision" not in body and "webhook-waiting" not in body, "the alert has a link to decide")
        check("Do not release the change to production" in strip(body), strip(body)[:400])
        decide(run, "gate4", {"outcome": "UAT failed", "defects": "1", "comment": "The merged change was not reviewed."})
        wait_for(run, lambda r: r["status"] == "waiting: Gate 3" and r["rounds_build"] == 2, what="Gate 3, build round 2")
        decide(run, "gate3", {"simulate": "closed"})
        wait_for(run, "closed: not merged")

    together(*[lambda r=r: reported(r) for r in (hook, missed, button)])


def t_intake_checks():
    """Each intake rule on its own, and what is accepted: every kind of document, each file type, large files."""
    fs = doc_of("FS", "a.md")
    bad = {
        "unknown client": ({"client": "nobody"}, "Client must be one of"),
        "short project": ({"project": "ab"}, "3 to 200 characters"),
        "long project": ({"project": "x" * 201}, "3 to 200 characters"),
        "category": ({"category": "bug"}, "Category must be"),
        "priority": ({"priority": "urgent"}, "Priority must be"),
        "branch": ({"base_branch": "a..b"}, "Base branch is not a valid"),
        "mode": ({"mode": "sim-nothing"}, "Run mode is not one of"),
        "module, a digit first": ({"module_name": "2nd_limit"}, 'Module name "2nd_limit" cannot be used: it starts with a digit'),
        "module, a hyphen": ({"module_name": "tm-credit-limit"}, "use only the letters a to z, digits and underscores"),
        "module, another alphabet": ({"module_name": "tm_größe"}, "use only the letters a to z, digits and underscores"),
        "module, an underscore first": ({"module_name": "_limit"}, "start with a letter"),
        "module, one letter": ({"module_name": "x"}, "it is too short"),
        "module, too long": ({"module_name": "x" * 64}, "it has 64 characters; at most 63 are possible"),
        "module, a path": ({"module_name": "../x"}, "use only the letters a to z, digits and underscores"),
        "outside address": ({"requested_by": "someone@example.com"}, "Company email must end with"),
        "look-alike domain": ({"requested_by": f"someone@{t.TEST_DOMAIN}.example.com"}, "Company email must end with"),
        "two addresses": ({"requested_by": f"a@{t.TEST_DOMAIN}, b@example.com"}, "must be one email address"),
        "not an address": ({"requested_by": "Tan"}, "must be one email address"),
        "no documents": ({"documents": []}, "(FS) is required"),
        "documents not a list": ({"documents": "x"}, "(FS) is required"),
        "TS without FS": ({"documents": [doc_of("TS", "a.md")]}, "(FS) is required"),
        "same kind twice": ({"documents": [fs, doc_of("FS", "b.md")]}, "may be sent once"),
        "five documents": ({"documents": [fs] + [doc_of("TS", f"{i}.md") for i in range(4)]}, "At most 4 documents"),
        "unknown kind": ({"documents": [fs, doc_of("XX", "b.md")]}, "kind must be FS, TS, BRS or CFD"),
        "file type": ({"documents": [doc_of("FS", "a.exe")]}, "only .pdf, .docx, .md and .txt"),
        "file name": ({"documents": [doc_of("FS", "..\\a.md")]}, "file name is not allowed"),
        "empty file": ({"documents": [doc_of("FS", "a.md", raw=b"")]}, "the file is empty"),
        "over 10 MB": ({"documents": [doc_of("FS", "a.md", size=10_000_001)]}, "larger than 10 MB"),
    }
    wrong = []
    for name, (over, text) in bad.items():
        code, ans = post_run(**over)
        if code != 400 or not any(text in e for e in ans.get("errors", [])):
            wrong.append(f"{name}: {code} {str(ans)[:200]}")
    check(not wrong, "; ".join(wrong))
    code, _ = http("POST", f"{t.N8N}/webhook/{t.P}/runs", raw=b"{not json", headers={"X-CA-Token": t.CA_TOKEN})
    check(400 <= code < 500, f"a body that is not JSON answered {code}")
    # every kind and type at once, text that would break a page left as text
    name = 'Quotes "&" <script>alert(1)</script> check'
    docs = [doc_of("FS", "f.docx"), doc_of("TS", "t.pdf"), doc_of("BRS", "b.txt"), doc_of("CFD", "c.md")]
    code, ans = post_run(project=name, documents=docs, category="Report", priority="HIGH", module_name="  " + "X" * 63 + " ")
    check(code == 202, f"four documents: {code} {ans}")
    run = ans["run_id"]
    row = wait_for(run, "waiting: Gate 1")
    check(row["project"] == name and row["category"] == "report" and row["priority"] == "high" and row["module_asked"] == "x" * 63, f"record: {row}")
    msg, link = decision_link(run, "gate1")
    for where, page in (("page", http("GET", link)[1]), ("email", mail_html(msg))):
        check("<script>alert(1)" not in page and "&lt;script&gt;alert(1)" in page, f"the project name is not escaped on the Gate 1 {where}")
        check(all(d["name"] in page for d in docs), f"the Gate 1 {where} does not list every document")
    close(run)
    # the size limits that are promised: files just under 10 MB, as many as fit in one API request to this n8n
    # (N8N_PAYLOAD_SIZE_MAX, in MB; 16 unless set). The form has no such limit; the runner takes all 4.
    env = subprocess.run(["docker", "exec", N8N_CONTAINER, "printenv", "N8N_PAYLOAD_SIZE_MAX"], capture_output=True, text=True)
    fits = min(4, int((int(env.stdout.strip() or 16) * 1024 * 1024 - 100_000) // (9_900_000 * 4 / 3)))
    print(f"       intake_checks: API requests of up to {fits} x 9.9 MB fit in this n8n", flush=True)
    big = []
    for n in range(1, fits + 1):
        kinds_ = ("FS", "TS", "BRS", "CFD")[:n]
        code, ans = post_run(project=f"Large files: {n} x 9.9 MB", documents=[doc_of(k, f"{k}.txt", size=9_900_000) for k in kinds_])
        if code != 202:
            big.append(f"{n} file(s) of 9.9 MB refused: {code} {str(ans)[:200]}")
            continue
        try:
            wait_for(ans["run_id"], "waiting: Gate 1", timeout=120)
            close(ans["run_id"])
        except Fail as e:
            big.append(f"{n} file(s) of 9.9 MB: {e}")
    check(not big, "; ".join(big))


def t_double_click():
    """The same answer sent twice at the same moment decides once; a link without its parts shows the invalid page."""
    run = start("sim-pass", "Double click")
    wait_for(run, "waiting: Gate 1")
    _, link = decision_link(run, "gate1")
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(link).query))
    post = lambda: http("POST", link.split("?")[0], form={**q, "decision": "Approve", "comment": ""})
    with cf.ThreadPoolExecutor(2) as pool:
        codes = sorted(f.result()[0] for f in [pool.submit(post), pool.submit(post)])
    check(codes[0] == 200 and codes[1] in (409, 410), f"two answers at once: {codes}")
    wait_for(run, "waiting: Gate 3")
    decided = [k for k in kinds(run) if k[0] == "gate decided" and k[2] == "gate1"]
    builds = [k for k in kinds(run) if k[0] == "stage sent" and k[1] == "build"]
    check(len(decided) == 1 and len(builds) == 1, f"decided {len(decided)} times, built {len(builds)} times")
    for bad in ("", "?run=" + run, "?run=R-20000101-1&gate=gate1&token=" + "a" * 40):
        code, page = http("GET", link.split("?")[0] + bad)
        check(code == 410 and "Code automation" in page, f"link {bad!r}: {code}")
    close(run)


def t_contract_refused():
    """The runner refuses a request that breaks the contract (a client row edited by hand to 'Odoo 20'): the run fails
    with the reason, without a retry gate."""
    key = "ca-contract-check"
    pilot = t.rows("ca_clients", client="pilot")[0]
    row = {k: v for k, v in pilot.items() if k not in ("id", "createdAt", "updatedAt")}
    row.update(client=key, display_name="Contract check", code_repo=f"https://github.com/test-owner/{key}.git", version="20")
    t.delete_client(key)
    t.api("POST", f"/data-tables/{t.table_id('ca_clients')}/rows", {"data": [row], "returnType": "count"})
    try:
        run = start("sim-pass", "Contract refused", client=key)
        row = wait_for(run, "failed: analyse", timeout=120)
        check("HTTP 400" in row["summary"], row["summary"])
        check(not any(k[0] == "gate opened" for k in kinds(run)), "a refusal that cannot succeed was offered for retry")
        check(t.mail_waiting(run, "stopped at the analyse stage", 60), "no failure email")
    finally:
        t.delete_client(key)


def t_delivered():
    """Results the simulation cannot give, delivered to the waiting run while the runner is busy: retries used up; the
    retro asks a question; no lessons; the memory step fails for good; a build without checks; a build interrupted by an update of
    the runner, so that two versions worked on the run; and a result n8n
    cannot use, which crashes the run: CA – error alert closes it and emails the team."""
    no_lessons, asks, forget, no_checks, versions = (start("sim-pass", f"Delivered: {w}") for w in
                                                     ("no lessons", "retro asks", "memory fails", "no checks", "two versions"))
    together(lambda: to_gate4(no_lessons), lambda: to_gate4(asks), lambda: to_gate4(forget),
             lambda: wait_for(no_checks, "waiting: Gate 1"), lambda: wait_for(versions, "waiting: Gate 1"))
    decide(forget, "gate4", {"outcome": "Released", "defects": "0", "comment": ""})
    wait_for(forget, "waiting: Gate 5")
    busy = [start("sim-slow", f"Delivered: keeps the runner busy {i}") for i in (1, 2)]        # 2 x 135 seconds
    end = time.time() + 60
    while t.runner_job(f"{busy[0]}-analyse-1")["state"] != "running":
        check(time.time() < end, "the busy stage never started")
        time.sleep(1)
    lesson = lambda i: {"id": i, "level": "client", "sensitive": False, "statement": "A lesson.", "evidence": "Test."}

    def retries():
        run = start("sim-pass", "Delivered: retries used up")
        for attempt in (1, 2, 3):
            deliver(run, "analyse", attempt, "failed", error={"code": "timeout", "message": "The stage ran past its time limit.", "retryable": True})
            if attempt < 3:
                decide(run, "retry", {"decision": "Retry", "comment": ""})
        row = wait_for(run, "failed: analyse")
        check("already failed after 2 retries" in row["summary"] and row["rounds_analyse"] == 1, f"{row['summary']} rounds {row['rounds_analyse']}")

    def lessons_none():
        decide(no_lessons, "gate4", {"outcome": "Released", "defects": "0", "comment": ""})
        # an older retro result, without the module and its version: analyse named the module. The spec is filed without Gate 5
        deliver(no_lessons, "retro", 1, "done", memory_candidates=[], details={"release_notes": "- x", "ts_asbuilt": "# x"})
        wait_for(no_lessons, "remembering")
        sent = t.runner_request(f"{no_lessons}-remember-1")["input"]
        check(sent["entries"] == [] and sent["as_built"]["text"] == "# x" and sent["as_built"]["module"].startswith("x_")
              and sent["as_built"]["module_version"] == "" and sent["as_built"]["release_notes"] == "- x" and "deployment" not in sent["as_built"], f"remember got {sent}")
        deliver(no_lessons, "remember", 1, "done", summary="The as-built spec was committed to a/b (abc1234).", commit="abc1234",
                details={"entries": 0, "spec": "projects/x/specs/y.md"})
        row = wait_for(no_lessons, "done")
        check(row["summary"] == "No lessons were proposed. The as-built spec was committed to a/b (abc1234)." and not row["gate5"], row["summary"])
        mail = t.mail_waiting(no_lessons, "The run is complete", 60)
        check("projects/x/specs/y.md in the client's memory" in strip(mail_html(mail)) and "what to do at deployment" not in strip(mail_html(mail)), "the closing email")
        report = strip(t.attachment_text(mail, f"{no_lessons} run report.html"))
        check("Deployment and release notes Release notes x" in report and "What to do in production" not in report, f"the report of an older retro result: {report[:1500]}")

    def retro_asks():
        decide(asks, "gate4", {"outcome": "Released", "defects": "0", "comment": ""})
        deliver(asks, "retro", 1, "needs_input", questions=["Was the change agreed in writing?"])
        wait_for(asks, "waiting: Questions")
        decide(asks, "questions", {"answers": "1. Yes, by email."})
        check(t.runner_request(f"{asks}-retro-2")["input"]["answers"] == "1. Yes, by email.", "the retro did not get the answer")
        deliver(asks, "retro", 2, "done", memory_candidates=[lesson("M1")], details={})
        wait_for(asks, "waiting: Gate 5")
        msg, link = t.decision_link(asks, "gate5")
        check("saved there too" not in mail_html(msg) + http("GET", link)[1], "Gate 5 speaks of a spec the retro did not write")
        decide(asks, "gate5", {"M1__decision": "Reject", "M1__level": "client", "M1__statement": "x"})
        row = wait_for(asks, "done")                              # nothing to file: no memory step, as before
        check(row["summary"] == "Every proposed lesson was rejected at Gate 5." and not any(k[1] == "remember" for k in kinds(asks)), row["summary"])
        check("As-built specification the retro wrote none" in strip(mail_html(t.mail_waiting(asks, "The run is complete", 60))), "the closing email")

    def memory_fails():
        decide(forget, "gate5", {"M1__decision": "Keep", "M1__level": "client", "M1__statement": "x",
                                 "M2__decision": "Reject", "M2__level": "client", "M2__statement": "y"})
        # a push that lost against others: the person can retry, and the retry sends the same lessons and spec
        deliver(forget, "remember", 1, "failed", error={"code": "stage_error", "message": "It kept changing.", "retryable": True})
        decide(forget, "retry", {"decision": "Retry", "comment": ""})
        first, again = (t.runner_request(f"{forget}-remember-{i}")["input"] for i in (1, 2))
        check([e["id"] for e in again["entries"]] == ["M1"] and again["as_built"] == first["as_built"] and first["as_built"]["text"], f"the retry sent {again}")
        deliver(forget, "remember", 2, "failed", error={"code": "stage_error", "message": "The memory repo is archived.", "retryable": False})
        row = wait_for(forget, "failed: remember")
        check("The memory repo is archived." in row["summary"], row["summary"])
        mail = t.mail_waiting(forget, "stopped at the remember stage", 60)
        check("nothing is lost" in strip(mail_html(mail)) and "Do not start the run again" in strip(mail_html(mail)), "the email does not say what to do")
        report = strip(t.attachment_text(mail, f"{forget} run report.html"))
        check("only in the run report: not saved to the client's memory" in report and "Lessons (Gate 5)" in report and "As-built technical specification" in report,
              f"the report lacks what was not saved: {report[:900]}")

    def without_checks():
        decide(no_checks, "gate1", {"decision": "Approve", "comment": ""})
        deliver(no_checks, "build", 1, "done", branch=f"run/{no_checks}", commit="abc1234")
        row = wait_for(no_checks, "failed: Gate 2")
        check("reported no Gate 2 checks" in row["summary"], row["summary"])
        check(row["build_checks"] is None and row["build_checks_each"] == "not recorded", f"a missing count: {row['build_checks']} / {row['build_checks_each']}")

    def two_versions():
        decide(versions, "gate1", {"decision": "Approve", "comment": ""})
        deliver(versions, "build", 1, "failed", runner_version="v1.0.0 (0123456789ab)", details={"agent_checks": 3},
                error={"code": "interrupted", "message": "The runner was stopped or restarted.", "retryable": True})
        decide(versions, "retry", {"decision": "Retry", "comment": ""})
        passed = {"tests": {"ok": True, "summary": "2 of 2 passed"}}
        deliver(versions, "build", 2, "done", runner_version="v1.1.0 (ba9876543210)", details={"agent_checks": 1}, checks=passed, branch=f"run/{versions}",
                commit="abc1234")
        deliver(versions, "review", 1, "done", runner_version="v1.1.0 (ba9876543210)", checks=passed, commit="abc1234",
                pull_request={"url": "https://github.com/test-owner/x/pull/1", "number": 1})
        wait_for(versions, "waiting: Gate 3")
        decide(versions, "gate3", {"outcome": "Closed without merging", "comment": "Enough."})
        row = wait_for(versions, "closed: not merged")
        check(row["runner_versions"] == f"{t.runner_version()}: analyse · v1.0.0 (0123456789ab): build · v1.1.0 (ba9876543210): build, review", row["runner_versions"])
        check((row["build_checks"], row["build_checks_each"]) == (4, "3 · 1"), f"checks: {row['build_checks']} / {row['build_checks_each']}")
        report = strip(t.attachment_text(t.mail_waiting(versions, "closed at Gate 3"), f"{versions} run report.html"))
        check("v1.0.0 (0123456789ab): build · v1.1.0 (ba9876543210): build, review" in report and "4 in 2 builds (3 · 1)" in report, report[:900])

    def crash():
        run = start("sim-pass", "Delivered: unusable result")
        deliver(run, "analyse", 1, "needs_input", questions="not a list")
        row = wait_for(run, "failed: workflow error")
        check("Compose the gate" in row["summary"] and row["finished_at"] and not row["pending_gate"], row["summary"])
        # the error workflow, an execution of its own, logs it after it has closed the run
        wait_until(lambda: any(k[0] == "run finished" and k[3] == "failed: workflow error" for k in kinds(run)), "the crash is not logged")
        q = urllib.parse.urlencode({"query": f'subject:"Workflow failed" subject:"{run}"', "limit": 10})
        found = json.loads(http("GET", f"{t.MAILPIT}/api/v1/search?{q}")[1]).get("messages", [])
        check(found, "no alert email")
        check("was closed as failed" in strip(mail_html(found[0])), "the alert does not name the run")
        check(t.to_of(found[0]) == sorted(t.admins()) and "Open the execution" in mail_html(found[0]), "the alert is not the admins' own")
        wait_until(lambda: mails(run, "The run stopped with an error"), "the submitter was not told about the crash")
        told = mails(run, "The run stopped with an error")
        check(len(told) == 1 and t.to_of(told[0]) == [f"requester@{t.TEST_DOMAIN}"] and "Start a new run once they have fixed it" in strip(mail_html(told[0])),
              "the submitter's crash email")

    try:
        together(retries, lessons_none, retro_asks, memory_fails, without_checks, two_versions, crash)
        late = [j for j in busy if t.runner_job(f"{j}-analyse-1")["state"] not in ("queued", "running")]
        check(len(late) < 2, "the runner was free before the results were delivered: run this scenario again")
    finally:
        for run in busy:
            wait_for(run, "waiting: Retry", timeout=400)
            decide(run, "retry", {"decision": "Stop"})
            wait_for(run, "failed: analyse")


def no_action(msg, what, run=""):
    """An admin copy says so, holds the content and has nothing to click: no link, no token."""
    page = mail_html(msg)
    token = (run_row(run) or {}).get("gate_token") if run else ""
    check("Copy for the admins." in page and "No action is needed" in page, f"{what}: the copy does not say it is one")
    check("<a " not in page and "href" not in page and "/decision?" not in page, f"{what}: the admin copy has a link")
    check(not token or token not in page, f"{what}: the admin copy holds the decision token")


def t_recipients():
    """Who gets which email: the submitter decides everything; the admins get copies without links of start, end, Cost
    limit, Retry and reminders, and nothing of the other gates; an API run without an email goes to the first admin."""
    admins, me = t.admins(), f"someone.else@{t.TEST_DOMAIN}"

    def one(run, contains, copy):
        """Exactly one email to the submitter, and one copy to all admins or none."""
        wait_until(lambda: mails(run, contains), f"{run}: no email '{contains}'")
        mine = mails(run, contains)
        check(len(mine) == 1 and t.to_of(mine[0]) == [me], f"{contains}: sent to {[t.to_of(m) for m in mine]}, not to the submitter")
        if copy:
            wait_until(lambda: mails(run, contains, copies=True), f"{run}: no admin copy of '{contains}'")
        copies = mails(run, contains, copies=True)
        check(len(copies) == (1 if copy else 0), f"{contains}: {len(copies)} admin copies")
        if copy:
            check(t.to_of(copies[0]) == sorted(admins), f"{contains}: copy to {t.to_of(copies[0])}")
            no_action(copies[0], contains, run)

    def whole():
        run = start("sim-questions", "Recipients: whole run", requested_by=me.upper())
        check(t.new_row(run)["requested_by"] == me, "the submitter's address is not stored in lowercase")
        wait_for(run, "waiting: Questions")
        one(run, "Your run has started", True)
        one(run, "The agent needs your answers", False)
        decide(run, "questions", {"answers": "1. Yes"})
        for gate, name, fields in (("gate1", "Gate 1", {"decision": "Approve", "comment": ""}), ("gate3", "Gate 3", {"outcome": "Merged", "comment": ""}),
                                   ("gate4", "Gate 4", {"outcome": "Released", "defects": "0", "comment": ""})):
            wait_for(run, f"waiting: {name}")
            one(run, f"{name} ·", False)
            decide(run, gate, fields)
        wait_for(run, "waiting: Gate 5")
        one(run, "Gate 5 ·", False)
        t.to_gate5_and_done(run)
        one(run, "The run is complete", True)
        check(t.attachments(mails(run, "The run is complete", copies=True)[0]), "the admin copy of the end email has no run report")
        row = run_row(run)
        check(row["approver"] == me and row["curator"] == me, f"record: {row['approver']} {row['curator']}")
        check(all(e["actor"] == me for e in t.events(run) if e["kind"] == "gate decided" and e["gate"] != "gate2"), "a decision is not recorded under the submitter")

    def retry():
        run = start("sim-review-retry", "Recipients: retry", requested_by=me)
        wait_for(run, "waiting: Gate 1")
        decide(run, "gate1", {"decision": "Approve", "comment": ""})
        wait_for(run, "waiting: Retry")
        one(run, "Retry ·", True)
        decide(run, "retry", {"decision": "Stop", "comment": ""})
        wait_for(run, lambda r: r["status"].startswith("failed"), what="failed")
        one(run, "The run stopped at", True)

    def no_submitter():
        code, ans = post_run(project="Recipients: no submitter", requested_by="")
        check(code == 202, f"an API run without an email: {code} {ans}")
        run = ans["run_id"]
        wait_for(run, "waiting: Gate 1")
        msg, _ = decision_link(run, "gate1")
        check(t.to_of(msg) == admins[:1], f"no submitter: Gate 1 went to {t.to_of(msg)}")
        check(t.to_of(mails(run, "Your run has started")[0]) == admins[:1], "no submitter: the start email")
        check(len(mails(run, "Your run has started", copies=True)) == (1 if admins[1:] else 0), "no submitter: the first admin got two emails")
        close(run)

    def admin_submits():
        run = start("sim-pass", "Recipients: an admin submits", requested_by=admins[0])
        wait_for(run, "waiting: Gate 1")
        check(len(mails(run, "Your run has started")) == 1 and len(mails(run, "Your run has started", copies=True)) == (1 if admins[1:] else 0),
              "an admin who submits got the start email twice")
        close(run)

    together(whole, retry, no_submitter, admin_submits)


def t_queue():
    """A stage waiting in the runner's queue is not 'no result': its time limit (1 minute for sim-slow) counts from its
    start, it is sent once, and after its own full minute without a result the retry gate opens as usual."""
    first = start("sim-slow", "Queue: keeps the runner busy")      # 135 seconds
    end = time.time() + 60
    while t.runner_job(f"{first}-analyse-1")["state"] != "running":
        check(time.time() < end, "the first stage never started")
        time.sleep(1)
    second = start("sim-slow", "Queue: waits its turn")
    check(t.runner_job(f"{second}-analyse-1")["state"] == "queued", "the second stage did not queue")
    end = time.time() + 180
    while t.runner_job(f"{second}-analyse-1")["state"] == "queued":
        check(time.time() < end, "the second stage never left the queue")
        check(run_row(second)["pending_gate"] in ("", None), f"while queued: {run_row(second)['status']}")
        time.sleep(3)
    began = datetime.fromisoformat(t.runner_job(f"{second}-analyse-1")["started_at"])
    wait_for(second, "waiting: Retry", timeout=180)
    result = [e for e in t.events(second) if e["kind"] == "stage result"][-1]
    waited = (datetime.fromisoformat(result["at"].replace("Z", "+00:00")) - began).total_seconds()
    check(waited >= 59, f"'no result' only {waited:.0f} s after the stage started")
    check(sum(k[0] == "stage sent" for k in kinds(second)) == 1, "the queued stage was sent again")
    wait_for(first, "waiting: Retry", timeout=60)
    for run in (first, second):
        decide(run, "retry", {"decision": "Stop"})
        wait_for(run, "failed: analyse")


def t_early_timer():
    """n8n leaves the timer of a wait running when the answer comes just before the wait's limit, and that timer wakes the
    run's next wait. The next wait must go on: a gate stays open and takes its decision, a stage gets its result."""
    LIMIT = 60                                                     # the analyse wait of a sim-slow run, in seconds
    held, passed = [], []

    def one(delay, approve_at_once):
        time.sleep(delay)
        run = start("sim-slow", f"Early timer: {'stage' if approve_at_once else 'gate'} {delay}")
        t.runner_request(f"{run}-analyse-1")
        t0 = time.time()
        # n8n sets its timers once a minute, up to 70 s ahead. A decision takes about 15 s from here and must not come in the
        # moment the timer wakes the run: n8n would refuse it (the page then asks to open the link again).
        time.sleep(LIMIT - (29 if approve_at_once else 20))
        deliver(run, "analyse", 1, "done", details={"module": "x_early", "ts_draft": "# Early", "acceptance_criteria": ["AC-1 x"]})
        wait_for(run, "waiting: Gate 1", timeout=30)
        if approve_at_once:
            decide(run, "gate1", {"decision": "Approve", "comment": ""})
        time.sleep(max(0, t0 + LIMIT + 15 - time.time()))          # past the first wait's limit
        row = run_row(run)
        if approve_at_once:
            check(row["pending_gate"] in ("", None, "gate3"), f"the build's wait was ended early: {row['status']} {row['summary']}")
        else:
            check(row["status"] == "waiting: Gate 1", f"the gate closed by itself: {row['status']} {row['summary']}")
            decide(run, "gate1", {"decision": "Approve", "comment": ""})
        wait_for(run, "waiting: Gate 3", timeout=800)              # the build waits for the runner, busy with the slow stages
        check(run_row(run)["rounds_build"] == 1, "the build was sent twice")
        check(not any(k[0] == "gate expired" for k in kinds(run)), "an expiry was logged")
        node = "Stage result" if approve_at_once else "Decision received"
        execution = t.api("GET", f"/executions/{run.split('-')[-1]}?includeData=true")
        runs = execution["data"]["resultData"]["runData"].get(node, [])
        woken = [r for r in runs if (r["data"]["main"][0] or [{"json": {}}])[0]["json"].get("keep_waiting")
                 and not (approve_at_once and r["startTime"] / 1000 > t0 + LIMIT + 15)]
        (passed if approve_at_once else held).append(len(woken))
        close(run)

    # started half a minute apart, so that n8n has set the timer of at least one run of each kind when its answer comes
    together(*[lambda d=d, a=a: one(d, a) for d, a in ((0, False), (30, False), (8, True), (38, True))])
    check(sum(held) and sum(passed), f"n8n woke no run early (gates {held}, stages {passed}), so nothing was tested")


def docker(*args):
    r = subprocess.run(["docker", *args], capture_output=True, text=True)
    check(r.returncode == 0, f"docker {args[0]}: {r.stderr.strip()[:200]}")
    return r.stdout.strip()


def set_run(run_id, **values):
    t.api("PATCH", f"/data-tables/{t.table_id('ca_runs')}/rows/update", {
        "filter": {"type": "and", "filters": [{"columnName": "run_id", "condition": "eq", "value": run_id}]}, "data": values})


def later(minutes):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


def t_stop_retry():
    """n8n's Retry goes on with a stopped run in a new execution: it stays open. When that one is stopped too, it closes."""
    run = start("sim-pass", "Stopped, then Retry")
    wait_for(run, "waiting: Gate 1")
    first = run_row(run)["execution_id"]
    t.stop_in_n8n(run)
    t.api("POST", f"/executions/{first}/retry", {})
    again = lambda: [e["id"] for e in t.api("GET", "/executions", query={"workflowId": t.CODE_RUN_WF, "status": "waiting", "limit": 250})["data"]
                     if str(e.get("retryOf") or "") == str(first)]
    wait_until(again, "n8n's Retry did not wait at the gate again")
    code, body = t.close_run(run)
    check(code == 409 and body["state"] == "open" and "Retry" in body["message"], f"{code} {body}")
    t.look_for_stops()
    time.sleep(10)
    check(run_row(run)["status"] == "waiting: Gate 1" and not mails(run, "stopped in n8n"), "a run started again with Retry was closed")
    for e in again():
        t.api("POST", f"/executions/{e}/stop")
    set_run(run, runner_versions=None, build_checks=None, build_checks_each=None)        # a record from before these were kept
    t.look_for_stops()
    _, report = t.one_closing(run)
    check("Runner version not recorded" in report and "Checks run by the agent no build" in report, report[:900])


def t_stop_older_record():
    """A run from before the version and the checks were recorded is stopped: its record and report say so, for each stage it had."""
    run = start("sim-pass", "Stopped, older record")
    to_gate3(run)
    set_run(run, runner_versions=None, build_checks=None, build_checks_each=None)
    t.stop_in_n8n(run)
    t.look_for_stops()
    _, report = t.one_closing(run)
    row = run_row(run)
    check((row["runner_versions"], row["build_checks"], row["build_checks_each"]) == ("not recorded: analyse, build, review", None, "not recorded"), f"{row}")
    check("Runner version not recorded" in report and "Checks run by the agent not recorded" in report, report[:900])


def t_stop_just_ended():
    """The stage ended after n8n stopped the run: nobody took its result, so its cost is added from the runner. The check of every
    5 minutes also runs by itself: when it comes first, it closes the run and takes the stage out of the queue, as it should; then
    another run is made."""
    for _ in range(3):
        front = start("sim-slow", "In front")                 # keeps the runner busy until the run behind it is stopped in n8n
        wait_until(lambda: t.runner_job(f"{front}-analyse-1")["state"] == "running", "the stage in front never started",
                   timeout=360)                                # an earlier scenario may have left slow stages in the queue
        run = start("sim-pass", "Stopped as the stage ended")
        check(t.runner_job(f"{run}-analyse-1")["state"] == "queued", "the stage did not wait")
        t.stop_in_n8n(run)
        t.stop_in_n8n(front)
        check(t.close_run(front)[1]["state"] == "closed", "the run in front was not closed")
        wait_until(lambda: t.runner_job(f"{run}-analyse-1")["state"] in ("undeliverable", "stopped"), "n8n took the result of a stopped run")
        if t.runner_job(f"{run}-analyse-1")["state"] == "undeliverable":
            break
        for r in (run, front):
            wait_for(r, "stopped", timeout=60)
    else:
        raise Fail("a check closed the run three times before its stage had ended")
    check(run_row(run)["cost_usd"] == 0, "the cost was there already")
    t.look_for_stops()
    text, report = t.one_closing(run)
    check("analyse stage had just ended (done)" in text and "USD 0.84" in text and "at least" not in text, text[:900])
    row = run_row(run)
    check(row["cost_usd"] == 0.84 and row["cost_by_stage"] == "analyse 0.84" and "USD 0.84" in report, f"{row['cost_usd']} {row['cost_by_stage']}")
    check(row["runner_versions"] == f"{t.runner_version()}: analyse" and row["build_checks"] is None and "Checks run by the agent no build" in report,
          f"{row['runner_versions']} / {row['build_checks']}")
    t.one_closing(front)


def t_stop_silent_runner():
    """Stopped while n8n is talking to a runner that does not answer. It is no workflow error, so no alert goes out. The run
    closes once the runner has ended its stage, or after an hour without an answer, saying so."""
    alerts = lambda: [m for m in json.loads(http("GET", f"{t.MAILPIT}/api/v1/search?" + urllib.parse.urlencode(
        {"query": 'subject:"Workflow failed"', "limit": 200}))[1])["messages"]]
    before = len(alerts())
    waits = start("sim-pass", "Silent runner for an hour")
    wait_for(waits, "waiting: Gate 1")
    _, link = decision_link(waits, "gate1")
    docker("pause", t.RUNNER_CONTAINER)
    try:
        run = start("sim-slow", "Stopped while sending")
        wait_until(lambda: run_row(run) and t.api("GET", f"/executions/{run_row(run)['execution_id']}")["status"] == "running", "not sending")
        time.sleep(3)
        t.stop_in_n8n(run)
        t.stop_in_n8n(waits)
        code, body = t.close_run(waits)
        check(code == 202 and body["state"] == "stopping", f"{code} {body}")
        row = run_row(waits)
        check(not row["finished_at"] and not mails(waits, "stopped in n8n"), "closed before the runner confirmed it")
        code, page = http("GET", link, timeout=120)
        check(code == 410 and "no longer waiting" in page, f"the link meanwhile: {code} {strip(page)[:200]}")
        code, body = t.close_run(waits, as_of=later(61))
        check(code == 200 and body["state"] == "closed", f"after an hour: {code} {body}")
        text, _ = t.one_closing(waits)
        check("did not answer for an hour" in text and "admin should look at the runner" in text and "may still cost" not in text, text[:900])
    finally:
        docker("unpause", t.RUNNER_CONTAINER)
    time.sleep(5)                                              # the request n8n was sending may still arrive at the runner
    t.look_for_stops()
    t.one_closing(run)
    wait_until(lambda: not any(j["state"] in ("queued", "running") for j in jobs_of(run)), "the runner still works for a stopped run")
    new = [m["Subject"] for m in alerts()[:len(alerts()) - before] if run in m["Subject"] or waits in m["Subject"]]
    check(not new, f"a stopped run was reported as a workflow error: {new}")
    check(sum(k[0] == "run finished" for k in kinds(run)) == 1, f"closed twice: {kinds(run)}")


def jobs_of(run_id):
    out = docker("exec", t.RUNNER_CONTAINER, "sh", "-c", f"cat /work/jobs/{run_id}-*.json 2>/dev/null | python3 -c \"import json,sys; d=json.JSONDecoder(); s=sys.stdin.read(); r=[]; i=0\nwhile i<len(s):\n o,i=d.raw_decode(s,i); r.append({{'state':o['state']}})\nprint(json.dumps(r))\"")
    return json.loads(out)


def t_stop_mail_fails():
    """The mail server is away: the run is closed, and the next check sends the email, once. A check that died while sending is
    taken over after 15 minutes, not before."""
    run, died = start("sim-pass", "Mail server away"), start("sim-pass", "Check died while sending")
    for r in (run, died):
        wait_for(r, "waiting: Gate 1")
        decision_link(r, "gate1")
    network = "code-runner"
    # first away, then stopped: n8n's own check of every 5 minutes can also be the one that closes the run
    docker("network", "disconnect", network, "code-automation-mailpit-1")
    try:
        t.stop_in_n8n(run)
        check(t.close_run(run)[1]["state"] == "closed", "not closed")
        wait_until(lambda: json.loads(run_row(run)["closing"] or "{}").get("tried"), "the failed email was not noted", timeout=150)
        check(run_row(run)["status"] == "stopped" and not mails(run, "stopped in n8n"), "the mail server was not away")
    finally:
        docker("network", "connect", "--alias", "mailpit", network, "code-automation-mailpit-1")
    t.look_for_stops()
    t.one_closing(run)
    t.stop_in_n8n(died)
    check(t.close_run(died)[1]["state"] == "closed", "not closed")
    t.one_closing(died)
    state = {"state": "sending", "kind": "stopped", "where": "while it waited at Gate 1", "was": "waiting: Gate 1", "notes": [], "at": later(0),
             "cost_open": True}                                 # as when Claude was cut off: what that call cost is not known
    set_run(died, closing=json.dumps(state))
    check("being sent" in t.close_run(died)[1]["message"], "a check took over an email that is being sent")
    time.sleep(8)
    check(len(mails(died, "stopped in n8n")) == 1, "sent although another check was sending")
    set_run(died, closing=json.dumps({**state, "at": later(-20)}))
    t.look_for_stops()
    wait_until(lambda: len(mails(died, "stopped in n8n")) == 2 and not run_row(died)["closing"], "nobody took over")
    text = strip(mail_html(mails(died, "stopped in n8n")[-1]))
    check(text.count("at least USD 0.84") == 2 and "what the stopped stage still cost is not included" in text, f"an unknown cost: {text[:1200]}")


def t_stop_daily_email():
    """Once a day one email for all runs n8n lost, however many; when n8n refuses the API key it says that instead."""
    found = lambda: [m for m in json.loads(http("GET", f"{t.MAILPIT}/api/v1/search?" + urllib.parse.urlencode(
        {"query": 'subject:"[Open runs]"', "limit": 200}))[1])["messages"]]

    def summary():
        seen = {m["ID"] for m in found()}
        t.look_for_stops(summary=True)
        end = time.time() + 40
        while time.time() < end and not [m for m in found() if m["ID"] not in seen]:
            time.sleep(2)
        time.sleep(4)
        new = [m for m in found() if m["ID"] not in seen]
        check(len(new) == 1 and t.to_of(new[0]) == sorted(t.admins()), f"{len(new)} emails")
        return mail_html(new[0])

    one, two = t.lost_run("Lost: one"), t.lost_run("Lost: two")
    print("       stop_daily_email: waits 5 minutes (a run that just changed is not listed yet)", flush=True)
    time.sleep(310)
    seen = len(found())
    t.look_for_stops()                                         # every 5 minutes: no email
    time.sleep(10)
    check(len(found()) == seen, "the check of every 5 minutes sent the daily email")
    body = summary()
    text = strip(body)
    form = {"split": "ca-close-run", "single": "ca-all-close-run"}[t.LAYOUT]
    for r in (one, two):
        check(r in text and f"/form/{form}?run_id={r}" in body, f"{r} is not in the email with its form: {text[:600]}")
    check("deleted" in text and "Close a lost run" in text, text[:600])
    # the form itself is for people signed in to n8n
    code, page = http("GET", f"{t.N8N}/form/{form}?run_id={one}")
    check(one not in page or "signin" in page.lower() or code in (401, 403), f"the form is open to anyone: {code}")
    try:
        set_api_key("wrong-key")
        text = strip(summary())
        check("n8n refuses the API key (HTTP 401)" in text and one not in text and two not in text and "What to do" in text, text[:700])
        code, body = t.close_run(one, closed_by="admin@code-automation.test")
        check(code == 503 and body["state"] == "unknown" and "refuses the API key" in body["message"], f"{code} {body}")
        check(run_row(one)["status"] == "waiting: Gate 1", "a run was closed although n8n could not be asked")
        # gate links and reminders work as before while n8n cannot be asked
        ok = start("sim-pass", "Gate while the key is refused")
        wait_for(ok, "waiting: Gate 1")
        close(ok)
    finally:
        set_api_key(t.API_KEY)
    for r in (one, two):
        check(t.close_run(r, closed_by="admin@code-automation.test")[1]["state"] == "closed", "not closed")
        t.one_closing(r, "The run was closed: n8n lost it", "closed by an admin")


def set_api_key(value):
    """The key in n8n's credential "n8n API" (deploy.py writes it from secrets/n8n_api_key)."""
    t.api("PATCH", "/credentials/caN8nApiKey00001", {"data": {"name": "X-N8N-API-KEY", "value": value}})


SCENARIOS = {f.__name__[2:]: f for f in [t_recipients, t_queue, t_early_timer, t_build_round_limit, t_github_closed, t_merge_not_verified,
                                         t_intake_checks, t_double_click,
                                         t_gate4_off_no_limit, t_expiries, t_contract_refused, t_delivered,
                                         t_stop_retry, t_stop_older_record, t_stop_just_ended, t_stop_silent_runner, t_stop_mail_fails, t_stop_daily_email]}
ALONE = {"queue", "early_timer", "gate4_off_no_limit", "expiries", "contract_refused", "delivered", "stop_just_ended", "stop_silent_runner", "stop_mail_fails",
         "stop_daily_email"}   # change settings or clients, or fill the runner


def main():
    names = sys.argv[1:] or list(SCENARIOS)
    unknown = [n for n in names if n not in SCENARIOS]
    if unknown:
        raise SystemExit(f"unknown scenario(s): {', '.join(unknown)}; known: {', '.join(SCENARIOS)}")
    t.SCENARIOS = SCENARIOS
    t.runner_free()
    print(f"Running {len(names)} extra scenario(s) against {t.N8N} ({t.LAYOUT} layout: /webhook/{t.P}/...)")
    before = t.test_settings()                                     # as run_tests.py
    try:
        with cf.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(t.run_one, [n for n in names if n not in ALONE]))
        results += [t.run_one(n) for n in names if n in ALONE]
    finally:
        t.set_settings(**before)
    failed = [n for n, (s, _) in results if s != "PASS"]
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed" + (f": {', '.join(failed)}" if failed else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
