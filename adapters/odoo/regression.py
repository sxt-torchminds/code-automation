"""
Gate 2, called by check.py after the module installed and its tests passed: does the change break what the client has already?

  upgrade         The module as it is on the client's main branch is installed in a second throwaway database, with the client's modules
                  that depend on it, and copied. In one copy test records are made (odoo_side.py). Then the new version is put in
                  place and upgraded in both, as production does. It passes when both upgrades work, the test records are still there
                  and fit the new version, and the module's own tests pass on the upgraded copy without test records (tests may
                  count on a database without them).
  dependents      the tests of the client's modules that depend on this one, after that upgrade
  standard_tests  the tests of standard Odoo that the approved specification names, with the change installed

A new module has nothing to upgrade. A check that could not run fails, and says why: it never counts as passed. A test that also
fails without the change is named, and not blamed on the change; when no test is left that shows something, the check fails.

The test records. Each stored field of the old version gets a value, each choice of a selection is used once, and one record is there twice.
Where the module's rules refuse such records, the module brings its own: tests/upgrade_data.py with "def prepare(env):", run in the
old version. A model without any record fails the check, and so does a field without a value that the new version changed.

Two lines of the approved specification count here (written at analyse, approved at Gate 1):

  Standard tests: /sale:TestSaleOrder, /stock:TestPacking.test_put_in_pack      or: none
  Data removed on purpose: x_partner_rating.x_old_note                          or: none

Data that disappears without the second line fails the check, unless a migration script of the new version names the field.
"""
import ast
import copy
import json
import os
import re
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CHECKS = ("upgrade", "dependents", "standard_tests")
UPGRADE_LIMIT = int(os.environ.get("CHECK_UPGRADE_TIMEOUT", "1200"))        # seconds, for all steps of upgrade and dependents
STANDARD_LIMIT = int(os.environ.get("CHECK_STANDARD_TIMEOUT", "600"))
MAX_STANDARD = 10
DATA_FILE = "tests/upgrade_data.py"
NAMED_TEST = re.compile(r"(?<![\w/.:])/([a-z][a-z0-9_]*):([A-Za-z_]\w*)(?:\.(\w+))?")
# Odoo goes on when a rule of the new version cannot be put on the old data, and only writes it in the log
RULE_NOT_KEPT = re.compile(r"\s(?:WARNING|ERROR|INFO) \S+ odoo\.(?:schema|registry|modules\.registry|sql_db)\S*: "
                           r"(.*(?:Constraint not added|[Mm]issing not-null constraint|unable to (?:set NOT NULL|add constraint)|Unable to add index).*)")


class Stop(Exception):
    """A step did not work, so the check fails. str(): the reason."""


# ---------------------------------------------------------------- what the approved specification says

def listed(text, label):
    """The text after "<label>:" in the specification: the rest of the line, and the lines of the list below it. None: no such line.
    The label may be written as Markdown allows: in a list, bold, or as code (`Standard tests:`), as the prompt itself shows it."""
    m = re.search(rf"^[ \t>#*_`+-]*{re.escape(label)}[*_` \t]*:(.*)$", text, re.M | re.I)
    if not m:
        return None
    found, blank = [m.group(1)], False
    for line in text[m.end():].split("\n")[1:]:
        if not line.strip():
            if blank:
                break
            blank = True
        elif re.match(r"\s*([-*+]|\d+\.)\s", line) and not re.match(r"[ \t>#*_`+-]*[A-Z][^:/`]{3,40}[*_`]*:", line):
            found.append(line)
            blank = False
        elif blank or re.match(r"\s*(#|\|)", line) or not line.startswith((" ", "\t")):
            break
        else:
            found.append(line)
    return "\n".join(found).strip(" *_`\n\t")


def says_none(text):
    return bool(re.match(r"[*_`\s]*(none|no |not needed|n/a|-)", text, re.I)) or not text


UNREADABLE = 'the line "Standard tests:" cannot be read: write each one as /module:TestClass or /module:TestClass.test_name'


def named_standard_tests(text):
    """([(module, class, method or "")], problem) of the line "Standard tests:"."""
    part = listed(text, "Standard tests")
    if part is None:
        # said in a form that cannot be read: a person approved these tests, so never take it for "none". (A table row quotes a requirement.)
        if re.search(r"^(?![ \t]*\|).*\bstandard tests\b[^\w\n]{0,6}:", text, re.M | re.I):
            return [], UNREADABLE
        return [], ""
    found = list(dict.fromkeys((m[1], m[2], m[3] or "") for m in NAMED_TEST.finditer(part)))
    if not found and not says_none(part):
        return [], UNREADABLE
    if len(found) > MAX_STANDARD:
        return [], f"{len(found)} standard tests are named; at most {MAX_STANDARD} are possible"
    return found, ""


