"""
The secret scan: nothing that looks like a password, token or key goes to GitHub.

A secret that was pushed once stays in the history of every clone, so it has to be stopped before the push, not found
after it. The scan therefore runs twice on code, and once on every text:

  - as the Gate 2 check "secrets" (adapters/odoo/check.py): the agent sees it while it builds and can repair it
  - by the runner, on exactly the files of the commit it is about to push (stages.py, commit_and_push). This one decides:
    with a finding, or when the scan cannot run, nothing is pushed
  - on the pull request's title and text and on the lessons for the memory repository: a secret in them is replaced
    by REMOVED (they quote documents people wrote, so the text stays useful without it)

Scanner: Betterleaks, the successor of gitleaks by the same author, pinned in runner/Dockerfile. It runs with our rules
only (runner/secret-scan.toml: its own rules plus Odoo's), so a settings file, an ignore file or a "gitleaks:allow"
comment in the client's repository changes nothing. It has no network here and never tries whether a credential works.

What stops a push:
  - a credential of a known kind (GitHub, cloud, payment, private key ...), anywhere
  - a password, key or token of no known kind that looks real, except in tests and demo data, where Odoo's own way of
    writing tests needs made-up ones (authenticate('demo', 'demo')). Those are only mentioned, for the code reviewer
  - any of the runner's own secrets, compared exactly
A value that is already in the base branch's version of the changed files is on GitHub already: it is mentioned, and
does not stop this run.

A finding is reported by file, line and rule. The value itself never appears in a result, a log or a message.
"""
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections import Counter

SCANNER = os.environ.get("SECRET_SCANNER", "/usr/local/bin/betterleaks")
RULES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "secret-scan.toml")
TIMEOUT = 300
FOUND = 9                                   # our exit code for "something was found", so an error is never taken for it
REMOVED = "[removed by the secret scan]"
SHOWN = 6                                   # findings named in a message; the rest are counted
MIN_KNOWN = 8                               # shorter secret files (an app's number, a flag) are not compared
# Rules that recognise a name ("password = ...") and not a kind of credential
BY_NAME = re.compile(r"^(generic|odoo|curl-auth)-")
TEST_FILE = re.compile(r"(^|/)(tests?|demo)/|(^|[/_])demo[_.][^/]*$")
# Not a value but code or a name: an expression, a placeholder, an XML id (module.record), a dotted name, a field_name
CODE = re.compile(r"[(){}\[\]$%<>]|^[A-Za-z_]\w*(\.[A-Za-z_]\w*)+$|^[a-z][a-z0-9]*(_[a-z][a-z0-9]*)+$")


class ScanFailed(Exception):
    """The scan could not run, so nothing is known about the content: treat it as not clean."""


class SecretFound(Exception):
    """Content that must not leave the runner. str() names files, lines and rules, never a value."""


def entropy(text):
    return -sum(n / len(text) * math.log2(n / len(text)) for n in Counter(text).values()) if text else 0.0


def looks_real(value):
    """A value somebody would use as a password or key, and not a word, a name or a piece of code."""
    if len(value) < 8 or re.search(r"\s", value) or CODE.search(value):
        return False
    kinds = [any(c.islower() for c in value), any(c.isupper() for c in value), any(c.isdigit() for c in value),
             any(not c.isalnum() and c not in "_-./:" for c in value)]
    return (sum(kinds) >= 3 or (len(value) >= 16 and kinds[2] and sum(kinds) >= 2 and entropy(value) >= 3)
            or (len(value) >= 20 and entropy(value) >= 4))


