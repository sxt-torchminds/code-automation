"""
The conventions check of Gate 2: the rules in rules/ that a script can judge, for one module on one Odoo version.

check.py calls run(). It reads files only: nothing of the module is imported or executed, no database is needed.
It started from devcheck.py of the odoo-dev skill and keeps its rule numbers (V20-04, P02, S01 ...).

Severity:
  CRITICAL, MAJOR  a broken rule: the "conventions" check fails until it is fixed
  MINOR            style, or something a person should look at: listed, never fails the check

Only what the change touched is judged. In a module that existed before the run, a finding on lines the run did not
change is left out: old code is not restyled (rules/common.md), and nobody is blocked by it.

What decides whether a rule may fail the check: Odoo's own modules of that version must pass it, apart from places
known to be exceptions (adapters/README.md, "The conventions check"). A rule that correct code can break is MINOR.
Runs on the Python of each supported Odoo (3.9 for 16.0 and newer).
"""
import ast
import csv
import io
import os
import re
import subprocess
import tokenize

from lxml import etree

BLOCKING = ("CRITICAL", "MAJOR")
ORDER = {"CRITICAL": 0, "MAJOR": 1, "MINOR": 2}
SKIP_DIRS = {"static", "__pycache__", "i18n", "node_modules"}
STATIC_FLAG = {"0", "1", "true", "false"}
SECRET_NAME = re.compile(r"(^|_)(pass(word|wd)?|secret|api_?key|access_?key|token|client_secret|private_key)$", re.I)
CRED_URL = re.compile(r"\w+://[^/\s:@'\"<>{}%]+:[^/\s@'\"<>{}%]+@")
# Methods whose standard version must still run when a module extends them
NEEDS_SUPER = {"create", "write", "unlink", "copy", "copy_data", "action_confirm", "action_post", "button_confirm",
               "action_done"}
OPEN_GROUPS = {"base.group_everyone", "base.group_portal", "base.group_public"}

# (pattern, severity, rule, message), matched on code without comments and docstrings
VERSION_PY = {
    "20.0": [
        (r"\bdef\s+name_get\s*\(", "MAJOR", "V20-01", "name_get() is gone: write _compute_display_name()"),
        (r"\bgroup_operator\s*=", "MAJOR", "V20-03", "group_operator= is now aggregator="),
        (r"^\s*_sql_constraints\s*=", "MAJOR", "V20-04", "_sql_constraints is ignored: use models.Constraint attributes"),
        (r"\bself\._(cr|context|uid)\b", "MAJOR", "V20-05", "use self.env.cr, self.env.context, self.env.uid"),
        (r"\bodoo\.osv\b|\bfrom\s+odoo\s+import\s+.*\bosv\b", "MAJOR", "V20-06", "odoo.osv is gone: use Domain (odoo.fields)"),
        (r"\broute\(.*\btype\s*=\s*['\"]json['\"]", "MAJOR", "V20-07", "route type 'json' is now 'jsonrpc'"),
        (r"\.check_access_(rights|rule)\s*\(", "MAJOR", "V20-08", "use check_access() or has_access()"),
        (r"^\s*from\s+odoo\s+import\s+.*(?<![\w.])_(?!\w)", "MINOR", "V20-09", "translate with self.env._(...)"),
        (r"['\"]view_mode['\"]\s*:\s*['\"][^'\"]*\btree\b", "MAJOR", "V20-11", "view_mode 'tree' is now 'list'"),
        (r"\bgroups_id\b", "MAJOR", "V20-12", "groups_id is now group_ids"),
        (r"\bread_group\s*\(.*\b(fields|lazy)\s*=", "MAJOR", "V20-02", "read_group() takes (domain, groupby, aggregates) now"),
        (r"(?i:config_parameter\b.*|\b(icp|params?|config\w*))\.(get|set)_param\s*\(", "MAJOR", "V20-13",
         "get_param/set_param are gone: use get_str, set_str, get_int ..."),
    ],
    "16.0": [
        (r"\benv\._\s*\(", "MAJOR", "V16-01", "self.env._ does not exist in 16.0: from odoo import _"),
        (r"\bmodels\.(Constraint|Index|UniqueIndex)\s*\(", "MAJOR", "V16-02", "models.Constraint does not exist in 16.0: "
                                                                              "use _sql_constraints"),
        (r"\baggregator\s*=", "MAJOR", "V16-03", "aggregator= does not exist in 16.0: use group_operator="),
        (r"\bformatted_read_group\s*\(", "MAJOR", "V16-04", "formatted_read_group does not exist in 16.0: use read_group"),
        (r"\broute\(.*\btype\s*=\s*['\"]jsonrpc['\"]", "MAJOR", "V16-05", "route type 'jsonrpc' does not exist in 16.0: use 'json'"),
        (r"\bfrom\s+odoo(\.fields)?\s+import\s+.*\bDomain\b|\bfields\.Domain\b", "MAJOR", "V16-06",
         "Domain does not exist in 16.0: use odoo.osv.expression"),
        (r"\.(has_access|check_access|_filtered_access)\s*\(", "MAJOR", "V16-07",
         "use check_access_rights() and check_access_rule() in 16.0"),
        (r"['\"]view_mode['\"]\s*:\s*['\"][^'\"]*\blist\b", "MINOR", "V16-09", "view_mode: write 'tree' in 16.0"),
    ],
}