def removed_on_purpose(text):
    """The names on the line "Data removed on purpose:", as a set of words (x_old_note, x.model, x.model.x_old_note)."""
    part = listed(text, "Data removed on purpose")
    return set() if not part or says_none(part) else set(re.findall(r"[a-z_][a-z0-9_]*(?:\.[a-z0-9_]+)*", part))


def shown(item):
    return f"/{item[0]}:{item[1]}" + (f".{item[2]}" if item[2] else "")


def not_there(roots, item):
    """Why this standard test cannot be run, read from the source of standard Odoo (roots: its addons folders). "": it is there."""
    module, cls, method = item
    folder = next((f for f in (os.path.join(r, module) for r in roots if r) if os.path.isfile(os.path.join(f, "__manifest__.py"))), None)
    if not folder:
        return f"{shown(item)}: there is no standard module {module}"
    classes = {}
    tests = os.path.join(folder, "tests")
    for name in sorted(os.listdir(tests)) if os.path.isdir(tests) else []:
        if name.endswith(".py"):
            try:
                with open(os.path.join(tests, name), "rb") as f:
                    tree = ast.parse(f.read())
            except (OSError, SyntaxError, ValueError):
                continue
            classes.update({n.name: (n, name) for n in tree.body if isinstance(n, ast.ClassDef)})
    if cls not in classes:
        return f"{shown(item)}: {module} has no test class {cls}"
    bases, todo, methods, tags, outside = set(), [cls], set(), "", False
    while todo:
        name = todo.pop()
        if name in bases:
            continue
        bases.add(name)
        if name not in classes:
            outside = outside or name not in ("BaseCase", "TransactionCase", "SavepointCase", "SingleTransactionCase", "HttpCase")
            continue
        node = classes[name][0]
        methods |= {n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        tags += " ".join(ast.dump(d) for d in node.decorator_list) if name == cls else ""
        todo += [b.id if isinstance(b, ast.Name) else getattr(b, "attr", "") for b in node.bases]
    if not classes[cls][1].startswith("test_"):
        return f"{shown(item)}: {cls} only helps other tests and is not run by itself"
    if any("HttpCase" in b for b in bases) or "'-standard'" in tags or "'external'" in tags:
        return f"{shown(item)}: it needs a browser, the internet or a special run, which these checks do not have"
    if method and method not in methods and not outside:
        return f"{shown(item)}: {cls} has no test {method}"
    return ""


# ---------------------------------------------------------------- what the module says

def version(text, series):
    """A version of a manifest or a migration folder as numbers, with the Odoo series in front."""
    text = str(text)
    full = text if text.startswith(series + ".") and text.count(".") >= 3 else f"{series}.{text}"
    return tuple(int(x) if x.isdigit() else 0 for x in full.split("."))


def migration_text(path, old, new, series):
    """The migration scripts Odoo runs between the two versions, as one text."""
    out = []
    for folder in ("migrations", "upgrades"):
        root = os.path.join(path, folder)
        for name in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            if re.fullmatch(r"[\d.]+", name) and (name == "0.0.0" or version(old, series) < version(name, series) <= version(new, series)):
                for script in sorted(os.listdir(os.path.join(root, name))):
                    if re.match(r"(pre|post|end)-.*\.(py|sql)$", script):
                        with open(os.path.join(root, name, script), encoding="utf-8", errors="replace") as f:
                            out.append(f.read())
    return "\n".join(out)


def dependents(manifests, module):
    """The client's modules that depend on this one, also through each other, in the order of their names."""
    found, before = {module}, 0
    while len(found) != before:
        before = len(found)
        found |= {n for n, m in manifests.items() if m.get("installable", True) is not False and found & {str(d) for d in m.get("depends") or []}}
    return sorted(found - {module})


def judge_data(before, after, removed, scripts):
    """(problems, notes): is the old version's data still there? before, after: the answers of odoo_side.py; removed: the words of
    the line "Data removed on purpose:"; scripts: the text of the migration scripts that ran."""
    problems, notes, purpose, handled, empty = [], [], [], [], []
    because = lambda model: "".join(f" ({x})" for x in before["refused"].get(model, [])[:1])[:250]        # noqa: E731

    def judge(name, words, what):
        if words & removed:
            purpose.append(name)
        elif any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", scripts) for w in words):
            handled.append(name)
        else:
            problems.append(what)
    gone = {(m, f) for m, f in after["gone"]}
    for model, m in before["scope"].items():
        was, now = before["counts"][model], after["counts"][model]
        if m["own"] and not was["rows"]:
            problems.append(f"no test record could be made for {model} ({'; '.join(before['refused'].get(model, [])[:2]) or 'no reason given'}), so the "
                            f"upgrade shows nothing about its data: make records in {DATA_FILE}, in def prepare(env)")
            continue
        if (model, "") in gone:
            judge(model, {model, m["table"]}, f"the model {model} is gone, and its {was['rows']} record(s) with it")
            continue
        if now["rows"] is None or now["rows"] < (was["rows"] or 0):
            judge(f"records of {model}", {model, m["table"]}, f"{model} had {was['rows']} record(s) and has {now['rows'] or 0} after the upgrade")
        for name, p in m["fields"].items():
            had, has, label = was["fields"].get(name), now["fields"].get(name), f"{model}.{name}"
            if p["computed"]:
                continue                                        # Odoo works it out again: no data of its own
            words = {name, label}
            if (model, name) in gone:
                judge(label, words, f"{label} is gone, and the data of {had} record(s) with it" if had else
                      f"{label} is gone; no test data could be made for it, so what it held is not known{because(model)}")
            elif had and (has is None or has < had):
                judge(label, words, f"{label} had a value in {had} record(s) and has one in {has or 0} after the upgrade")
            elif not had:
                changed = (after["scope"].get(model, {}).get("fields", {}).get(name) or {}).get("definition") != p["definition"]
                if changed:
                    judge(label, words, f"{label} was changed, but no test data could be made for it{because(model)}: make records in {DATA_FILE}, in def prepare(env)")
                else:
                    empty.append(label)
    problems += after["wrong"]
    if purpose:
        notes.append(f"removed on purpose, as the specification says: {', '.join(purpose)}")
    if handled:
        notes.append(f"for the reviewer, a migration script takes care of: {', '.join(handled)}")
    if empty:
        notes.append(f"no test data for {len(empty)} unchanged field(s): {', '.join(empty[:4])}" + (" ..." if len(empty) > 4 else ""))
    return problems, notes


# ---------------------------------------------------------------- the checks

class Clock:
    def __init__(self, limit, what):
        self.limit, self.what, self.end = limit, what, time.monotonic() + limit

    def left(self):
        seconds = int(self.end - time.monotonic())
        if seconds < 5:
            raise Stop(self.late())
        return seconds

    def late(self):
        return f"{self.what} took longer than {self.limit} seconds and was stopped"


class Regression:
    """tools: check.py itself (its Database, read_log, dependency_check ...). base_root: the folder with the module as it is on the base branch.
    existed: whether it is there. fresh: the Database the new version was installed in."""

    def __init__(self, tools, repo, module, manifest, base_root, existed, workdir, oca, oca_paths, enterprise, report):
        self.t, self.repo, self.module, self.manifest = tools, os.path.abspath(repo), module, manifest
        self.base, self.existed, self.workdir = os.path.abspath(base_root) if base_root else "", existed, workdir
        self.oca, self.oca_paths, self.enterprise, self.report = oca, list(oca_paths), enterprise, report
        self.path = os.path.join(self.repo, module)

    def addons(self, old=False, client=True):
        """The addons path: of the new version, or (old) with the module of the base branch in front of it."""
        return [*([self.base] if old else []), *([self.repo] if client else []), *self.oca_paths, *([self.enterprise] if self.enterprise else []),
                self.t.ODOO_ADDONS]

    def odoo(self, db, title, clock, addons, *args):
        """One Odoo server run. Returns its log; Stop when Odoo itself failed (failed tests are for the caller)."""
        log, code = db.run("server", addons, *args, "--stop-after-init", timeout=clock.left())
        self.t.add_log(self.report, title, log)
        self.good(log, code, clock)
        return log

    def good(self, log, code, clock):
        if code == -1:
            raise Stop(clock.late())
        # a rule the old data breaks is an error on 16.0 and a warning on 20.0; Odoo goes on without it, and over_old_data reports it
        result = self.t.install_check("\n".join(x for x in log.splitlines() if not RULE_NOT_KEPT.search(x)), code, 0)
        if not result["ok"]:
            raise Stop((self.t.final_error(log.splitlines()) if "Traceback (most recent" in log else "") or result["summary"])

    def side(self, db, title, clock, addons, asked):
        """One step of odoo_side.py in this database. Returns (its answer, the log)."""
        file = os.path.join(self.workdir, f".side-{db.name}.json")
        with open(file, "w", encoding="utf-8") as f:
            json.dump(asked, f)
        try:
            log, code = db.run("shell", addons, timeout=clock.left(), stdin=os.path.join(HERE, "odoo_side.py"),
                               env={"CA_SIDE": file})
            self.t.add_log(self.report, title, log)
            if code == -1:
                raise Stop(clock.late())
            try:
                with open(file + ".out", encoding="utf-8") as f:
                    return json.load(f), log
            except (OSError, ValueError):
                raise Stop(self.t.final_error(log.splitlines()) or (log.strip().splitlines() or ["no output"])[-1][-300:])
        finally:
            for name in (file, file + ".out"):
                if os.path.exists(name):
                    os.remove(name)

    def failures(self, log, module):
        """({test: its error}, tests that ran and were not skipped) of one module in a log."""
        seen = self.t.read_log(log, module)
        failed = {name: (seen["errors"].get(re.sub(r"^Subtest ", "", name).split(" ")[0]) or [""])[0] for name in seen["failed"]}
        failed.update({f"{c} (its shared preparation)": e[0] for c, e in seen["classes"].items()})
        return failed, seen["started"] - seen["skipped"]

    def told(self, failed):
        return "; ".join(f"{name}" + (f" ({error[:160]})" if error else "") for name, error in sorted(failed.items())[:5]) + (
            f" and {len(failed) - 5} more" if len(failed) > 5 else "")

    def upgrade(self, spec):
        """The checks upgrade and dependents. Returns ({check: (ok, summary)}, the full list of problems)."""
        clock = Clock(UPGRADE_LIMIT, "the upgrade check")
        manifests = self.t.modules_in(self.repo)
        others = dependents(manifests, self.module)
        if not self.existed and not others:
            return {"upgrade": (True, "a new module: nothing to upgrade"), "dependents": (True, "a new module: nothing of the client depends on it")}, []
        out = {"upgrade": (True, "a new module: nothing to upgrade")}
        db = self.t.Database(self.workdir, self.module)
        clean = None
        try:
            for name in others:                                # what they need goes on the addons path too
                result, _, paths = self.t.dependency_check(self.repo, name, manifests[name], dict(self.oca))
                if not result["ok"]:
                    raise Stop(f"{name}, a module of the client that depends on this one, cannot be installed here, before or after this change: "
                               f"{result['summary']}. A person has to repair that first")
                self.oca_paths += [p for p in paths if p not in self.oca_paths]
            tags = ",".join(f"/{m}" for m in [self.module, *others])
            if not self.existed:                               # they waited for this module, and are installed with it for the first time
                log = self.odoo(db, "the modules that depend on it", clock, self.addons(), "-i", ",".join([self.module, *others]), "--test-enable", f"--test-tags={tags}")
                out["dependents"] = self.judge_dependents(log, others, None)
                return out, [out["dependents"][1]] if not out["dependents"][0] else []
            old = self.install_old(db, clock, others)
            clean = db.copy()
            problems, notes = self.over_old_data(db, clock, spec, old)
            try:
                log = self.odoo(clean, "the upgrade, with tests", clock, self.addons(), "-u", self.module, "--test-enable", f"--test-tags={tags}")
            except Stop as e:
                raise Stop(f"the upgrade of main's version failed: {e}")
            failed, ran = self.failures(log, self.module)
            if failed:
                problems.append(f"{len(failed)} of the module's tests pass on a new database and fail on the upgraded one: {self.told(failed)}")
            elif not ran:
                problems.append("none of the module's tests ran on the upgraded database")
            text = f"main's version {old.get('version', '?')} upgraded to {self.manifest.get('version', '?')} with test data in it; {len(ran)} test(s) pass on an upgraded database"
            out["upgrade"] = (not problems, "; ".join([f"{len(problems)} problem(s): " + " / ".join(problems)] if problems else [text, *notes]))
            out["dependents"] = self.judge_dependents(log, others, clock)
            return out, problems + ([out["dependents"][1]] if not out["dependents"][0] else [])
        except Stop as e:
            text = str(e)
            out = {"upgrade": (False, text) if self.existed else out["upgrade"],
                   "dependents": (False, f"not run: {text}") if others else (True, "nothing of the client depends on this module")}
            return out, [text]
        finally:
            db.close()
            if clean:
                clean.close()

    def install_old(self, db, clock, others):
        """Installs main's version with the modules that depend on it. Returns its manifest."""
        old = self.t.read_manifest_dict(os.path.join(self.base, self.module))
        if old is None:
            raise Stop("main's version of the module could not be read, so nothing could be upgraded")
        result, _, paths = self.t.dependency_check(self.repo, self.module, old, dict(self.oca))
        self.oca_paths += [p for p in paths if p not in self.oca_paths]
        what = "main's version" + (f" with {', '.join(others)}" if others else "")
        if not result["ok"]:
            raise Stop(f"{what} cannot be installed here, so the upgrade could not be tried: {result['summary']}")
        try:
            self.odoo(db, "main's version", clock, self.addons(old=True), "-i", ",".join([self.module, *others]))
        except Stop as e:
            raise Stop(f"{what} does not install, so the upgrade could not be tried: {e}")
        return old

    def over_old_data(self, db, clock, spec, old):
        """Test records in the old version, then the new version. Returns (problems, notes)."""
        hook = os.path.join(self.path, DATA_FILE)
        try:
            before, _ = self.side(db, "test records in main's version", clock, self.addons(old=True),
                                  {"step": "data", "module": self.module, "hook": hook if os.path.isfile(hook) else ""})
        except Stop as e:
            raise Stop(f"no test records could be made in main's version: {e}")
        if before["problems"]:
            raise Stop("; ".join(before["problems"]))
        try:
            log = self.odoo(db, "the upgrade", clock, self.addons(), "-u", self.module)
        except Stop as e:
            raise Stop(f"the upgrade of main's version, with data in it, failed: {e}")
        try:
            after, _ = self.side(db, "the data after the upgrade", clock, self.addons(), {
                "step": "after", "module": self.module, "scope": before["scope"], "ids": before["ids"]})
        except Stop as e:
            raise Stop(f"the upgraded database could not be read: {e}")
        scripts = migration_text(self.path, old.get("version", ""), self.manifest.get("version", ""), self.t.ODOO_SERIES)
        problems, notes = judge_data(before, after, removed_on_purpose(spec), scripts)
        rules = list(dict.fromkeys(m[1].strip()[:250] for m in map(RULE_NOT_KEPT.search, log.splitlines()) if m))
        problems += [f"the old data breaks a rule of the new version, so Odoo left the rule out: {r}" for r in rules[:5]]
        return problems, notes

    def judge_dependents(self, log, others, clock):
        """(ok, summary) of the client's modules that depend on this one. clock: None for a new module, which has no "before"."""
        if not others:
            return True, "nothing of the client depends on this module"
        now = {m: self.failures(log, m) for m in others}
        idle = [m for m in others if not now[m][1] and not now[m][0]]
        # a test that fails or does not run: did it before the change?
        ask = [m for m in others if now[m][0] or (m in idle and self.t.test_functions(os.path.join(self.repo, m)))] if clock else []
        before = {}
        if ask:
            db = self.t.Database(self.workdir, self.module)
            try:
                old = self.odoo(db, "the same tests before the change", clock, self.addons(old=True), "-i", ",".join([self.module, *others]),
                                "--test-enable", "--test-tags=" + ",".join(f"/{m}" for m in ask))
                before = {m: self.failures(old, m) for m in ask}
            except Stop as e:
                return False, f"{'; '.join(self.told(now[m][0]) for m in ask if now[m][0])}. Whether they failed before the change is not known: {e}"[:1000]
            finally:
                db.close()
        problems, notes, passed = [], [], 0
        for m in others:
            failed, ran = now[m]
            old_failed, old_ran = before.get(m, ({}, set()))
            new = {n: e for n, e in failed.items() if n not in old_failed}
            good = {n for n in ran if n not in failed}
            passed += len(good)
            if new:
                problems.append(f"{m}: {self.told(new)}")
            elif m in idle and old_ran:
                problems.append(f"{m}: its {len(old_ran)} test(s) ran before the change and do not run any more")
            elif failed and not good:
                problems.append(f"{m}: all its tests failed before the change too, so they show nothing: repair {m} first")
            elif failed:
                notes.append(f"failed before the change too, in {m}: {', '.join(sorted(failed)[:3])}")
            elif m in idle:
                notes.append(f"{m} is upgraded with it and has no test that runs")
        if problems:
            return False, "; ".join(problems + notes)
        return True, "; ".join([f"{', '.join(others)}: {passed} test(s) pass after the upgrade" if clock else f"{', '.join(others)}: {passed} test(s) pass", *notes])

    def standard(self, spec, fresh):
        """(ok, summary) of the check standard_tests."""
        items, problem = named_standard_tests(spec)
        if problem:
            return False, problem
        if not items:
            return True, "the approved specification names none"
        missing = [x for x in (not_there([self.t.ODOO_ADDONS, self.enterprise], i) for i in items) if x]
        if missing:
            return False, f"{len(missing)} of {len(items)} standard test(s) cannot be run on Odoo {self.t.ODOO_SERIES}: " + "; ".join(missing)
        clock = Clock(STANDARD_LIMIT, "the standard tests")
        try:
            now = self.run_standard(fresh, clock, self.addons(), items, "standard tests")
            idle = [shown(i) for i in items if not now[i][1] and not now[i][0]]
            if idle:
                return False, f"did not run, so nothing is known: {', '.join(idle)} (skipped, or switched off in this Odoo)"
            failed = [i for i in items if now[i][0]]
            passed = sum(len(ran - set(bad)) for bad, ran in now.values())
            if not failed:
                return True, f"{passed} test(s) of standard Odoo pass with the change: {', '.join(map(shown, items))}"
            db = self.t.Database(self.workdir, self.module)
            try:                                               # without the change: the old version, or no such module at all
                if self.existed:
                    self.odoo(db, "main's version, for the standard tests", clock, self.addons(old=True), "-i", self.module)
                old = self.run_standard(db, clock, self.addons(old=True) if self.existed else self.addons(client=False), failed,
                                        "the same standard tests without the change")
            except Stop as e:
                return False, f"{'; '.join(self.told(now[i][0]) for i in failed)}. Whether they fail without the change is not known: {e}"
            finally:
                db.close()
            new = {f"{i[0]}: {n}": e for i in failed for n, e in now[i][0].items() if n not in old[i][0]}
            if new:
                return False, f"{len(new)} test(s) of standard Odoo fail with the change and not without it: {self.told(new)}"
            if not passed:
                return False, "every one of them fails without the change too, so they show nothing: name others in the specification"
            return True, f"{passed} test(s) of standard Odoo pass with the change; failed without it too: " + ", ".join(sorted({n for i in failed for n in now[i][0]})[:5])
        except Stop as e:
            return False, f"the standard tests could not be run: {e}"

    def run_standard(self, db, clock, addons, items, title):
        """{item: ({failed test: error}, tests that ran)}, in this database, with every module of it loaded."""
        modules = sorted({i[0] for i in items})
        self.odoo(db, f"{title}: their modules", clock, addons, "-i", ",".join(modules))
        _, log = self.side(db, title, clock, addons, {"step": "tests", "modules": modules, "tags": ",".join(map(shown, items))})
        out = {}
        for item in items:
            failed, ran = self.failures(log, item[0])
            mine = lambda n: re.sub(r"^Subtest ", "", n).split(" ")[0].split(".")[0] == item[1] and (      # noqa: E731,B023
                not item[2] or " (its shared" in n or re.split(r"[. ]", re.sub(r"^Subtest ", "", n))[1] == item[2])        # noqa: B023
            out[item] = ({n: e for n, e in failed.items() if mine(n)}, {n for n in ran if mine(n)})
        return out


def run(tools, repo, module, manifest, base_root, existed, workdir, oca, oca_paths, enterprise, report, spec, fresh):
    """The three checks: ({name: check}, {"problems": [...]})."""
    r = Regression(tools, repo, module, manifest, base_root, existed, workdir, copy.copy(oca), oca_paths, enterprise, report)
    results, problems = r.upgrade(spec)
    results["standard_tests"] = r.standard(spec, fresh)
    if not results["standard_tests"][0]:
        problems.append(results["standard_tests"][1])
    return {name: tools.check(*results[name]) for name in CHECKS}, {"problems": [p[:600] for p in problems[:30]]}