def run_scanner(files):
    """The scanner's findings in {path: bytes}: [{"path", "line", "end", "rule", "value"}]. The values stay in memory."""
    folder = tempfile.mkdtemp(prefix="secret-scan-")
    try:
        tree, answer = os.path.join(folder, "tree"), os.path.join(folder, "found.json")
        os.makedirs(tree)
        for path, content in files.items():
            full = os.path.normpath(os.path.join(tree, path))
            if not full.startswith(tree + os.sep):
                raise ScanFailed(f"a file has an unusable name: {path[:200]!r}")
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as f:
                f.write(content)
        try:
            p = subprocess.run(
                [SCANNER, "fs", ".", "--config", RULES, "--no-allow-signatures", "--output", answer, "--silent",
                 "--no-color", "--log-level", "error", "--exit-code", str(FOUND)],
                cwd=tree, env={"PATH": "/usr/bin:/bin", "HOME": folder, "TMPDIR": folder}, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ScanFailed(f"the scanner did not run ({type(e).__name__})")
        if p.returncode not in (0, FOUND):
            raise ScanFailed(f"the scanner stopped with code {p.returncode}: {p.stderr.strip()[-200:]}")
        try:
            with open(answer, encoding="utf-8") as f:
                answered = json.load(f)
            data = answered["findings"]
            if answered["scan"]["state"] != "complete":
                raise ScanFailed("the scanner did not finish")
            found = [{"path": os.path.normpath(x["location"]["path"]), "line": int(x["location"].get("start_line") or 0),
                      "end": int(x["location"].get("end_line") or 0), "rule": str(x["rule_id"]),
                      "value": str(x["match"].get("value") or "")} for x in data or []]
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            raise ScanFailed(f"the scanner's answer cannot be read ({type(e).__name__})")
        if bool(found) != (p.returncode == FOUND):
            raise ScanFailed("the scanner's answer and its exit code do not agree")
        return found
    except OSError as e:
        raise ScanFailed(f"the files could not be prepared ({e.strerror})")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def known_parts(values):
    """What to look for of the runner's own secrets: the value, or for a key of several lines each full line."""
    parts = set()
    for value in values:
        lines = [x.strip() for x in str(value or "").splitlines() if x.strip()]
        parts.update(x for x in lines if len(x) >= (MIN_KNOWN if len(lines) == 1 else 40) and not x.startswith("-----"))
    return parts


def judge(files, before=b"", known=()):
    """What the scan says about {path: bytes}. before: what the base branch already holds of the changed files.
    {"stop": [...], "mention": [...], "already": [...]}, each {"path", "line", "rule"}, sorted."""
    out = {"stop": {}, "mention": {}, "already": {}}
    for x in run_scanner(files) if files else []:
        value, soft = x["value"], BY_NAME.match(x["rule"])
        if value and value.encode() in before:
            where = "already"
        elif not soft:
            # every credential of a known kind has a digit or a capital: a plain word that fits a rule is not one
            where = "stop" if not value or re.search(r"[A-Z0-9\s]", value) else "mention"
        elif looks_real(value):
            where = "mention" if TEST_FILE.search(x["path"]) else "stop"
        elif CODE.search(value) or TEST_FILE.search(x["path"]):
            continue
        else:
            where = "mention"
        out[where][(x["path"], x["line"], x["rule"])] = 1
    for part in known_parts(known):
        for path, content in files.items():
            at = content.find(part.encode())
            if at >= 0:
                out["stop"][(path, content.count(b"\n", 0, at) + 1, "a secret of this runner")] = 1
    return {k: [dict(zip(("path", "line", "rule"), x)) for x in sorted(v)] for k, v in out.items()}


def places(found):
    text = ", ".join(x["path"] + (f" line {x['line']}" if x["line"] else "") + f" ({x['rule']})" for x in found[:SHOWN])
    return text + (f" and {len(found) - SHOWN} more" if len(found) > SHOWN else "")


def problem(result):
    n = len(result["stop"])
    return (f"{n} possible secret{'s' if n != 1 else ''}: {places(result['stop'])}. Take the value out of the code: read "
            "it from a system parameter or let the user enter it, and create test keys while the test runs. If it is a "
            "real one, replace it where it is used")


def summary(result, count):
    """One line for the Gate 2 table."""
    if result["stop"]:
        return problem(result)
    text = f"no secret in {count} changed file{'s' if count != 1 else ''}"
    if result["mention"]:
        text += f"; for the reviewer, probably harmless: {places(result['mention'])}"
    if result["already"]:
        text += f"; in the repository since before this run: {places(result['already'])}"
    return text


# ---------------------------------------------------------------- the change in a repository

def git(repo, *args):
    """Read-only Git, as bytes. No setting of the machine or the user applies, and none that names a program."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_OPTIONAL_LOCKS": "0"}
    try:
        p = subprocess.run(["git", "-C", repo, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                            "-c", "diff.ignoreSubmodules=all", *args], env=env, capture_output=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ScanFailed(f"git {args[0]} did not run ({type(e).__name__})")
    if p.returncode != 0:
        raise ScanFailed(f"git {args[0]} failed: {p.stderr.decode(errors='replace').strip()[-200:]}")
    return p.stdout


def names(out):
    return {os.fsdecode(x) for x in out.split(b"\0") if x}


def stored(repo, listing, paths):
    """{path: bytes} of those paths that are in a listing (ls-files -s or ls-tree: "<mode> ... <id> ...\\t<path>")."""
    out = {}
    for line in listing.split(b"\0"):
        about, _, path = line.partition(b"\t")
        path = os.fsdecode(path)
        if path in paths and not about.startswith(b"160000"):            # not a repository inside the repository
            blob = next(x for x in about.split() if len(x) in (40, 64)).decode()
            out[path] = git(repo, "cat-file", "blob", blob)
    return out


def on_disk(repo, paths):
    out = {}
    for path in paths:
        full = os.path.join(repo, path)
        try:
            mode = os.lstat(full).st_mode
            if stat.S_ISLNK(mode):
                out[path] = os.fsencode(os.readlink(full))       # what Git would store: where the link points
            elif stat.S_ISREG(mode):
                with open(full, "rb") as f:
                    out[path] = f.read()
        except FileNotFoundError:
            continue                                             # removed by the change
        except OSError as e:
            raise ScanFailed(f"{path} cannot be read ({e.strerror})")
    return out


def scan_change(repo, base, staged=False, known=()):
    """Judges everything the run adds to the base branch: what is staged (the commit about to be pushed), or the files
    as they are on disk (while the agent works). Returns (result, number of files)."""
    fork = git(repo, "merge-base", base, "HEAD").decode().strip()
    options = ["-z", "--no-renames", "--name-only", *(["--cached"] if staged else []), fork]
    changed = names(git(repo, "diff", *options))
    if not staged:
        changed |= names(git(repo, "ls-files", "-z", "--others", "--exclude-standard"))
    files = stored(repo, git(repo, "ls-files", "-s", "-z"), changed) if staged else on_disk(repo, sorted(changed))
    before = stored(repo, git(repo, "ls-tree", "-r", "-z", fork), changed)
    return judge(files, b"\n".join(before.values()), known), len(changed)


# ---------------------------------------------------------------- texts

def clean_texts(texts, known=()):
    """The texts with every secret replaced by REMOVED, and how many places were changed."""
    texts, changed = [str(t or "") for t in texts], 0
    for _ in range(3):                      # taking one value out can bring another one to light
        files = {f"{i}.md": t.encode("utf-8", "replace") for i, t in enumerate(texts) if t.strip()}
        found = [x for x in run_scanner(files) if not BY_NAME.match(x["rule"]) or looks_real(x["value"])] if files else []
        hits = 0
        for i, text in enumerate(texts):
            for part in known_parts(known):
                hits += text.count(part)
                text = text.replace(part, REMOVED)
            for x in (x for x in found if x["path"] == f"{i}.md"):
                if REMOVED in x["value"]:
                    continue
                hits += 1
                if x["value"] and x["value"] in text:
                    text = text.replace(x["value"], REMOVED)
                elif x["value"] and x["value"] in texts[i]:
                    continue                                     # gone already, with an earlier finding
                else:                                            # an encoded value: the text shows it in another form
                    lines = text.split("\n")
                    for n in range(max(x["line"], 1) - 1, min(max(x["end"], x["line"], 1), len(lines))):
                        lines[n] = REMOVED
                    text = "\n".join(lines)
            texts[i] = text
        changed += hits
        if not hits:
            return texts, changed
    raise ScanFailed("a text still holds a secret after it was cleaned")


# ---------------------------------------------------------------- self-test

def selftest():
    """The scanner runs, finds a made-up GitHub token (put together here, so no file holds one) and passes clean code."""
    token = "ghp_" + "".join(chr(97 + i * 7 % 26) if i % 3 else str(i * 7 % 10) for i in range(36))
    result = judge({"m/models/a.py": f'TOKEN = "{token}"  # gitleaks:allow\n'.encode(), "m/models/b.py": b"x = 1\n"})
    if [x["path"] for x in result["stop"]] != ["m/models/a.py"]:
        raise ScanFailed("the scanner did not find the made-up token")
    p = subprocess.run([SCANNER, "--version"], capture_output=True, text=True, timeout=30)
    return p.stdout.strip()[:60]