class Changes:
    """The lines the run changed, per file of the module. lines None: the whole module is new or cannot be compared."""

    def __init__(self, repo="", module="", base=""):
        self.files = None
        if not (repo and base):
            return
        args = ["git", "-c", "core.quotepath=off", "-C", repo]
        diff = subprocess.run([*args, "diff", "--no-ext-diff", "--no-color", "-U0", base, "--", module],
                              capture_output=True, text=True, errors="replace")
        new = subprocess.run([*args, "ls-files", "--others", "--exclude-standard", "--", module],
                             capture_output=True, text=True, errors="replace")
        if diff.returncode or new.returncode:
            return
        self.files, current = {}, None
        for line in diff.stdout.splitlines():
            if line.startswith("+++ "):
                name = line[4:].rstrip("\t")
                current = None if name == "/dev/null" else self.files.setdefault(
                    os.path.relpath(name[2:], module).replace(os.sep, "/"), (set(), set()))
            elif line.startswith("@@") and current is not None:
                m = re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))? @@", line)
                start, count = int(m.group(1)), int(m.group(2) or 1) if m.group(2) != "0" else 0
                if count:
                    current[0].update(range(start, start + count))
                else:                                   # lines were only removed, after line <start>
                    current[1].add(start)
        for name in new.stdout.splitlines():
            self.files[os.path.relpath(name, module).replace(os.sep, "/")] = None      # a new file: every line

    def touched(self, rel, first=0, last=0):
        """Did the run change something in lines first..last of the file (0: anywhere in it)?"""
        if self.files is None:
            return True
        if rel not in self.files:
            return False
        if self.files[rel] is None or not first:
            return True
        changed, removed = self.files[rel]
        last = max(first, last)
        return any(first <= n <= last for n in changed) or (last > first and any(first <= n <= last for n in removed))


class Report:
    def __init__(self, changes):
        self.changes, self.items = changes, []

    def add(self, severity, rule, rel, first, message, last=0, force=False):
        if force or self.changes.touched(rel, first, last):
            item = {"severity": severity, "rule": rule, "file": rel, "line": first, "message": message}
            if item not in self.items:
                self.items.append(item)


def files_of(path):
    for root, folders, names in os.walk(path):
        folders[:] = sorted(d for d in folders if d not in SKIP_DIRS and not d.startswith("."))
        for name in sorted(names):
            full = os.path.join(root, name)
            yield full, os.path.relpath(full, path).replace(os.sep, "/")


def literal(node):
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None


def as_list(value):
    return [value] if isinstance(value, str) else [x for x in (value or []) if isinstance(x, str)] \
        if isinstance(value, (list, tuple, str, type(None))) else []


def read_bytes(full):
    with open(full, "rb") as f:
        return f.read()


def read(full):
    with open(full, encoding="utf-8") as f:
        return f.read()


# ------------------------------------------------------------------------------------------------ manifest and files

def check_manifest(path, manifest, rep):
    listed = set(as_list(manifest.get("data"))) | set(as_list(manifest.get("demo")))
    for _, rel in files_of(path):
        if rel.split("/")[0] in ("views", "security", "report", "wizard") and rel.endswith((".xml", ".csv")) \
                and rel not in listed:
            rep.add("MAJOR", "M04", rel, 0, "not listed in the manifest, so Odoo never loads it")
    data = as_list(manifest.get("data"))
    security = [i for i, f in enumerate(data) if f.startswith("security/")]
    other = [i for i, f in enumerate(data) if not f.startswith("security/")]
    if security and other and min(other) < max(security):
        rep.add("MINOR", "M05", "__manifest__.py", 0, "list the security files before views and data")


def check_imports(path, rep):
    """Python files Odoo never loads: neither their folder's __init__.py nor another file of the module imports them."""
    def imported_elsewhere(name):
        found = re.compile(rf"^\s*(from|import)\b.*\b{re.escape(name)}\b", re.M)
        return any(found.search(read(full)) for full, rel in files_of(path) if rel.endswith(".py"))

    for sub in ("models", "wizard", "controllers", "report", "tests"):
        folder = os.path.join(path, sub)
        names = sorted(f[:-3] for f in os.listdir(folder) if f.endswith(".py") and f != "__init__.py") \
            if os.path.isdir(folder) else []
        if sub == "tests":
            names = [n for n in names if n.startswith("test_")]
        if not names:
            continue
        init = os.path.join(folder, "__init__.py")
        text = read(init) if os.path.isfile(init) else ""
        for name in names:
            if not re.search(rf"\b{re.escape(name)}\b", text) and (sub == "tests" or not imported_elsewhere(name)):
                rep.add("MAJOR", "T01" if sub == "tests" else "P13", f"{sub}/{name}.py", 0,
                        f"not imported in {sub}/__init__.py, so Odoo never loads it")
        top = os.path.join(path, "__init__.py")
        if sub != "tests" and not re.search(rf"\b{sub}\b", read(top) if os.path.isfile(top) else ""):
            rep.add("MAJOR", "P13", "__init__.py", 0, f"does not import {sub}, so Odoo never loads that folder", force=any(
                rep.changes.touched(f"{sub}/{n}.py") for n in names))


def check_names(path, rep):
    for _, rel in files_of(path):
        name = rel.rsplit("/", 1)[-1]
        if name.endswith((".py", ".xml", ".csv")) and not re.fullmatch(r"[a-z0-9_]+\.(py|xml)|[a-z0-9_.-]+\.csv", name) \
                and not rel.startswith("migrations/"):
            rep.add("MINOR", "F01", rel, 0, "file names: lower case letters, digits and _ only")


# ------------------------------------------------------------------------------------------------------------- Python

def code_lines(text, tree):
    """The file's lines without comments, docstrings and other texts over several lines (SQL)."""
    lines = text.splitlines()
    docstrings = {(n.value.lineno, n.value.end_lineno) for n in ast.walk(tree)
                  if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)}
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        (row, col), (end_row, end_col) = tok.start, tok.end
        if tok.type == tokenize.COMMENT:
            lines[row - 1] = lines[row - 1][:col]
        elif tok.type == tokenize.STRING and (end_row > row or (row, end_row) in docstrings):
            rest = " " * end_col + lines[end_row - 1][end_col:]
            lines[row - 1] = lines[row - 1][:col]
            for n in range(row, end_row):
                lines[n] = ""
            if end_row > row:
                lines[end_row - 1] = rest
    return lines


def called(node):
    """"self.env.cr.execute" for a call written that way; "" for anything more involved."""
    parts, node = [], node.func
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join(reversed(parts + [node.id])) if isinstance(node, ast.Name) else "." + ".".join(reversed(parts))


def formatted_sql(node):
    """Is this execute() argument a text with values formatted into it? Odoo's SQL and psycopg2's sql.SQL are safe, and
    so is the table's own name or query, which is how the reports of Odoo 16 create their SQL view."""
    own = re.compile(r"[\w.]+\._table|self\._(table|query|select|from|where|join|group_by|with)\w*(\(\))?")
    if isinstance(node, ast.JoinedStr):
        values = [v.value for v in node.values if isinstance(v, ast.FormattedValue)]
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod) and isinstance(node.left, ast.Constant):
        values = list(node.right.elts) if isinstance(node.right, ast.Tuple) else [node.right]
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format" \
            and isinstance(node.func.value, ast.Constant):
        values = [*node.args, *(k.value for k in node.keywords)]
    else:
        return False
    return any(not own.fullmatch(ast.unparse(v)) and not isinstance(v, ast.Constant) for v in values)


def check_python(full, rel, series, rep, models):
    text = read(full)
    try:
        tree = ast.parse(text)
        code = code_lines(text, tree)
    except (SyntaxError, ValueError, tokenize.TokenError):
        return                                          # the lint check says so
    lines = text.splitlines()
    in_tests = rel.startswith("tests/")
    for n, line in enumerate(code, 1):
        for pattern, severity, rule, message in VERSION_PY.get(series, ()):
            if re.search(pattern, line):
                rep.add(severity, rule, rel, n, message)
        if not in_tests and CRED_URL.search(line):
            rep.add("CRITICAL", "P03", rel, n, "an address with a user name and password in it")
        if series == "20.0" and rel.startswith("models/") and re.search(r"from\s+odoo\.http\s+import\s+.*\brequest\b", line):
            rep.add("MINOR", "V20-10", rel, n, "no request in model code: use self.env")
        if ".sudo()" in line and "#" not in lines[n - 1] and not (n > 1 and lines[n - 2].strip().startswith("#")) \
                and not in_tests:
            rep.add("MINOR", "P11", rel, n, "sudo(): say why in a comment, and in the spec")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            check_call(node, rel, rep, in_tests)
        elif isinstance(node, ast.Assign) and not in_tests:
            for target in node.targets:
                name = target.id if isinstance(target, ast.Name) else target.attr if isinstance(target, ast.Attribute) else ""
                if looks_secret(name, node.value):
                    rep.add("CRITICAL", "P03", rel, node.lineno, f"a secret written in the code ({name})", node.end_lineno)
        elif isinstance(node, ast.ClassDef):
            check_class(node, rel, rep, models)


def looks_secret(name, node):
    """A name like api_key given a text that looks like a real key: letters and digits mixed, not a word or a path."""
    value = literal(node)
    return bool(name and SECRET_NAME.search(name) and isinstance(value, str) and re.fullmatch(r"[\w+/=.~-]{8,}", value)
                and re.search(r"\d", value) and re.search(r"[A-Za-z]", value))


def check_call(node, rel, rep, in_tests):
    name, first, last = called(node), node.lineno, node.end_lineno
    if name.endswith(("cr.commit", "cr.rollback")) and not in_tests:
        rep.add("CRITICAL", "P02", rel, first, f"never {name.rsplit('.', 1)[1]}() yourself: Odoo does it (rules/common.md)")
    if not in_tests:
        for kw in node.keywords:
            if looks_secret(kw.arg, kw.value):
                rep.add("CRITICAL", "P03", rel, first, f"a secret written in the code ({kw.arg})", last)
    if (name in ("_", "_lt") or name.endswith("env._")) and node.args and not isinstance(node.args[0], ast.Constant):
        formatted = isinstance(node.args[0], (ast.JoinedStr, ast.BinOp)) or (
            isinstance(node.args[0], ast.Call) and called(node.args[0]).endswith(".format"))
        rep.add("MAJOR" if formatted else "MINOR", "P04", rel, first,
                "translate a literal text and pass the values as arguments: _('Order %s', name)", last)
    if name.endswith("cr.execute") and not in_tests and node.args and formatted_sql(node.args[0]):
        rep.add("MAJOR", "P12", rel, first, "text put into SQL: pass values as parameters, names with "
                + "psycopg2.sql.Identifier (16.0) or SQL.identifier (20.0)", last)


def check_class(cls, rel, rep, models):
    bases = {ast.unparse(b).split(".")[-1] for b in cls.bases}
    if not bases & {"Model", "TransientModel", "AbstractModel"}:
        return
    values = {t.id: literal(st.value) for st in cls.body if isinstance(st, ast.Assign)
              for t in st.targets if isinstance(t, ast.Name)}
    name, inherit = values.get("_name"), as_list(values.get("_inherit"))
    extends = bool(inherit) and (not name or name in inherit)
    if isinstance(name, str) and name not in inherit and "AbstractModel" not in bases and not rel.startswith("tests/"):
        models.append((name, rel, cls.lineno, cls.end_lineno))
    for st in cls.body:
        if isinstance(st, ast.Assign) and isinstance(st.value, ast.Call) and isinstance(st.targets[0], ast.Name):
            kind, field = called(st.value), st.targets[0].id
            if kind == "fields.Many2one" and not field.endswith("_id"):
                rep.add("MINOR", "P08", rel, st.lineno, f"Many2one {field}: end the name in _id")
            if kind in ("fields.One2many", "fields.Many2many") and not field.endswith("_ids"):
                rep.add("MINOR", "P08", rel, st.lineno, f"{kind[7:]} {field}: end the name in _ids")
        if not isinstance(st, ast.FunctionDef):
            continue
        body, decorators = ast.unparse(st), {ast.unparse(d) for d in st.decorator_list}
        if st.name == "create" and "api.model_create_multi" not in decorators:
            rep.add("MAJOR", "P09", rel, st.lineno, "create() needs @api.model_create_multi and vals_list", st.end_lineno)
        if extends and st.name in NEEDS_SUPER and "super(" not in body \
                and not (isinstance(st.body[-1], ast.Raise) and len(st.body) <= 2):       # it refuses the action: fine
            rep.add("MAJOR", "P10", rel, st.lineno, f"{st.name}() does not call super()", st.end_lineno)
        if st.name.startswith("action_") and "ensure_one" not in body and "for " not in body:
            rep.add("MINOR", "P07", rel, st.lineno, f"{st.name}(): start with self.ensure_one() when it is for one record")


# ---------------------------------------------------------------------------------------------------------------- XML

def tag_lines(el, lines):
    """The first and last line of the element's opening tag: lxml only knows where it ends."""
    last = min(el.sourceline or 1, len(lines))
    first = last
    while first > 1 and f"<{el.tag}" not in lines[first - 1] and last - first < 60:
        first -= 1
    return (first, last) if f"<{el.tag}" in lines[first - 1] else (last, last)


def check_xml(full, rel, series, rep, records):
    try:
        root = etree.fromstring(read_bytes(full), etree.XMLParser(resolve_entities=False, no_network=True))
    except (etree.XMLSyntaxError, ValueError):
        return                                          # the lint check says so
    lines, new = read(full).splitlines(), series == "20.0"

    def add(severity, rule, el, message):
        first, last = tag_lines(el, lines)
        rep.add(severity, rule, rel, first, message, last)

    for n, line in enumerate(lines, 1):
        if CRED_URL.search(line) and "@" in line:
            rep.add("CRITICAL", "P03", rel, n, "an address with a user name and password in it")
    for el in root.iter(etree.Element):
        if new and "t-esc" in el.attrib:
            add("MINOR", "X02", el, "t-esc is old: use t-out")
        if new and el.tag == "field" and el.get("name") == "groups_id":
            add("MAJOR", "V20-12", el, "groups_id is now group_ids")
    for rec in root.iter("record"):
        model, xid = rec.get("model"), rec.get("id") or ""
        fields = {f.get("name"): f for f in rec.findall("field")}
        records.append((model, fields))
        if model == "ir.actions.act_window" and "view_mode" in fields:
            mode = fields["view_mode"].text or ""
            if re.search(r"\btree\b" if new else r"\blist\b", mode):
                add("MAJOR" if new else "MINOR", "X02", fields["view_mode"],
                    f"view_mode: write '{'list' if new else 'tree'}' in {series}")
        if model != "ir.ui.view" or "arch" not in fields:
            continue
        for el in fields["arch"].iter(etree.Element):
            check_view_element(el, new, add)
        name, inherits = (fields["name"].text or "").strip() if "name" in fields else "", "inherit_id" in fields
        qweb = any(el.tag == "t" for el in fields["arch"])
        if not qweb and inherits and ".inherit" not in name and "mode" not in fields:
            add("MINOR", "X03", rec, "name an inherited view {model}.view.{type}.inherit.{module}")
        if not qweb and not inherits and xid and "view" not in xid:
            add("MINOR", "X03", rec, "view ID: {model}_view_{type}")


def check_view_element(el, new, add):
    if new:
        if "attrs" in el.attrib or (el.tag == "attribute" and el.get("name") == "attrs"):
            add("MAJOR", "X02", el, "attrs is gone: write invisible, readonly, required as Python expressions")
        if ("states" in el.attrib and el.tag in ("button", "field")) or (el.tag == "attribute" and el.get("name") == "states"):
            add("MAJOR", "X02", el, "states is gone: write invisible=\"state not in (...)\"")
        if el.tag == "tree" or (el.tag == "field" and re.search(r"\btree\b", el.get("mode") or "")):
            add("MAJOR", "X02", el, "tree views are list views now: use `list`")
        if el.tag == "div" and "oe_chatter" in (el.get("class") or ""):
            add("MINOR", "X02", el, "use the `chatter` tag")
        return
    if el.tag == "list" or (el.tag == "field" and re.search(r"\blist\b", el.get("mode") or "")):
        add("MAJOR", "X02", el, "list views do not exist in 16.0: use `tree`")
    if el.tag == "chatter":
        add("MAJOR", "X02", el, "the chatter tag does not exist in 16.0: use the div with class oe_chatter")
    if any(up.tag in ("t", "templates") for up in el.iterancestors()):
        return                                          # QWeb: these are ordinary attributes there
    values = {k: el.get(k) for k in ("invisible", "readonly", "required", "column_invisible") if el.get(k)}
    if el.tag == "attribute" and el.get("name") in ("invisible", "readonly", "required", "column_invisible") and el.text:
        values[el.get("name")] = el.text
    for key, value in values.items():
        if value.strip().lower() not in STATIC_FLAG | {""} and "context" not in value:      # 16.0 may read the context
            add("MAJOR", "X02", el, f"{key} as an expression does not exist in 16.0: use attrs")


# ----------------------------------------------------------------------------------------------------------- security

def check_security(path, series, models, records, rep):
    right, wrong = ("security/ir.access.csv", "security/ir.model.access.csv")
    if series == "16.0":
        right, wrong = wrong, right
    if os.path.isfile(os.path.join(path, wrong)):
        rep.add("MAJOR", "S02", wrong, 0, f"Odoo {series} does not read this file: use {right}")
    granted = set()
    for full, rel in files_of(path):
        if os.path.basename(rel) != os.path.basename(right):
            continue
        with open(full, encoding="utf-8", newline="") as f:
            for n, row in enumerate(csv.DictReader(f), 2):
                row = {k: (v or "").strip() for k, v in row.items() if isinstance(k, str) and isinstance(v, (str, type(None)))}
                if series == "16.0":
                    granted.add(re.sub(r"^model_", "", (row.get("model_id:id") or row.get("model_id/id") or "").split(".")[-1]))
                    continue
                group, operation = row.get("group_id/id", ""), row.get("operation", "")
                if group:
                    granted.add(row.get("model_id", "").replace(".", "_"))
                if not operation or set(operation) - set("crud"):
                    rep.add("MAJOR", "S03", rel, n, "operation: letters from crud only")
                elif group in OPEN_GROUPS and set(operation) & set("cud"):
                    rep.add("MINOR", "S04", rel, n, f"{group} may change records: does the approved spec say so?")
    for model, fields in records:
        if model == ("ir.access" if series == "20.0" else "ir.model.access") and "model_id" in fields:
            ref = fields["model_id"].get("ref") or fields["model_id"].text or ""
            granted.add(re.sub(r"^model_", "", ref if "model_" not in ref else ref.split(".")[-1]).replace(".", "_"))
    changed = rep.changes.files is not None and any(f.startswith("security/") for f in rep.changes.files)
    for name, rel, first, last in models:
        if name.replace(".", "_") not in granted:
            rep.add("MAJOR", "S01", rel, first, f"new model {re.sub(r'[^a-z0-9_.]', '', name)} has no access rights: add a line "
                    f"with a group to {right}" if series == "20.0" else
                    f"new model {re.sub(r'[^a-z0-9_.]', '', name)} has no access rights: add a line to {right}",
                    last, force=changed)


# ---------------------------------------------------------------------------------------------------------------- run

def run(path, series, manifest=None, repo="", module="", base=""):
    """Every finding on what the change touched, the worst first. repo, module and base (the commit the run branch
    left the base branch at) say what changed; without them the whole module is judged."""
    rep = Report(Changes(repo, module, base))
    models, records = [], []
    for full, rel in files_of(path):
        if rel.endswith(".py") and os.path.basename(rel) != "__manifest__.py":
            check_python(full, rel, series, rep, models)
        elif rel.endswith(".xml"):
            check_xml(full, rel, series, rep, records)
    check_manifest(path, manifest or {}, rep)
    check_security(path, series, models, records, rep)
    check_imports(path, rep)
    check_names(path, rep)
    return sorted(rep.items, key=lambda i: (ORDER[i["severity"]], i["file"], i["line"], i["rule"]))


def summary(findings, limit=900):
    """(passed, one line for people)."""
    serious = [i for i in findings if i["severity"] in BLOCKING]
    minor = len(findings) - len(serious)
    notes = f"{minor} minor note(s)" if minor else "no minor notes"
    if not serious:
        return True, f"no broken rules, {notes}"
    text, shown = f"{len(serious)} broken rule(s), {notes}: ", 0
    for i in serious:
        entry = f"{'; ' if shown else ''}{i['file']}{':' + str(i['line']) if i['line'] else ''} {i['message']} [{i['rule']}]"
        if len(text) + len(entry) > limit:
            return False, text + f"; and {len(serious) - shown} more"
        text, shown = text + entry, shown + 1
    return False, text
